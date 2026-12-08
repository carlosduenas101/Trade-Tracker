"""
Mission Control alerts: phone calls, text messages and Telegram when a ladder
needs you.

What fires (one alert per account + symbol + side + entry, never repeated while
it stays the same problem)
------------------------------------------------------------------------------
* missing   Next entry NOT placed (the ladder checker says "Missing").
            Text after missing_grace_s. Call when price is within near_call_pct
            of where the entry should be, or when it is still missing after
            missing_call_after_s.
* near      Next entry IS placed and price is within near_text_pct of it: text.
* blind     The feed cannot see entry orders (manual, Bitunix API, LBank) or the
            feed is stale, and price is within near_text_pct of the next entry:
            text; call inside near_call_pct. Uses the live Bitunix price, so a
            dead feed does not blind the price alerts.
* sl        Last entry filled and NO stop loss: call after sl_grace_s.
* tp        No take profit: text after missing_grace_s.
* liq       Price within liq_call_pct of liquidation: call at once.
* stale     A feed with open trades has not reported for stale_text_s: text.

Calls repeat every call_repeat_s up to call_max times until the problem is
gone or you acknowledge it (button in Mission Control, or press 1 on the call).
With no call service (Twilio keys unset) the same urgent alerts are sent as
repeated "URGENT n/max" texts instead, e.g. through the Prometheus Telegram bot.
When a problem clears, a short "Resolved" text is sent.

Channels (secrets live in environment variables only, never in the database)
--------------------------------------------------------------------------
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID   texts, through the Prometheus bot
  CALLMEBOT_USER          your Telegram @username: urgent alerts ring your
                          Telegram as a voice call via CallMeBot (free, not
                          official Telegram; /start @CallMeBot_txtbot once)
  CALLMEBOT_LANG          optional Google "Standard" voice name, e.g. en-GB-Standard-B
                          (unset = CallMeBot's default English voice)
  TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_FROM_NUMBER   optional phone
                          calls + SMS; used for calls instead of CallMeBot if set
  ALERT_TO_NUMBER         your phone (E.164, +1...), if not saved in the app
  ALERTS_ENABLED=1        only the server with this set sends anything, so the
                          local start.bat copy never double-calls you
  ALERTS_ACK_SECRET       optional; signs the "press 1" link (default: HUB_INGEST_TOKEN)
  ALERTS_PUBLIC_URL       optional; defaults to RENDER_EXTERNAL_URL on Render

Routes
------
  GET  /mission/alerts                 block shown in Mission Control
  GET  /mission/alerts/settings        PUT same path to save
  POST /mission/alerts/test            {"channel": "sms"|"telegram"|"call"}
  POST /mission/alerts/{id}/ack        stop calls/texts for that alert
  POST /mission/alerts/ack-all
  POST /alerts/voice-ack?s=&t=         Twilio "press 1" callback (signed, public)
  GET  /health                         keep-alive target for an uptime pinger
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta
from typing import Callable, Optional
from xml.sax.saxutils import escape as xml_escape

import requests
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Session

from auth import pool_owner_id, require_pool_owner
from database import Base, User, get_db

log = logging.getLogger(__name__)

CALLMEBOT_ERRORS = ("error", "not authorized", "not authorised", "invalid", "blocked", "banned")
RESOLVE_AFTER_S = 45


def callmebot_text(html: str) -> str:
    """CallMeBot answers with an HTML page: keep its visible words only, from the
    "Checking Authorization" line on (the page starts with analytics script)."""
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", html or "")
    text = " ".join(re.sub(r"<[^>]+>", " ", text).split())
    at = text.find("Checking Authorization")
    return text[at:] if at >= 0 else text      # a problem must be gone this long before it counts as fixed
LOG_LIMIT = 15
HTTP_TIMEOUT = 10

DEFAULTS = {
    "enabled": False,
    "phone": "",                   # E.164; falls back to ALERT_TO_NUMBER
    "text_channels": ["telegram"], # any of: sms, telegram
    "calls": True,
    "near_text_pct": 1.0,          # price this close to the next entry: text
    "near_call_pct": 0.5,          # ...and this close while it is not placed: call
    "order_in_place_text": True,   # text when price nears an entry that IS placed
    "missing_grace_s": 60,         # next entry / TP missing this long: text
    "missing_call_after_s": 600,   # next entry still missing this long: call
    "sl_grace_s": 60,              # last entry filled with no SL this long: call
    "tp_alerts": True,
    "liq_call_pct": 1.0,           # price this close to liquidation: call
    "stale_text_s": 300,           # feed silent this long with open trades: text (0 = off)
    "call_repeat_s": 180,
    "call_max": 3,
    "notify_resolved": True,
}


# ═══════════════════════════════════════════════════════════════════════════
# Tables
# ═══════════════════════════════════════════════════════════════════════════

class AlertSetting(Base):
    __tablename__ = "alert_settings"

    user_id       = Column(Integer, ForeignKey("users.id"), primary_key=True)
    settings_json = Column(Text, nullable=False, default="{}")
    updated_at    = Column(DateTime, nullable=False, default=datetime.utcnow)


class AlertState(Base):
    """One open problem. A new row starts when the same problem comes back later."""
    __tablename__ = "alert_states"

    id           = Column(Integer, primary_key=True, autoincrement=True)
    user_id      = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    key          = Column(String(160), nullable=False, index=True)
    kind         = Column(String(10), nullable=False)
    title        = Column(String(160), nullable=False)
    message      = Column(Text, nullable=False)
    calling      = Column(Boolean, nullable=False, default=False)   # call level reached
    active       = Column(Boolean, nullable=False, default=True, index=True)
    first_seen   = Column(DateTime, nullable=False, default=datetime.utcnow)
    last_seen    = Column(DateTime, nullable=False, default=datetime.utcnow)
    texts        = Column(Integer, nullable=False, default=0)
    calls        = Column(Integer, nullable=False, default=0)
    last_call_at = Column(DateTime, nullable=True)
    acked_at     = Column(DateTime, nullable=True)
    resolved_at  = Column(DateTime, nullable=True)


class AlertLog(Base):
    __tablename__ = "alert_log"

    id       = Column(Integer, primary_key=True, autoincrement=True)
    user_id  = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    at       = Column(DateTime, nullable=False, default=datetime.utcnow)
    state_id = Column(Integer, nullable=True)
    action   = Column(String(10), nullable=False)    # text | urgent | call | resolved | ack | test
    channel  = Column(String(10), nullable=False)    # sms | telegram | call | app | phone
    message  = Column(Text, nullable=False)
    ok       = Column(Boolean, nullable=False, default=True)
    error    = Column(String(300), nullable=True)


# ═══════════════════════════════════════════════════════════════════════════
# Settings
# ═══════════════════════════════════════════════════════════════════════════

def load_settings(db: Session, user_id: int) -> dict:
    row = db.get(AlertSetting, user_id)
    saved = {}
    if row:
        try:
            saved = json.loads(row.settings_json or "{}")
        except ValueError:
            saved = {}
    return {**DEFAULTS, **{k: v for k, v in saved.items() if k in DEFAULTS}}


class SettingsBody(BaseModel):
    enabled: bool = False
    phone: str = Field("", max_length=20)
    text_channels: list[str] = Field(default_factory=lambda: ["telegram"], max_length=2)
    calls: bool = True
    near_text_pct: float = Field(1.0, ge=0.05, le=20)
    near_call_pct: float = Field(0.5, ge=0, le=20)
    order_in_place_text: bool = True
    missing_grace_s: int = Field(60, ge=0, le=3600)
    missing_call_after_s: int = Field(600, ge=0, le=86400)
    sl_grace_s: int = Field(60, ge=0, le=3600)
    tp_alerts: bool = True
    liq_call_pct: float = Field(1.0, ge=0, le=20)
    stale_text_s: int = Field(300, ge=0, le=86400)
    call_repeat_s: int = Field(180, ge=60, le=3600)
    call_max: int = Field(3, ge=1, le=10)
    notify_resolved: bool = True

    @field_validator("phone")
    @classmethod
    def _phone(cls, v: str) -> str:
        v = "".join(ch for ch in v if ch.isdigit() or ch == "+")
        if v and (not v.startswith("+") or not 8 <= len(v) <= 16):
            raise ValueError("Phone must be in international format, e.g. +13465550123")
        return v

    @field_validator("text_channels")
    @classmethod
    def _channels(cls, v: list[str]) -> list[str]:
        bad = [c for c in v if c not in ("sms", "telegram")]
        if bad:
            raise ValueError(f"Unknown text channel: {bad[0]}")
        return list(dict.fromkeys(v))


# ═══════════════════════════════════════════════════════════════════════════
# Channels
# ═══════════════════════════════════════════════════════════════════════════

def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def engine_on() -> bool:
    return _env("ALERTS_ENABLED").lower() in ("1", "true", "yes", "on")


def _mask(phone: str) -> str:
    return phone[:2] + "*" * max(0, len(phone) - 6) + phone[-4:] if len(phone) > 6 else phone


class Notifier:
    """Sends through Twilio (call + SMS) and Telegram. Every method returns (ok, error)."""

    def __init__(self, phone: str = ""):
        self.sid, self.token = _env("TWILIO_ACCOUNT_SID"), _env("TWILIO_AUTH_TOKEN")
        self.from_number = _env("TWILIO_FROM_NUMBER")
        self.to_number = phone or _env("ALERT_TO_NUMBER")
        self.tg_token, self.tg_chat = _env("TELEGRAM_BOT_TOKEN"), _env("TELEGRAM_CHAT_ID")
        self.cmb_user = _env("CALLMEBOT_USER")
        self.cmb_lang = _env("CALLMEBOT_LANG")   # empty = CallMeBot's default English voice

    def _twilio_ready(self) -> bool:
        return bool(self.sid and self.token and self.from_number and self.to_number)

    def call_via(self) -> Optional[str]:
        return "twilio" if self._twilio_ready() else ("callmebot" if self.cmb_user else None)

    def ready(self) -> dict:
        twilio = self._twilio_ready()
        return {"call": bool(self.call_via()), "call_via": self.call_via(), "sms": twilio,
                "telegram": bool(self.tg_token and self.tg_chat),
                "phone": _mask(self.to_number), "telegram_user": self.cmb_user,
                "twilio_keys": bool(self.sid and self.token and self.from_number)}

    def _twilio(self, resource: str, data: dict) -> tuple[bool, Optional[str]]:
        if not (self.sid and self.token and self.from_number):
            return False, "Twilio is not configured on the server"
        if not self.to_number:
            return False, "no phone number saved"
        try:
            r = requests.post(f"https://api.twilio.com/2010-04-01/Accounts/{self.sid}/{resource}.json",
                              data={"To": self.to_number, "From": self.from_number, **data},
                              auth=(self.sid, self.token), timeout=HTTP_TIMEOUT)
            if r.status_code >= 300:
                try:
                    msg = r.json().get("message") or r.text
                except ValueError:
                    msg = r.text
                return False, f"Twilio {r.status_code}: {msg}"[:300]
            return True, None
        except requests.RequestException as exc:
            return False, f"Twilio unreachable: {exc}"[:300]

    def sms(self, text: str) -> tuple[bool, Optional[str]]:
        return self._twilio("Messages", {"Body": text[:600]})

    def call(self, speech: str, ack_url: Optional[str] = None) -> tuple[bool, Optional[str]]:
        if self.call_via() == "callmebot":
            return self.callmebot(speech)
        said = xml_escape(speech)
        if ack_url:
            twiml = (f'<Response><Gather numDigits="1" timeout="8" action="{xml_escape(ack_url)}" method="POST">'
                     f'<Say voice="Polly.Joanna">{said} Press 1 to acknowledge and stop the calls.</Say>'
                     f'<Pause length="1"/><Say voice="Polly.Joanna">{said} Press 1 to acknowledge.</Say>'
                     f'</Gather></Response>')
        else:
            twiml = f'<Response><Say voice="Polly.Joanna" loop="3">{said}</Say></Response>'
        return self._twilio("Calls", {"Twiml": twiml})

    def callmebot(self, speech: str) -> tuple[bool, Optional[str]]:
        """Telegram voice call that reads `speech` aloud (CallMeBot, max 256 characters).
        The Prometheus bot already texts every alert, so no CallMeBot text copy (cc=no)."""
        if not self.cmb_user:
            return False, "CALLMEBOT_USER is not set on the server"
        params = {"user": self.cmb_user, "text": speech[:256], "rpt": 2, "cc": "no"}
        if self.cmb_lang:
            params["lang"] = self.cmb_lang
        last = "CallMeBot unreachable"
        for scheme in ("https", "http"):              # docs only show http; try https first
            try:
                r = requests.get(f"{scheme}://api.callmebot.com/start.php", params=params, timeout=20)
            except requests.RequestException as exc:
                last = f"CallMeBot unreachable: {exc}"[:300]
                continue
            reply = callmebot_text(r.text)
            low = reply.lower()
            if r.status_code >= 300 or any(w in low for w in CALLMEBOT_ERRORS):
                return False, f"CallMeBot {r.status_code}: {reply[:280] or 'no reply'}"
            return True, None
        return False, last

    def telegram(self, text: str) -> tuple[bool, Optional[str]]:
        if not (self.tg_token and self.tg_chat):
            return False, "Telegram is not configured on the server"
        try:
            r = requests.post(f"https://api.telegram.org/bot{self.tg_token}/sendMessage",
                              json={"chat_id": self.tg_chat, "text": text[:3500]}, timeout=HTTP_TIMEOUT)
            body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            if r.status_code >= 300 or not body.get("ok", False):
                return False, f"Telegram {r.status_code}: {body.get('description') or r.text}"[:300]
            return True, None
        except (requests.RequestException, ValueError) as exc:
            return False, f"Telegram unreachable: {exc}"[:300]


def _ack_secret() -> str:
    return _env("ALERTS_ACK_SECRET") or _env("HUB_INGEST_TOKEN")


def ack_signature(state_id: int) -> str:
    return hmac.new(_ack_secret().encode(), f"ack:{state_id}".encode(), hashlib.sha256).hexdigest()[:24]


def ack_url(state_id: int) -> Optional[str]:
    base = (_env("ALERTS_PUBLIC_URL") or _env("RENDER_EXTERNAL_URL")).rstrip("/")
    if not base or not _ack_secret():
        return None
    return f"{base}/alerts/voice-ack?s={state_id}&t={ack_signature(state_id)}"


# ═══════════════════════════════════════════════════════════════════════════
# Rules (pure: summary in, conditions out)
# ═══════════════════════════════════════════════════════════════════════════

def _pair(symbol: str) -> str:
    for q in ("USDT", "USDC", "USD"):
        if symbol.endswith(q) and len(symbol) > len(q):
            return f"{symbol[:-len(q)]}/{q}"
    return symbol


def _spoken(symbol: str) -> str:
    base = _pair(symbol).split("/")[0]
    return " ".join(base) if len(base) <= 4 else base


def _px(v: Optional[float]) -> str:
    if v is None:
        return "?"
    a = abs(v)
    d = 1 if a >= 1000 else 2 if a >= 100 else 4 if a >= 1 else 6
    return f"{v:,.{d}f}"


def _cond(key: str, kind: str, title: str, sms: str, speech: str, *, grace: int = 0,
          call_now: bool = False, call_after: Optional[int] = None) -> dict:
    return {"key": key, "kind": kind, "title": title, "sms": sms, "speech": speech,
            "grace": grace, "call_now": call_now, "call_after": call_after}


def evaluate(summary: dict, cfg: dict, price_of: Callable[[str], Optional[float]]) -> list[dict]:
    """Every problem in this Mission Control summary that deserves a text or a call."""
    out: list[dict] = []
    feed_by_acc = {(a["name"].casefold(), a["exchange"]): a for a in summary.get("accounts", [])}
    stale_status = ("stale", "error", "no_feed")

    for a in summary.get("accounts", []):
        f = a.get("feed") or {}
        age = f.get("age_seconds")
        if (cfg["stale_text_s"] and a.get("open") and f.get("status") in ("stale", "error")
                and age is not None and age >= cfg["stale_text_s"]):
            mins = age // 60
            out.append(_cond(f"stale|{a['name']}|{a['exchange']}", "stale", f"{a['name']} feed silent",
                             f"Illustrade: {a['name']} feed has not reported for {mins} min with "
                             f"{a['open']} open trade(s). Entry/SL checks are blind; price alerts still run.",
                             f"Illustrade alert. The {a['name']} feed has been silent for {mins} minutes."))

    for p in summary.get("positions", []):
        acct, sym, side = p["account"], p["symbol"], p["side"]
        s = 1 if side == "long" else -1
        who = f"{acct} {_pair(sym)} {side.upper()}"
        said = f"{acct}. {_spoken(sym)} {side}."
        base = f"{acct}|{sym}|{side}"
        acc = feed_by_acc.get((acct.casefold(), p["exchange"])) or {}
        blind = not p.get("manual") and (acc.get("feed") or {}).get("status") in stale_status
        mark = price_of(sym) or p.get("mark_est")

        def dist(target: Optional[float]) -> Optional[float]:
            """% price still has to travel to reach target (negative = already past it)."""
            return s * (mark - target) / mark * 100 if mark and target else None

        # liquidation
        liq = p.get("liq_price")
        d_liq = dist(liq) if liq else p.get("liq_distance_pct")
        if d_liq is not None and d_liq <= cfg["liq_call_pct"]:
            out.append(_cond(f"liq|{base}", "liq", f"{who} near liquidation",
                             f"Illustrade URGENT: {who} is {d_liq:.2f}% from liquidation ({_px(liq)}). "
                             f"Price {_px(mark)}.",
                             f"Illustrade urgent alert. {said} Price is {d_liq:.1f} percent from liquidation.",
                             call_now=True))

        pc = p.get("plan_check") or {}
        checks = {c["key"]: c for c in pc.get("checks", [])}
        stage, stages = pc.get("stage"), pc.get("stages")
        pending = p.get("pending_entries") or []
        order_px = pending[0]["price"] if pending else None

        if not stage:          # legacy / unplanned / no plan: only the placed order is known
            d = dist(order_px)
            if cfg["order_in_place_text"] and d is not None and d <= cfg["near_text_pct"]:
                out.append(_cond(f"near|{base}|{_px(order_px)}", "near", f"{who} near entry",
                                 f"Illustrade: {who} price {_px(mark)} is {d:.2f}% from your entry order "
                                 f"at {_px(order_px)}.",
                                 f"Illustrade alert. {said} Price is {d:.1f} percent from your next entry."))
            continue

        nxt = stage + 1 if stages and stage < stages else None
        proj = next((x for x in pc.get("projection", []) if x.get("entry_no") == nxt), None) if nxt else None
        target = proj["price"] if proj else None

        if nxt:
            st = (checks.get("next_entry") or {}).get("status")
            if st == "Missing" and not blind:
                d = dist(target)
                where = (f" It belongs at {_px(target)}, price {_px(mark)} ({d:.2f}% away)."
                         if d is not None else " Price for it is your call (E2).")
                out.append(_cond(f"missing|{base}|E{nxt}", "missing", f"{who} E{nxt} not placed",
                                 f"Illustrade: {who} is at E{stage} and the E{nxt} order is NOT placed.{where}",
                                 f"Illustrade alert. {said} Entry {nxt} is not placed."
                                 + (f" Price is {d:.1f} percent away from it." if d is not None else ""),
                                 grace=cfg["missing_grace_s"],
                                 call_now=d is not None and d <= cfg["near_call_pct"],
                                 call_after=cfg["missing_call_after_s"]))
            elif st == "OK" and order_px and not blind:
                d = dist(order_px)
                if cfg["order_in_place_text"] and d is not None and d <= cfg["near_text_pct"]:
                    out.append(_cond(f"near|{base}|E{nxt}", "near", f"{who} approaching E{nxt}",
                                     f"Illustrade: {who} price {_px(mark)} is {d:.2f}% from E{nxt} "
                                     f"({_px(order_px)}). Order is in place.",
                                     f"Illustrade. {said} Price is approaching entry {nxt}. The order is in place."))
            elif st in ("Not readable", "Missing") or blind:
                ref = target or order_px
                d = dist(ref)
                if d is not None and d <= cfg["near_text_pct"]:
                    out.append(_cond(f"blind|{base}|E{nxt}", "blind", f"{who} near E{nxt}, unverified",
                                     f"Illustrade: {who} price {_px(mark)} is {d:.2f}% from E{nxt} "
                                     f"({_px(ref)}). I cannot see your orders on this account: "
                                     f"make sure E{nxt} is placed.",
                                     f"Illustrade alert. {said} Price is {d:.1f} percent from entry {nxt}. "
                                     f"Make sure the order is placed.",
                                     call_now=d <= cfg["near_call_pct"]))

        if stages and stage == stages:
            st = (checks.get("sl") or {}).get("status")
            if st == "Missing" and not blind:
                out.append(_cond(f"sl|{base}", "sl", f"{who} no stop loss",
                                 f"Illustrade URGENT: {who} filled the last entry (E{stage}) and has NO stop loss."
                                 + (f" Plan SL {_px(pc.get('sl_projected'))}." if pc.get("sl_projected") else ""),
                                 f"Illustrade urgent alert. {said} The last entry filled and there is no stop loss.",
                                 grace=cfg["sl_grace_s"], call_after=cfg["sl_grace_s"]))
            elif st in ("Not readable",) or (blind and st != "OK"):
                out.append(_cond(f"slcheck|{base}", "sl", f"{who} check stop loss",
                                 f"Illustrade: {who} is at the last entry (E{stage}). I cannot see the stop "
                                 f"loss on this account: confirm it is set.",
                                 f"Illustrade alert. {said} Last entry filled. Confirm your stop loss.",
                                 grace=cfg["sl_grace_s"]))

        if cfg["tp_alerts"] and (checks.get("tp") or {}).get("status") == "Missing" and not blind:
            out.append(_cond(f"tp|{base}|S{stage}", "tp", f"{who} no take profit",
                             f"Illustrade: {who} at E{stage} has no take profit set.",
                             f"Illustrade. {said} There is no take profit.",
                             grace=cfg["missing_grace_s"]))
    return out


# ═══════════════════════════════════════════════════════════════════════════
# Dispatch (state, dedupe, escalation)
# ═══════════════════════════════════════════════════════════════════════════

def _log(db: Session, user_id: int, action: str, channel: str, message: str,
         ok: bool = True, error: Optional[str] = None, state_id: Optional[int] = None) -> None:
    db.add(AlertLog(user_id=user_id, action=action, channel=channel, message=message[:1000],
                    ok=ok, error=error, state_id=state_id))


def send_text(db: Session, user_id: int, cfg: dict, notifier: Notifier, text: str,
              action: str = "text", state_id: Optional[int] = None) -> bool:
    channels = cfg["text_channels"] or ["telegram"]
    sent = False
    for ch in channels:
        ok, err = notifier.sms(text) if ch == "sms" else notifier.telegram(text)
        _log(db, user_id, action, ch, text, ok, err, state_id)
        sent = sent or ok
    return sent


def place_call(db: Session, user_id: int, notifier: Notifier, speech: str,
               state_id: Optional[int] = None, action: str = "call") -> bool:
    ok, err = notifier.call(speech, ack_url(state_id) if state_id else None)
    _log(db, user_id, action, "call", speech, ok, err, state_id)
    return ok


def process(db: Session, user_id: int, conds: list[dict], cfg: dict, notifier: Notifier,
            now: Optional[datetime] = None) -> None:
    now = now or datetime.utcnow()
    can_call = bool(notifier.ready().get("call"))    # no call service: urgent alerts repeat as texts
    states = {s.key: s for s in db.query(AlertState).filter_by(user_id=user_id, active=True).all()}
    seen = set()
    for c in conds:
        if c["key"] in seen:
            continue
        seen.add(c["key"])
        st = states.get(c["key"])
        if st is None:
            st = AlertState(user_id=user_id, key=c["key"][:160], kind=c["kind"], title=c["title"][:160],
                            message=c["sms"], first_seen=now, last_seen=now, texts=0, calls=0,
                            active=True, calling=False)
            db.add(st)
            db.flush()
            states[c["key"]] = st
        st.last_seen, st.title, st.message = now, c["title"][:160], c["sms"]
        age = (now - st.first_seen).total_seconds()
        if age < c["grace"] or st.acked_at:
            continue
        want_call = cfg["calls"] and (c["call_now"] or (c["call_after"] is not None and age >= c["call_after"]))
        if want_call:
            st.calling = True
        urgent_due = (want_call and st.calls < cfg["call_max"]
                      and (st.last_call_at is None
                           or (now - st.last_call_at).total_seconds() >= cfg["call_repeat_s"]))
        if st.texts == 0 and not (urgent_due and not can_call):
            send_text(db, user_id, cfg, notifier, c["sms"], state_id=st.id)
            st.texts = 1
        if urgent_due:
            if can_call:
                place_call(db, user_id, notifier, c["speech"], st.id)
            else:                                # Telegram only: repeat it loudly until fixed or acknowledged
                send_text(db, user_id, cfg, notifier,
                          f"\U0001F6A8 URGENT {st.calls + 1}/{cfg['call_max']}: {c['sms']}\n"
                          f"Acknowledge in Mission Control to stop the repeats.",
                          action="urgent", state_id=st.id)
                st.texts = max(st.texts, 1)
            st.calls += 1
            st.last_call_at = now

    for key, st in states.items():
        if key in seen or (now - st.last_seen).total_seconds() < RESOLVE_AFTER_S:
            continue
        st.active, st.resolved_at = False, now
        if cfg["notify_resolved"] and (st.texts or st.calls):
            send_text(db, user_id, cfg, notifier, f"Illustrade resolved: {st.title}.",
                      action="resolved", state_id=st.id)
    db.commit()


_last_run: Optional[datetime] = None


def run(db: Session) -> None:
    """One pass, called by the hub poller every POLL_SECONDS."""
    global _last_run
    if not engine_on():
        return
    uid = pool_owner_id()
    if uid is None:
        return
    cfg = load_settings(db, uid)
    _last_run = datetime.utcnow()
    if not cfg["enabled"]:
        return
    import mission                       # lazy: mission imports this module
    summary = mission.build_summary(db, uid)
    conds = evaluate(summary, cfg, mission.live_price)
    process(db, uid, conds, cfg, Notifier(cfg["phone"]))


# ═══════════════════════════════════════════════════════════════════════════
# Mission Control block + routes
# ═══════════════════════════════════════════════════════════════════════════

def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() + "Z" if dt else None


def _state_out(s: AlertState) -> dict:
    return {"id": s.id, "kind": s.kind, "title": s.title, "message": s.message,
            "calling": s.calling, "texts": s.texts, "calls": s.calls,
            "first_seen": _iso(s.first_seen), "acked": s.acked_at is not None}


def block(db: Session, user_id: int) -> dict:
    cfg = load_settings(db, user_id)
    active = (db.query(AlertState).filter_by(user_id=user_id, active=True)
              .order_by(AlertState.first_seen.desc()).all())
    logs = (db.query(AlertLog).filter_by(user_id=user_id)
            .order_by(AlertLog.at.desc(), AlertLog.id.desc()).limit(LOG_LIMIT).all())
    return {
        "enabled": cfg["enabled"], "engine": engine_on(),
        "last_run": _iso(_last_run), "channels": Notifier(cfg["phone"]).ready(),
        "active": [_state_out(s) for s in active],
        "log": [{"id": l.id, "at": _iso(l.at), "action": l.action, "channel": l.channel,
                 "message": l.message, "ok": l.ok, "error": l.error} for l in logs],
    }


router = APIRouter(prefix="/mission/alerts", tags=["Mission Control alerts"])
public_router = APIRouter(tags=["Mission Control alerts"])


@router.get("")
def get_alerts(db: Session = Depends(get_db), user: User = Depends(require_pool_owner)):
    return block(db, user.id)


@router.get("/settings")
def get_settings(db: Session = Depends(get_db), user: User = Depends(require_pool_owner)):
    return load_settings(db, user.id)


@router.put("/settings")
def put_settings(body: SettingsBody, db: Session = Depends(get_db), user: User = Depends(require_pool_owner)):
    data = body.model_dump()
    if data["near_call_pct"] > data["near_text_pct"]:
        raise HTTPException(422, "The call distance must not be larger than the text distance.")
    row = db.get(AlertSetting, user.id)
    if row is None:
        row = AlertSetting(user_id=user.id)
        db.add(row)
    row.settings_json, row.updated_at = json.dumps(data), datetime.utcnow()
    db.commit()
    return load_settings(db, user.id)


class TestBody(BaseModel):
    channel: str = Field(..., pattern="^(sms|telegram|call)$")


@router.post("/test")
def test_channel(body: TestBody, db: Session = Depends(get_db), user: User = Depends(require_pool_owner)):
    cfg = load_settings(db, user.id)
    n = Notifier(cfg["phone"])
    if body.channel == "call":
        ok, err = n.call("This is a test call from Illustrade Mission Control. Your alerts are working.")
        text = "test call"
    else:
        text = "Illustrade test: Mission Control alerts reach you on this channel."
        ok, err = n.sms(text) if body.channel == "sms" else n.telegram(text)
    _log(db, user.id, "test", body.channel, text, ok, err)
    db.commit()
    if not ok:
        raise HTTPException(502, err or "send failed")
    return {"ok": True}


def _ack(db: Session, user_id: int, st: AlertState, via: str) -> None:
    if st.acked_at is None:
        st.acked_at = datetime.utcnow()
        _log(db, user_id, "ack", via, f"Acknowledged: {st.title}", state_id=st.id)


@router.post("/ack-all")
def ack_all(db: Session = Depends(get_db), user: User = Depends(require_pool_owner)):
    for st in db.query(AlertState).filter_by(user_id=user.id, active=True).all():
        _ack(db, user.id, st, "app")
    db.commit()
    return block(db, user.id)


@router.post("/{state_id}/ack")
def ack_one(state_id: int, db: Session = Depends(get_db), user: User = Depends(require_pool_owner)):
    st = db.query(AlertState).filter_by(id=state_id, user_id=user.id).first()
    if st is None:
        raise HTTPException(404, "Alert not found.")
    _ack(db, user.id, st, "app")
    db.commit()
    return block(db, user.id)


@public_router.post("/alerts/voice-ack")
async def voice_ack(request: Request, s: int, t: str, db: Session = Depends(get_db)):
    """Twilio posts here when a key is pressed on an alert call."""
    if not _ack_secret() or not hmac.compare_digest(t, ack_signature(s)):
        raise HTTPException(403, "Forbidden.")
    form = await request.form()
    digit = str(form.get("Digits", ""))
    st = db.get(AlertState, s)
    if st is not None and digit == "1":
        _ack(db, st.user_id, st, "phone")
        db.commit()
        say = "Acknowledged. No more calls for this alert. Good luck."
    else:
        say = "Not acknowledged. Press 1 next time to stop the calls."
    return Response(f'<Response><Say voice="Polly.Joanna">{say}</Say></Response>', media_type="text/xml")


@public_router.get("/health")
def health():
    """Cheap target for an uptime pinger, so the server never sleeps while trades are open."""
    return {"ok": True, "time": int(time.time()), "alerts_engine": engine_on(),
            "alerts_last_run": _iso(_last_run)}
