"""
Closed-trade journal tests, run with:  venv/Scripts/python backend/test_journal.py

Same setup as test_mission.py: a TEMPORARY sqlite database (DATABASE_URL is
forced before anything is imported). Exchange calls and live prices are faked.
Every expected number is worked out by hand in the comment next to it.
"""

import io
import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

TMP = tempfile.mkdtemp()
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(TMP) / 'journal_test.db').as_posix()}"
os.environ["POOL_OWNER_USER_ID"] = "1"
os.environ["JOURNAL_TZ"] = "America/Chicago"
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastapi.testclient import TestClient                    # noqa: E402

import main                                                  # noqa: E402  (registers every table + route)
import hub                                                   # noqa: E402
import journal                                               # noqa: E402
import mission                                               # noqa: E402
from auth import get_current_user, require_pool_owner        # noqa: E402
from database import Base, SessionLocal, Trade, User, engine  # noqa: E402

Base.metadata.create_all(bind=engine)
db = SessionLocal()
db.add(User(id=1, username="owner", email="o@x.test", hashed_password="x", is_active=True))
db.commit()

owner = lambda: db.get(User, 1)                              # noqa: E731
main.app.dependency_overrides[require_pool_owner] = owner
main.app.dependency_overrides[get_current_user] = owner
client = TestClient(main.app)

PASSED = []


def check(name, cond, extra=""):
    if not cond:
        print(f"FAIL  {name} {extra}")
        sys.exit(1)
    PASSED.append(name)
    print(f"ok    {name}")


def near(a, b, tol=1e-6):
    return a is not None and abs(a - b) <= tol


def pos(ext, symbol, side, qty, avg, upnl, margin, lev=10, liq=None):
    return {"external_id": ext, "symbol": symbol, "side": side, "qty": qty, "avg_entry": avg,
            "unrealized_pnl": upnl, "margin": margin, "leverage": lev, "liq_price": liq,
            "margin_mode": "isolated"}


def feed(device, positions, exchange="kcex"):
    hub.apply_state(db, user_id=1, exchange=exchange, device=device, source="browser",
                    credential_id=None, positions=positions, orders=[])


def row(device, ext):
    db.expire_all()
    return db.query(hub.HubPosition).filter_by(user_id=1, device=device, external_id=ext).first()


def age(device, ext, closed_ago, feed_ago):
    """Push a close (and the feed's last report) back in time."""
    now = datetime.utcnow()
    r = row(device, ext)
    r.closed_at = now - timedelta(seconds=closed_ago)
    f = db.query(hub.HubFeed).filter_by(user_id=1, device=device).first()
    if f is not None:
        f.last_at = now - timedelta(seconds=feed_ago)
    db.commit()


def trades():
    db.expire_all()
    return db.query(Trade).filter_by(user_id=1, source="auto").order_by(Trade.id).all()


# ── 1. Pure helpers ────────────────────────────────────────────────────────
check("symbol BTCUSDT", journal.tracker_symbol("BTCUSDT") == "BTC/USDT")
check("symbol XAUT_USDT", journal.tracker_symbol("XAUT_USDT") == "XAUT/USDT")
check("symbol usdc", journal.tracker_symbol("eth-usdc") == "ETH/USDC")
# 24 Nov 2026 is CST (UTC-6): 22:00 UTC -> 16:00 wall clock
check("local time CST", journal.local_time(datetime(2026, 11, 24, 22, 0)) == datetime(2026, 11, 24, 16, 0))
# 1 Jul 2026 is CDT (UTC-5): 22:00 UTC -> 17:00
check("local time CDT", journal.local_time(datetime(2026, 7, 1, 22, 0)) == datetime(2026, 7, 1, 17, 0))

# ── 2. Off by default: a close is not logged ───────────────────────────────
s = client.get("/mission/journal").json()
check("off by default", s["enabled"] is False and s["recent"] == [])
feed("KCEX 2", [pos("SOLUSDT:long", "SOLUSDT", "long", 10, 200, 5, 200)])
feed("KCEX 2", [])
age("KCEX 2", "SOLUSDT:long", 4000, 0)
check("off: nothing logged", journal.run(db) == 0 and trades() == [])

# ── 3. Switch on: only closes after that moment ────────────────────────────
s = client.put("/mission/journal", json={"enabled": True}).json()
check("switched on", s["enabled"] is True and s["since"])
# The tests below age closes by minutes; move the switch-on back 1 h (the SOL close, 4000 s ago, stays before it)
st = db.get(journal.HubJournalSetting, 1)
st.since = datetime.utcnow() - timedelta(hours=1)
db.commit()
check("old close not back-filled", journal.run(db) == 0 and trades() == [])

# ── 4. Page reader: adds, a partial close, then the full close ─────────────
# A: open 0.01 BTC @ 90000, margin $90 (10x), uPnL +$5
feed("KCEX 2", [pos("BTCUSDT:long", "BTCUSDT", "long", 0.01, 90000, 5, 90)])
# B: ladder entry: size 0.02, margin $180, avg 89000 -> entries 2
feed("KCEX 2", [pos("BTCUSDT:long", "BTCUSDT", "long", 0.02, 89000, -2, 180)])
# price wiggle: size and margin unchanged -> nothing counted
feed("KCEX 2", [pos("BTCUSDT:long", "BTCUSDT", "long", 0.02, 89000, 20, 180)])
# C: half closed: size 0.01, margin $90. Realized = last uPnL 20 x 1/2 = $10
feed("KCEX 2", [pos("BTCUSDT:long", "BTCUSDT", "long", 0.01, 89000, 10, 90)])
t = db.get(journal.HubTrack, row("KCEX 2", "BTCUSDT:long").id)
check("track: entries 2", t.entries == 2)
check("track: partial realized $10", near(t.realized_est, 10))
check("track: peaks", near(t.max_qty, 0.02) and near(t.max_margin, 180))
# D: gone from the page
feed("KCEX 2", [])
check("inside grace: not logged", journal.run(db) == 0)
# closed 200 s ago but the feed last reported 150 s ago (before close + 120 s): not confirmed
age("KCEX 2", "BTCUSDT:long", 200, 150)
check("feed not confirmed: not logged", journal.run(db) == 0)
age("KCEX 2", "BTCUSDT:long", 200, 0)
check("logged once confirmed", journal.run(db) == 1)
T = trades()
b = T[0]
# pnl = 10 (partial) + 10 (last uPnL) = $20
# exit = 89000 + 20 / 0.02 = 90000 ; roe = 20 / 180 = 11.11 %
check("trade pair/side", b.symbol == "BTC/USDT" and b.side == "long")
check("trade pnl $20", near(b.pnl, 20) and b.is_win)
check("trade exit 90000", near(b.exit_price, 90000) and near(b.entry_price, 89000))
check("trade size 0.02 coins", near(b.quantity, 0.02))
check("trade roe 11.11", near(b.roe, 11.11))
check("trade entries 2, 10x", b.entries == 2 and b.leverage == 10)
check("trade note says estimated", "KCEX 2" in b.notes and "estimated" in b.notes and b.exchange == "KCEX")
check("trade times local + duration", b.close_time > b.open_time and b.duration_minutes >= 0)
check("run again: no duplicate", journal.run(db) == 0 and len(trades()) == 1)

# ── 5. A page that renders nothing for a moment is the same trade ──────────
feed("KCEX Main", [pos("ETHUSDT:short", "ETHUSDT", "short", 1, 3000, -4, 300)])
opened = row("KCEX Main", "ETHUSDT:short").opened_at
feed("KCEX Main", [])                                                   # glitch
check("glitch closes the row", row("KCEX Main", "ETHUSDT:short").status == "closed")
feed("KCEX Main", [pos("ETHUSDT:short", "ETHUSDT", "short", 1, 3000, -3, 300)])   # back within grace
r = row("KCEX Main", "ETHUSDT:short")
check("glitch: reopened, open time kept", r.status == "open" and r.closed_at is None and r.opened_at == opened)
check("glitch: nothing logged", journal.run(db) == 0 and len(trades()) == 1)

# ── 6. Same pair later (after it was logged) is a new trade ────────────────
feed("KCEX 2", [pos("BTCUSDT:long", "BTCUSDT", "long", 0.005, 95000, 1, 47.5)])
r = row("KCEX 2", "BTCUSDT:long")
t = db.get(journal.HubTrack, r.id)
check("new cycle: tracker reset", r.status == "open" and t.entries == 1 and near(t.realized_est, 0)
      and near(t.max_qty, 0.005))

# ── 7. Bitunix: exact numbers from position history ────────────────────────
HISTORY = {}


class FakeBitunix:
    def _get(self, path, query=None):
        assert path.endswith("get_history_positions")
        h = HISTORY.get(query["positionId"])
        return {"code": 0, "data": {"positionList": [h] if h else [], "total": 1 if h else 0}}


hub.make_client = lambda cred: FakeBitunix()
db.add(hub.HubCredential(user_id=1, exchange="bitunix", device="Bitunix", api_key_enc="x",
                         api_secret_enc="x", key_hint="ab…yz", active=True))
db.commit()
cred = db.query(hub.HubCredential).filter_by(device="Bitunix").first()


def bitunix(positions):
    hub.apply_state(db, user_id=1, exchange="bitunix", device="Bitunix", source="api",
                    credential_id=cred.id, positions=positions, orders=[])


bitunix([pos("9001", "XRPUSDT", "short", 100, 2.0, 1.5, 40, lev=5)])
bitunix([])
age("Bitunix", "9001", 200, 0)
check("bitunix: history not there yet, wait", journal.run(db) == 0)
# 100 XRP short 2.00 -> 1.90: gross $10, fee $0.12, funding -$0.03
# net = 10 - 0.12 - 0.03 = $9.85 ; margin = 2.0 x 100 / 5 = $40 ; roe = 10 / 40 = 25 %
HISTORY["9001"] = {"positionId": "9001", "symbol": "XRPUSDT", "side": "SHORT", "maxQty": "100",
                   "entryPrice": "2.0", "closePrice": "1.9", "leverage": 5, "fee": "0.12",
                   "funding": "-0.03", "realizedPNL": "10", "ctime": 1796040000000,   # 2026-11-30 12:00 UTC
                   "mtime": 1796047200000}                                             # 2026-11-30 14:00 UTC
check("bitunix: logged from history", journal.run(db) == 1)
x = trades()[-1]
check("bitunix pnl net $9.85", near(x.pnl, 9.85))
check("bitunix roe 25 on gross", near(x.roe, 25.0))
check("bitunix prices/size", near(x.entry_price, 2.0) and near(x.exit_price, 1.9) and near(x.quantity, 100))
# 12:00 / 14:00 UTC -> 06:00 / 08:00 CST, 120 minutes
check("bitunix exchange times", x.open_time == datetime(2026, 11, 30, 6, 0)
      and x.close_time == datetime(2026, 11, 30, 8, 0) and x.duration_minutes == 120)
check("bitunix note has fees", "exchange position history" in x.notes and "fees $0.12" in x.notes)

# history never shows up: after 10 min it falls back to the estimate
bitunix([pos("9002", "DOGEUSDT", "long", 1000, 0.40, -8, 40)])
bitunix([])
age("Bitunix", "9002", 300, 0)
check("bitunix: missing history, still waiting", journal.run(db) == 0)
age("Bitunix", "9002", 700, 0)
check("bitunix: falls back to estimate", journal.run(db) == 1)
d = trades()[-1]
# last uPnL -$8 ; exit = 0.40 + (-8 / 1000) = 0.392 ; roe = -8 / 40 = -20 %
check("fallback numbers", near(d.pnl, -8) and near(d.exit_price, 0.392) and near(d.roe, -20.0)
      and not d.is_win and "estimated" in d.notes)

# ── 8. Trades entered by hand: Log & close, or Remove ──────────────────────
mission.live_price = lambda sym: {"BTCUSDT": 60000.0}.get(mission.norm_symbol(sym))
base = {"account": "LBank", "exchange": "lbank", "symbol": "BTCUSDT", "side": "long",
        "leverage": 5, "avg_entry": 57500, "margin": 30}
mid = client.post("/mission/manual", json=base).json()["id"]
check("manual: Log & close", client.delete(f"/mission/manual/{mid}?log=true").status_code == 204)
m = trades()[-1]
# qty = 30 x 5 / 57500 = 0.0026087 BTC ; pnl = (60000 - 57500) x qty = 6.5217 ; roe = 6.5217 / 30 = 21.74 %
q = 30 * 5 / 57500
check("manual numbers", near(m.pnl, round(2500 * q, 4)) and near(m.exit_price, 60000, 1e-4)
      and near(m.roe, round(2500 * q / 30 * 100, 2)) and "by hand" in m.notes)
mid2 = client.post("/mission/manual", json=base).json()["id"]
n_before = len(trades())
check("manual: Remove does not log", client.delete(f"/mission/manual/{mid2}").status_code == 204
      and len(trades()) == n_before)
mid3 = client.post("/mission/manual", json={**base, "symbol": "PEPEUSDT"}).json()["id"]
r = client.delete(f"/mission/manual/{mid3}?log=true")
check("manual: no live price -> 409, stays open", r.status_code == 409
      and client.get("/mission/summary").json()["totals"]["open"] >= 1
      and db.query(hub.HubPosition).filter_by(id=mid3).first().status == "open")
check("manual: closing twice -> 409", client.delete(f"/mission/manual/{mid}?log=true").status_code == 409)

# ── 9. Summary block, undo ─────────────────────────────────────────────────
s = client.get("/mission/summary").json()["journal"]
check("summary block", s["enabled"] and len(s["recent"]) == 4 and s["recent"][0]["status"] == "logged")
jid = next(j["id"] for j in s["recent"] if j["symbol"] == "BTC/USDT" and j["account"] == "KCEX 2")
tid = b.id
s = client.post(f"/mission/journal/{jid}/undo").json()
check("undo deletes the trade", db.query(Trade).filter_by(id=tid).first() is None)
check("undo keeps it undone", next(j for j in s["recent"] if j["id"] == jid)["status"] == "undone")
check("undone is not logged again", journal.run(db) == 0)
check("undo unknown -> 404", client.post("/mission/journal/99999/undo").status_code == 404)

# ── 10. CSV import skips trades already logged automatically ───────────────
x = db.query(Trade).filter_by(id=x.id).first()
ot = (x.open_time + timedelta(minutes=2)).isoformat()
ct = (x.close_time - timedelta(minutes=3)).isoformat()
far = (x.close_time + timedelta(hours=3)).isoformat()
csv = ("symbol,side,entry_price,exit_price,quantity,pnl,roe,leverage,risk_reward,entries,open_time,close_time,notes\n"
       f"XRP/USDT,short,2.0,1.9,100,9.80,25,5,,1,{ot},{ct},\n"
       f"XRP/USDT,short,2.0,1.9,100,9.80,25,5,,1,{ot},{far},\n")
r = client.post("/import", files={"file": ("b.csv", io.BytesIO(csv.encode()), "text/csv")}).json()
check("import: auto-logged twin skipped, other kept", r["imported"] == 1 and r["skipped"] == 1
      and "already logged automatically" in " ".join(r["errors"]))

# ── 10b. Exchange column + the journal API with auto-logged trades ─────────
check("auto trade has its exchange", x.exchange == "Bitunix")
check("hand-entered trade exchange", next(t for t in trades() if "by hand" in (t.notes or "")).exchange == "LBank")
r = client.get("/trades")
check("GET /trades works with auto trades", r.status_code == 200
      and any(t["source"] == "auto" and t["exchange"] == "Bitunix" for t in r.json()), r.text[:200])
imp = next(t for t in r.json() if t["source"] == "import")
check("CSV import reads the exchange column (blank here)", imp["exchange"] is None)
csv2 = ("symbol,side,entry_price,exit_price,quantity,pnl,roe,leverage,risk_reward,entries,open_time,close_time,exchange,notes\n"
        "ETH/USDT,long,3000,3100,1,100,33,10,,1,2026-01-05T10:00:00,2026-01-05T11:00:00,  LBank ,hi\n")
client.post("/import", files={"file": ("c.csv", io.BytesIO(csv2.encode()), "text/csv")})
e = next(t for t in client.get("/trades").json() if t["notes"] == "hi")
check("CSV import keeps the exchange, trimmed", e["exchange"] == "LBank")
body = {"symbol": "SOL/USDT", "side": "short", "entry_price": 150, "exit_price": 140, "quantity": 1, "pnl": 10,
        "open_time": "2026-01-06T10:00:00", "close_time": "2026-01-06T12:00:00", "exchange": "KCEX"}
r = client.post("/trades", json=body)
check("form trade saves the exchange", r.status_code == 201 and r.json()["exchange"] == "KCEX", r.text[:200])
r = client.put(f"/trades/{r.json()['id']}", json={"exchange": "Bitunix"})
check("edit changes the exchange", r.status_code == 200 and r.json()["exchange"] == "Bitunix")
check("too-long exchange rejected", client.post("/trades", json={**body, "exchange": "X" * 31}).status_code == 422)
out = client.get("/export").text.splitlines()
check("export has exchange before notes", out[0].endswith("close_time,exchange,notes") and any(",Bitunix," in l for l in out))
check("template has exchange before notes", client.get("/template").text.splitlines()[0].endswith("exchange,notes"))

# ── 11. Switching off stops logging; switching on again does not back-fill ─
client.put("/mission/journal", json={"enabled": False})
feed("KCEX Main", [])                 # the ETH short closes while off
age("KCEX Main", "ETHUSDT:short", 300, 0)
check("off: not logged", journal.run(db) == 0)
client.put("/mission/journal", json={"enabled": True})
check("on again: no back-fill", journal.run(db) == 0)

print(f"\n{len(PASSED)} checks passed")
