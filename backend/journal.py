"""
Closed-trade journal: every position that closes on a supervised account is
written to the trade tracker (the trades table) automatically.

How each source is logged
-------------------------
* Bitunix (API key): exact numbers from Bitunix position history
  (GET /api/v1/futures/position/get_history_positions): entry and close price,
  max size, realized PnL, fees, funding, open and close time.
* KCEX / LBank (page reader): the reader only sees open positions, so the trade
  is built from the last readings before it closed: average entry, size, margin
  and the last unrealized PnL, plus any partial closes seen on the way. The note
  says "estimated"; edit the trade in the journal if the fill was different.
* Trades entered by hand: logged at the live price when "Log & close" is used
  in Mission Control ("Remove" closes without logging).

Safety
------
* Off until switched on, and only positions that close AFTER it was switched on
  are logged, so turning it on never back-fills old history.
* A page-reader position must stay gone for GRACE_SECONDS while its feed keeps
  reporting, so a page that briefly renders no positions never logs a fake close.
  If it comes back inside that window it is the same trade (open time kept).
* One journal row per (account, position, close time): a close is never logged
  twice. Undo deletes the trade but keeps the journal row, so it stays undone.

Times are written as wall-clock time in JOURNAL_TZ (default America/Chicago),
the same way the trade form saves them.

Routes (owner only)
-------------------
  GET  /mission/journal               {enabled, since, recent: [...]}
  PUT  /mission/journal               {"enabled": true|false}
  POST /mission/journal/{id}/undo     delete the logged trade, keep it undone
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import Boolean, Column, DateTime, Float, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Session

from auth import require_pool_owner
from database import Base, Trade, User, compute_duration, get_db

log = logging.getLogger(__name__)

GRACE_SECONDS = 120          # a page-reader position must stay gone this long
API_FALLBACK_SECONDS = 600   # Bitunix history missing this long after close: estimate
STEP_TOLERANCE = 0.01        # size and margin must both move 1% to count as an add / partial close
RECENT_LIMIT = 8
QUOTES = ("USDT", "USDC", "USD")
EXCHANGE_NAME = {"kcex": "KCEX", "bitunix": "Bitunix", "lbank": "LBank"}


# ═══════════════════════════════════════════════════════════════════════════
# Tables
# ═══════════════════════════════════════════════════════════════════════════

class HubTrack(Base):
    """What one open cycle of a hub position did: adds, partial closes, peaks."""
    __tablename__ = "hub_track"

    hub_position_id = Column(Integer, primary_key=True)      # hub_positions.id
    max_qty      = Column(Float, nullable=False, default=0.0)
    max_margin   = Column(Float, nullable=False, default=0.0)
    entries      = Column(Integer, nullable=False, default=1)
    realized_est = Column(Float, nullable=False, default=0.0)   # $ from partial closes (page reader)


class HubJournal(Base):
    __tablename__ = "hub_journal"
    __table_args__ = (UniqueConstraint("user_id", "exchange", "device", "source", "external_id", "closed_at",
                                       name="ux_hub_journal_close"),)

    id              = Column(Integer, primary_key=True, autoincrement=True)
    user_id         = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    hub_position_id = Column(Integer, nullable=True)
    exchange        = Column(String(10), nullable=False)
    device          = Column(String(40), nullable=False)
    source          = Column(String(8), nullable=False)
    external_id     = Column(String(80), nullable=False)
    closed_at       = Column(DateTime, nullable=False)          # UTC, from the hub row
    trade_id        = Column(Integer, nullable=True)
    method          = Column(String(10), nullable=False)        # exchange | estimate | manual
    status          = Column(String(8), nullable=False, default="logged")   # logged | undone
    created_at      = Column(DateTime, nullable=False, default=datetime.utcnow)


class HubJournalSetting(Base):
    __tablename__ = "hub_journal_settings"

    user_id    = Column(Integer, ForeignKey("users.id"), primary_key=True)
    enabled    = Column(Boolean, nullable=False, default=False)
    since      = Column(DateTime, nullable=True)                # UTC: only closes after this
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow)


# ═══════════════════════════════════════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════════════════════════════════════

def _tz():
    name = os.environ.get("JOURNAL_TZ", "America/Chicago")
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:            # no tz database (Windows without tzdata): keep UTC
        log.warning("journal: time zone %s unavailable, writing UTC times", name)
        return timezone.utc


def local_time(utc_naive: datetime) -> datetime:
    """UTC (naive, as the hub stores it) -> wall-clock time in JOURNAL_TZ (naive)."""
    return utc_naive.replace(tzinfo=timezone.utc).astimezone(_tz()).replace(tzinfo=None)


def tracker_symbol(symbol: str) -> str:
    """BTCUSDT / BTC_USDT / BTC-USDT -> BTC/USDT, the way the journal writes pairs."""
    s = "".join(ch for ch in (symbol or "").upper() if ch.isalnum())
    for q in QUOTES:
        if s.endswith(q) and len(s) > len(q):
            return f"{s[:-len(q)]}/{q}"
    return s


def _moved(new: Optional[float], old: Optional[float]) -> int:
    """+1 if new is STEP_TOLERANCE above old, -1 if below, else 0."""
    if not new or not old:
        return 0
    if new > old * (1 + STEP_TOLERANCE):
        return 1
    if new < old * (1 - STEP_TOLERANCE):
        return -1
    return 0


# ═══════════════════════════════════════════════════════════════════════════
# Tracking (called by hub.apply_state on every fresh reading)
# ═══════════════════════════════════════════════════════════════════════════

def track_open(db: Session, row, p: dict) -> None:
    """A new open cycle starts for this hub row."""
    t = db.get(HubTrack, row.id)
    if t is None:
        t = HubTrack(hub_position_id=row.id)
        db.add(t)
    t.max_qty, t.max_margin = p.get("qty") or 0.0, p.get("margin") or 0.0
    t.entries, t.realized_est = 1, 0.0


def track_step(db: Session, row, p: dict) -> None:
    """Called BEFORE the row takes the new values: compares old vs new reading.

    An add (ladder entry) raises size AND margin; a partial close lowers both.
    Price moves change neither margin nor (for API rows) size, so they never count."""
    t = db.get(HubTrack, row.id)
    if t is None:                 # row opened before tracking existed
        t = HubTrack(hub_position_id=row.id, max_qty=row.qty or 0.0, max_margin=row.margin or 0.0,
                     entries=1, realized_est=0.0)
        db.add(t)
    q, m = _moved(p.get("qty"), row.qty), _moved(p.get("margin"), row.margin)
    if q == 1 and m == 1:
        t.entries = (t.entries or 1) + 1
    elif q == -1 and m == -1 and row.unrealized_pnl is not None and row.qty:
        closed_part = (row.qty - p["qty"]) / row.qty
        t.realized_est = (t.realized_est or 0.0) + row.unrealized_pnl * closed_part
    t.max_qty = max(t.max_qty or 0.0, p.get("qty") or 0.0)
    t.max_margin = max(t.max_margin or 0.0, p.get("margin") or 0.0)


def is_glitch(db: Session, row, now: datetime) -> bool:
    """A closed row came back. Inside the grace window and not logged: same trade."""
    if not row.closed_at or (now - row.closed_at).total_seconds() >= GRACE_SECONDS:
        return False
    return _journal_row(db, row) is None


def _journal_row(db: Session, row) -> Optional[HubJournal]:
    return (db.query(HubJournal).filter_by(user_id=row.user_id, exchange=row.exchange, device=row.device,
                                          source=row.source, external_id=row.external_id,
                                          closed_at=row.closed_at).first())


# ═══════════════════════════════════════════════════════════════════════════
# Building the trade
# ═══════════════════════════════════════════════════════════════════════════

def estimate_fields(db: Session, row, mark: Optional[float] = None) -> Optional[dict]:
    """Trade fields from the last readings. mark given: manual trade, PnL from that price."""
    t = db.get(HubTrack, row.id)
    avg, side = row.avg_entry, row.side
    qty = max(row.qty or 0.0, (t.max_qty if t else 0.0) or 0.0)
    margin = max(row.margin or 0.0, (t.max_margin if t else 0.0) or 0.0)
    if not avg or not qty:
        return None
    if mark is not None:
        last = (mark - avg) * row.qty * (1 if side == "long" else -1)
    else:
        last = row.unrealized_pnl
        if last is None:
            return None
    pnl = (t.realized_est if t else 0.0) + last
    exit_price = avg + pnl / qty if side == "long" else avg - pnl / qty
    return {"entry_price": avg, "exit_price": exit_price, "quantity": qty, "pnl": pnl,
            "roe": (pnl / margin * 100.0) if margin else None, "leverage": row.leverage,
            "entries": (t.entries if t else 1) or 1,
            "open_utc": row.opened_at or row.closed_at, "close_utc": row.closed_at}


def bitunix_fields(db: Session, row) -> Optional[dict]:
    """Exact fields from Bitunix position history, or None if it is not there yet."""
    import hub
    cred = db.get(hub.HubCredential, row.credential_id) if row.credential_id else None
    if cred is None or cred.exchange != "bitunix":
        return None
    client = hub.make_client(cred)
    data = client._get("/api/v1/futures/position/get_history_positions",
                       {"positionId": row.external_id, "limit": 10}).get("data") or {}
    h = next((x for x in (data.get("positionList") or []) if str(x.get("positionId")) == row.external_id), None)
    if h is None:
        return None
    f = hub._f
    entry, close_px, qty, lev = f(h.get("entryPrice")), f(h.get("closePrice")), f(h.get("maxQty")), f(h.get("leverage"))
    gross, fee, funding = f(h.get("realizedPNL")) or 0.0, abs(f(h.get("fee")) or 0.0), f(h.get("funding")) or 0.0
    if not entry or not close_px or not qty:
        return None
    t = db.get(HubTrack, row.id)
    margin = entry * qty / lev if lev else None
    return {"entry_price": entry, "exit_price": close_px, "quantity": qty,
            "pnl": gross - fee + funding,                   # net, like the exchange balance moves
            "roe": (gross / margin * 100.0) if margin else None,   # gross on margin, like the app shows
            "leverage": lev or row.leverage, "entries": (t.entries if t else 1) or 1,
            "open_utc": hub._ms_to_dt(h.get("ctime")) or row.opened_at or row.closed_at,
            "close_utc": hub._ms_to_dt(h.get("mtime")) or row.closed_at,
            "detail": f"Gross ${gross:,.2f}, fees ${fee:,.2f}, funding ${funding:,.2f}."}


SOURCE_NOTE = {
    "exchange": "from the exchange position history",
    "estimate": "estimated from the last page reading before it closed; check it against the exchange history",
    "manual": "trade entered by hand, closed at the live price",
}


def write_trade(db: Session, row, fields: dict, method: str) -> HubJournal:
    """Insert the trade and its journal row (caller commits)."""
    open_t, close_t = local_time(fields["open_utc"]), local_time(fields["close_utc"])
    if close_t <= open_t:
        close_t = open_t + timedelta(minutes=1)
    note = f"Auto-logged from {row.device}, {SOURCE_NOTE[method]}."
    if fields.get("detail"):
        note += " " + fields["detail"]
    trade = Trade(symbol=tracker_symbol(row.symbol), side=row.side,
                  entry_price=round(fields["entry_price"], 8), exit_price=round(fields["exit_price"], 8),
                  quantity=round(fields["quantity"], 8), pnl=round(fields["pnl"], 4),
                  roe=None if fields["roe"] is None else round(fields["roe"], 2),
                  is_win=fields["pnl"] > 0, open_time=open_t, close_time=close_t,
                  duration_minutes=compute_duration(open_t, close_t), leverage=fields["leverage"],
                  notes=note[:1000], source="auto", entries=fields["entries"], user_id=row.user_id,
                  exchange=EXCHANGE_NAME.get(row.exchange, row.exchange))
    db.add(trade)
    db.flush()
    j = HubJournal(user_id=row.user_id, hub_position_id=row.id, exchange=row.exchange, device=row.device,
                   source=row.source, external_id=row.external_id, closed_at=row.closed_at,
                   trade_id=trade.id, method=method)
    db.add(j)
    return j


# ═══════════════════════════════════════════════════════════════════════════
# The pass (hub poller, every POLL_SECONDS)
# ═══════════════════════════════════════════════════════════════════════════

def run(db: Session, user_id: Optional[int] = None) -> int:
    """Log every eligible close. Returns how many trades were written."""
    q = db.query(HubJournalSetting).filter(HubJournalSetting.enabled == True)   # noqa: E712
    if user_id is not None:
        q = q.filter(HubJournalSetting.user_id == user_id)
    return sum(_run_user(db, st) for st in q.all())


def _run_user(db: Session, st: HubJournalSetting) -> int:
    import hub
    now = datetime.utcnow()
    rows = (db.query(hub.HubPosition)
            .filter(hub.HubPosition.user_id == st.user_id, hub.HubPosition.status == "closed",
                    hub.HubPosition.source.in_(("api", "browser")),
                    hub.HubPosition.closed_at != None,                                   # noqa: E711
                    hub.HubPosition.closed_at >= st.since,
                    hub.HubPosition.closed_at <= now - timedelta(seconds=GRACE_SECONDS))
            .all())
    written = 0
    for row in rows:
        if _journal_row(db, row) is not None:
            continue
        fields, method = None, "estimate"
        if row.source == "browser":
            feed = (db.query(hub.HubFeed).filter_by(user_id=row.user_id, exchange=row.exchange,
                                                    device=row.device, source=row.source).first())
            if feed is None or feed.last_at < row.closed_at + timedelta(seconds=GRACE_SECONDS):
                continue          # feed has not confirmed it is still gone
            fields = estimate_fields(db, row)
        else:
            try:
                fields = bitunix_fields(db, row)
                method = "exchange"
            except Exception as exc:
                log.warning("journal: Bitunix history failed for %s: %s", row.external_id, exc)
                fields = None
            if fields is None:
                if (now - row.closed_at).total_seconds() < API_FALLBACK_SECONDS:
                    continue      # history may still be catching up: try next pass
                fields, method = estimate_fields(db, row), "estimate"
        if fields is None:
            log.warning("journal: not enough data to log %s %s on %s", row.symbol, row.side, row.device)
            continue
        try:
            write_trade(db, row, fields, method)
            db.commit()
            written += 1
        except Exception as exc:
            db.rollback()
            log.error("journal: could not log %s on %s: %s", row.symbol, row.device, exc)
    return written


# ═══════════════════════════════════════════════════════════════════════════
# Summary block + routes
# ═══════════════════════════════════════════════════════════════════════════

def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() + "Z" if dt else None


def block(db: Session, user_id: int) -> dict:
    st = db.get(HubJournalSetting, user_id)
    rows = (db.query(HubJournal).filter_by(user_id=user_id)
            .order_by(HubJournal.closed_at.desc(), HubJournal.id.desc()).limit(RECENT_LIMIT).all())
    trades = {t.id: t for t in db.query(Trade).filter(Trade.id.in_([r.trade_id for r in rows if r.trade_id])).all()}
    recent = []
    for r in rows:
        t = trades.get(r.trade_id)
        recent.append({"id": r.id, "account": r.device, "exchange": r.exchange, "method": r.method,
                       "status": r.status if t or r.status == "undone" else "missing",
                       "closed_at": _iso(r.closed_at), "trade_id": r.trade_id,
                       "symbol": t.symbol if t else None, "side": t.side if t else None,
                       "pnl": t.pnl if t else None, "roe": t.roe if t else None})
    return {"enabled": bool(st and st.enabled), "since": _iso(st.since) if st else None, "recent": recent}


router = APIRouter(prefix="/mission/journal", tags=["Mission Control"])


class JournalToggle(BaseModel):
    enabled: bool


@router.get("")
def get_journal(db: Session = Depends(get_db), user: User = Depends(require_pool_owner)):
    return block(db, user.id)


@router.put("")
def put_journal(body: JournalToggle, db: Session = Depends(get_db), user: User = Depends(require_pool_owner)):
    st = db.get(HubJournalSetting, user.id)
    if st is None:
        st = HubJournalSetting(user_id=user.id)
        db.add(st)
    if body.enabled and not st.enabled:
        st.since = datetime.utcnow()      # only closes from now on: no back-fill
    st.enabled, st.updated_at = body.enabled, datetime.utcnow()
    db.commit()
    return block(db, user.id)


@router.post("/{journal_id}/undo")
def undo(journal_id: int, db: Session = Depends(get_db), user: User = Depends(require_pool_owner)):
    j = db.query(HubJournal).filter_by(id=journal_id, user_id=user.id).first()
    if j is None:
        raise HTTPException(status_code=404, detail="Logged trade not found.")
    if j.trade_id:
        t = db.query(Trade).filter_by(id=j.trade_id, user_id=user.id).first()
        if t is not None:
            db.delete(t)
    j.trade_id, j.status = None, "undone"
    db.commit()
    return block(db, user.id)
