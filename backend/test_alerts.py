"""
Mission Control alert tests, run with:  venv/Scripts/python backend/test_alerts.py

A TEMPORARY sqlite database (DATABASE_URL is forced before anything is imported).
Nothing is sent anywhere: a fake notifier records every text and call, and the
route tests run with no Twilio / Telegram keys set.

Every expected number is worked out by hand in the comment next to it.
"""

import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

TMP = tempfile.mkdtemp()
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(TMP) / 'alerts_test.db').as_posix()}"
os.environ["POOL_OWNER_USER_ID"] = "1"
os.environ["HUB_INGEST_TOKEN"] = "test-secret"
for k in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_FROM_NUMBER", "TELEGRAM_BOT_TOKEN",
          "TELEGRAM_CHAT_ID", "ALERT_TO_NUMBER", "CALLMEBOT_USER", "CALLMEBOT_LANG", "ALERTS_ENABLED", "ALERTS_PUBLIC_URL", "RENDER_EXTERNAL_URL"):
    os.environ.pop(k, None)
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastapi import FastAPI                                  # noqa: E402
from fastapi.testclient import TestClient                    # noqa: E402

import alerts                                                # noqa: E402
import hub                                                   # noqa: E402
import hub_ladder                                            # noqa: E402,F401  (tables for the summary)
import journal                                               # noqa: E402,F401
import ladder_history                                        # noqa: E402,F401
import ladder_check                                          # noqa: E402
import mission                                               # noqa: E402
from auth import require_pool_owner                          # noqa: E402
from database import Base, SessionLocal, User, engine        # noqa: E402

# config.py loads backend/.env on import: drop any real channel settings again
for k in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_FROM_NUMBER", "TELEGRAM_BOT_TOKEN",
          "TELEGRAM_CHAT_ID", "ALERT_TO_NUMBER", "CALLMEBOT_USER", "CALLMEBOT_LANG", "ALERTS_ENABLED",
          "ALERTS_PUBLIC_URL", "RENDER_EXTERNAL_URL"):
    os.environ.pop(k, None)

Base.metadata.create_all(bind=engine)
db0 = SessionLocal()
db0.add(User(id=1, username="owner", email="owner@example.com", hashed_password="x", is_active=True))
db0.commit()
db0.close()

PASSED = []


def check(name, cond, extra=""):
    if not cond:
        print(f"FAIL  {name} {extra}")
        sys.exit(1)
    PASSED.append(name)
    print(f"ok    {name}")


CFG = dict(alerts.DEFAULTS, enabled=True, text_channels=["telegram"])


def summary(positions, accounts=None):
    return {"accounts": accounts or [{"name": "KCEX Main", "exchange": "kcex", "open": len(positions),
                                      "feed": {"status": "live", "age_seconds": 5}}],
            "positions": positions}


def pos(plan_check, *, liq=90000.0, pending=(), mark=None, manual=False, account="KCEX Main", liq_dist=None):
    return {"account": account, "exchange": "kcex", "symbol": "BTCUSDT", "side": "long", "manual": manual,
            "liq_price": liq, "liq_distance_pct": liq_dist, "mark_est": mark,
            "pending_entries": [{"price": p, "qty": 0.001} for p in pending], "plan_check": plan_check}


def pc(stage, checks, projection=(), stages=5, sl_projected=None):
    return {"stage": stage, "stages": stages, "sl_projected": sl_projected,
            "checks": [{"key": k, "status": v} for k, v in checks.items()],
            "projection": [{"entry_no": n, "price": p} for n, p in projection]}


price = lambda v: (lambda sym: v)        # noqa: E731
kinds = lambda conds: sorted(c["kind"] for c in conds)   # noqa: E731

# ── 1. Rules ─────────────────────────────────────────────────────────────
# E3 belongs at 91,350. Price 93,000: (93000-91350)/93000 = 1.774% away
# -> outside both the 1.0% text and 0.5% call distances: text only (after grace), no call yet.
p = pos(pc(2, {"next_entry": "Missing", "tp": "OK"}, [(3, 91350.0)]))
c = alerts.evaluate(summary([p]), CFG, price(93000.0))
check("missing E3 is raised", kinds(c) == ["missing"], kinds(c))
check("missing key names the entry", c[0]["key"] == "missing|KCEX Main|BTCUSDT|long|E3", c[0]["key"])
check("missing far away: no immediate call", c[0]["call_now"] is False)
check("missing escalates by time", c[0]["call_after"] == 600 and c[0]["grace"] == 60)
check("missing text says where it belongs", "91,350.0" in c[0]["sms"] and "1.77%" in c[0]["sms"], c[0]["sms"])

# Price 91,700: (91700-91350)/91700 = 0.3817% <= 0.5% -> call now
c = alerts.evaluate(summary([p]), CFG, price(91700.0))
check("missing close to target: call now", c[0]["call_now"] is True)
# Price already below the target (91,300): distance -0.055% -> call now
c = alerts.evaluate(summary([p]), CFG, price(91300.0))
check("missing past target: call now", c[0]["call_now"] is True)

# E2 missing after E1: no projected price (E2 is the trader's choice) -> time escalation only
p2 = pos(pc(1, {"next_entry": "Missing", "tp": "OK"}, []))
c = alerts.evaluate(summary([p2]), CFG, price(95000.0))
check("E2 missing with no target", kinds(c) == ["missing"] and c[0]["call_now"] is False
      and "your call (E2)" in c[0]["sms"], c)

# Order in place, price 92,000 vs order 91,350: 0.7065% <= 1% -> near text
p3 = pos(pc(2, {"next_entry": "OK", "tp": "OK"}, [(3, 91350.0)]), pending=[91350.0])
c = alerts.evaluate(summary([p3]), CFG, price(92000.0))
check("order in place and close: near text", kinds(c) == ["near"] and c[0]["call_now"] is False, c)
c = alerts.evaluate(summary([p3]), CFG, price(93000.0))       # 1.77% away
check("order in place and far: nothing", c == [], c)
c = alerts.evaluate(summary([p3]), dict(CFG, order_in_place_text=False), price(92000.0))
check("near text can be switched off", c == [], c)

# Feed cannot see orders: price 91,600 vs E3 91,350 -> 0.2729% -> blind, call now
p4 = pos(pc(2, {"next_entry": "Not readable", "tp": "Not readable"}, [(3, 91350.0)]))
c = alerts.evaluate(summary([p4]), CFG, price(91600.0))
check("unreadable feed near entry: blind + call", kinds(c) == ["blind"] and c[0]["call_now"] is True, c)
c = alerts.evaluate(summary([p4]), CFG, price(92200.0))       # 0.9219%: text, no call
check("unreadable feed 0.92% away: text only", kinds(c) == ["blind"] and c[0]["call_now"] is False, c)

# Stale feed: a "Missing" next entry is not trusted, the price check still runs
stale_acc = [{"name": "KCEX Main", "exchange": "kcex", "open": 1, "feed": {"status": "stale", "age_seconds": 400}}]
c = alerts.evaluate(summary([p], stale_acc), CFG, price(91600.0))
check("stale feed: blind price alert + stale text, no false 'missing'",
      kinds(c) == ["blind", "stale"], kinds(c))
c = alerts.evaluate(summary([p], stale_acc), dict(CFG, stale_text_s=0), price(95000.0))
check("stale text can be switched off", c == [], c)

# Last entry filled, no SL -> sl, call after the grace
p5 = pos(pc(5, {"next_entry": "OK", "sl": "Missing", "tp": "OK"}, [], sl_projected=86000.0))
c = alerts.evaluate(summary([p5]), CFG, price(95000.0))
check("no SL at the last entry", kinds(c) == ["sl"] and c[0]["call_after"] == 60
      and "86,000.0" in c[0]["sms"], c)
p5b = pos(pc(5, {"next_entry": "OK", "sl": "Not readable", "tp": "OK"}, []))
c = alerts.evaluate(summary([p5b]), CFG, price(95000.0))
check("SL not readable at the last entry: reminder, no call", kinds(c) == ["sl"]
      and c[0]["call_after"] is None and c[0]["key"].startswith("slcheck|"), c)

# TP missing
c = alerts.evaluate(summary([pos(pc(2, {"next_entry": "OK", "tp": "Missing"}, []), pending=[80000.0])]),
                    CFG, price(95000.0))
check("missing TP: text", kinds(c) == ["tp"], kinds(c))
c = alerts.evaluate(summary([pos(pc(2, {"next_entry": "OK", "tp": "Missing"}, []), pending=[80000.0])]),
                    dict(CFG, tp_alerts=False), price(95000.0))
check("TP alerts can be switched off", c == [], c)

# Liquidation: liq 90,000, price 90,800 -> (90800-90000)/90800 = 0.881% <= 1% -> call
c = alerts.evaluate(summary([pos(pc(2, {"next_entry": "OK", "tp": "OK"}, []), pending=[80000.0])]),
                    CFG, price(90800.0))
check("near liquidation: call now", kinds(c) == ["liq"] and c[0]["call_now"] is True, c)
# Short mirror: liq 100,000, price 99,500 -> (100000-99500)/99500 = 0.5025% -> call
ps = pos(None, liq=100000.0)
ps["side"] = "short"
c = alerts.evaluate(summary([ps]), CFG, price(99500.0))
check("short near liquidation: call", kinds(c) == ["liq"], c)
# No live price: falls back to the feed's mark estimate
c = alerts.evaluate(summary([pos(None, mark=90500.0)]), CFG, price(None))
check("no live price: uses the feed mark", kinds(c) == ["liq"], c)

# Legacy/unplanned ladder: only its placed order is known
c = alerts.evaluate(summary([pos({"stage": None, "checks": []}, pending=[91350.0])]), CFG, price(92000.0))
check("unplanned position near its order: near text", kinds(c) == ["near"], c)

# ── 2. Real ladder checker output feeds the rules ─────────────────────────
# E1 $15 + E2 $28.50 = $43.50 margin -> seeded at stage 2; liq 90,000 -> E3 at 90,000 x 1.015 = 91,350
position = {"account": "KCEX Main", "symbol": "BTCUSDT", "side": "long", "leverage": 5,
            "avg_entry": 100000.0, "margin": 43.5, "liq_price": 90000.0,
            "tp_price": 101000.0, "sl_price": None, "entries_readable": True, "tpsl_readable": True}
real = ladder_check.evaluate(ladder_check.DEFAULT_PLAN, position, [], [])
check("checker: stage 2, next entry missing", real["stage"] == 2 and
      next(x["status"] for x in real["checks"] if x["key"] == "next_entry") == "Missing", real)
c = alerts.evaluate(summary([pos(real)]), CFG, price(91700.0))
check("checker output -> missing E3 at 91,350 with a call",
      [x["kind"] for x in c] == ["missing"] and c[0]["call_now"] and "91,350.0" in c[0]["sms"], c)

# ── 3. Dispatch: grace, escalation, repeats, ack, resolve ─────────────────
class FakeNotifier:
    def __init__(self, ok=True, can_call=True):
        self.texts, self.calls, self.ok, self.can_call = [], [], ok, can_call

    def ready(self):
        return {"call": self.can_call}

    def telegram(self, t):
        self.texts.append(("telegram", t))
        return (True, None) if self.ok else (False, "down")

    def sms(self, t):
        self.texts.append(("sms", t))
        return (True, None) if self.ok else (False, "down")

    def call(self, speech, ack_url=None):
        self.calls.append((speech, ack_url))
        return (True, None) if self.ok else (False, "down")


db = SessionLocal()
T0 = datetime(2026, 12, 6, 12, 0, 0)
at = lambda s: T0 + timedelta(seconds=s)                     # noqa: E731
miss_far = alerts.evaluate(summary([p]), CFG, price(93000.0))     # text after 60 s, call after 600 s
n = FakeNotifier()
alerts.process(db, 1, miss_far, CFG, n, now=at(0))
check("inside the grace: nothing sent", n.texts == [] and n.calls == [])
alerts.process(db, 1, miss_far, CFG, n, now=at(61))
check("after the grace: one text", len(n.texts) == 1 and n.calls == [])
alerts.process(db, 1, miss_far, CFG, n, now=at(120))
check("same problem: no second text", len(n.texts) == 1)
alerts.process(db, 1, miss_far, CFG, n, now=at(600))
check("still missing at 600 s: first call", len(n.calls) == 1)
alerts.process(db, 1, miss_far, CFG, n, now=at(700))
check("call repeat waits 180 s", len(n.calls) == 1)
alerts.process(db, 1, miss_far, CFG, n, now=at(780))
alerts.process(db, 1, miss_far, CFG, n, now=at(960))
alerts.process(db, 1, miss_far, CFG, n, now=at(1140))
check("calls stop at call_max = 3", len(n.calls) == 3, len(n.calls))
st = db.query(alerts.AlertState).filter_by(user_id=1, active=True).one()
check("state counts texts and calls", st.texts == 1 and st.calls == 3 and st.calling)

# fixed: gone for 30 s is not yet resolved, gone 46 s is
alerts.process(db, 1, [], CFG, n, now=at(1170))
check("gone 30 s: still active", db.query(alerts.AlertState).filter_by(id=st.id).one().active)
alerts.process(db, 1, [], CFG, n, now=at(1186))
db.refresh(st)
check("gone 46 s: resolved + resolved text", not st.active and n.texts[-1][1].startswith("Illustrade resolved"),
      n.texts[-1])

# comes back: a fresh alert with its own grace
n2 = FakeNotifier()
alerts.process(db, 1, miss_far, CFG, n2, now=at(2000))
alerts.process(db, 1, miss_far, CFG, n2, now=at(2061))
check("problem back later: new alert, texted again", len(n2.texts) == 1)

# call_now: text + call on the first pass after the grace (liq has no grace)
n3 = FakeNotifier()
db.query(alerts.AlertState).update({"active": False})      # clean slate: the E3 alert above would resolve here
db.commit()
liq_c = alerts.evaluate(summary([pos(None)]), CFG, price(90500.0))
alerts.process(db, 1, liq_c, CFG, n3, now=at(3000))
check("liq: text and call at once", len(n3.texts) == 1 and len(n3.calls) == 1)
lst = db.query(alerts.AlertState).filter_by(user_id=1, active=True, kind="liq").one()
lst.acked_at = at(3010)
db.commit()
alerts.process(db, 1, liq_c, CFG, n3, now=at(3500))
check("acknowledged: no more calls", len(n3.calls) == 1)

# calls switched off: text only
n4 = FakeNotifier()
db.query(alerts.AlertState).update({"active": False})
db.commit()
alerts.process(db, 1, liq_c, dict(CFG, calls=False), n4, now=at(4000))
check("calls off: text only", len(n4.texts) == 1 and n4.calls == [])

# both text channels
n5 = FakeNotifier()
db.query(alerts.AlertState).update({"active": False})
db.commit()
alerts.process(db, 1, liq_c, dict(CFG, text_channels=["sms", "telegram"], calls=False), n5, now=at(5000))
check("sms + telegram both used", sorted(ch for ch, _ in n5.texts) == ["sms", "telegram"], n5.texts)

# no call service (Telegram only): urgent alerts repeat as texts, no plain text first
n7 = FakeNotifier(can_call=False)
db.query(alerts.AlertState).update({"active": False})
db.commit()
alerts.process(db, 1, liq_c, CFG, n7, now=at(7000))
check("telegram only: one URGENT 1/3 text, no call", n7.calls == [] and len(n7.texts) == 1
      and "URGENT 1/3" in n7.texts[0][1], n7.texts)
alerts.process(db, 1, liq_c, CFG, n7, now=at(7100))
check("telegram only: waits call_repeat_s", len(n7.texts) == 1)
alerts.process(db, 1, liq_c, CFG, n7, now=at(7180))
alerts.process(db, 1, liq_c, CFG, n7, now=at(7360))
alerts.process(db, 1, liq_c, CFG, n7, now=at(7540))
check("telegram only: stops at 3 urgent texts", [t for _, t in n7.texts if "URGENT" in t] and
      len(n7.texts) == 3 and "URGENT 3/3" in n7.texts[-1][1], n7.texts)
n8 = FakeNotifier(can_call=False)
db.query(alerts.AlertState).update({"active": False})
db.commit()
alerts.process(db, 1, miss_far, CFG, n8, now=at(8000))
alerts.process(db, 1, miss_far, CFG, n8, now=at(8061))
alerts.process(db, 1, miss_far, CFG, n8, now=at(8600))
check("telegram only: missing entry = plain text, then URGENT at 600 s",
      len(n8.texts) == 2 and "URGENT" not in n8.texts[0][1] and "URGENT 1/3" in n8.texts[1][1], n8.texts)

# failures are logged, not raised
n6 = FakeNotifier(ok=False)
db.query(alerts.AlertState).update({"active": False})
db.commit()
alerts.process(db, 1, liq_c, CFG, n6, now=at(6000))
bad = db.query(alerts.AlertLog).filter_by(ok=False).count()
check("failed sends are logged with the error", bad == 2, bad)
db.close()

# ── 4. Notifier and engine switch ─────────────────────────────────────────
nn = alerts.Notifier("")
check("no keys: nothing ready", nn.ready() == {"call": False, "call_via": None, "sms": False, "telegram": False,
                                                 "phone": "", "telegram_user": "", "twilio_keys": False}, nn.ready())
check("no keys: sms refuses with a reason", nn.sms("x") == (False, "Twilio is not configured on the server"))
check("no keys: telegram refuses with a reason", nn.telegram("x")[0] is False)
os.environ.update(TWILIO_ACCOUNT_SID="AC1", TWILIO_AUTH_TOKEN="t", TWILIO_FROM_NUMBER="+18005550000")
r = alerts.Notifier("+13465550123").ready()
check("twilio keys + phone: call and sms ready, phone masked",
      r["call"] and r["sms"] and r["phone"] == "+1******0123", r)
check("twilio wins over CallMeBot when both are set",
      (os.environ.update(CALLMEBOT_USER="@gm"), alerts.Notifier("+13465550123").call_via())[1] == "twilio")
for k in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_FROM_NUMBER"):
    os.environ.pop(k)

# CallMeBot: Telegram voice call, requests.get stubbed (nothing leaves the machine)
class FakeResp:
    def __init__(self, status, text):
        self.status_code, self.text = status, text

seen = []
real_get = alerts.requests.get
def fake_get(url, params=None, timeout=None):
    seen.append((url, dict(params or {})))
    return FakeResp(200, "<html><body>Call to @gm queued. Wait.</body></html>")
alerts.requests.get = fake_get
cm = alerts.Notifier("")
check("CallMeBot only: call ready via callmebot, no SMS", cm.ready()["call"] and cm.call_via() == "callmebot"
      and cm.ready()["sms"] is False and cm.ready()["telegram_user"] == "@gm", cm.ready())
ok, err = cm.call("x" * 400, ack_url="https://ignored")
check("CallMeBot call: https first, user, text cut to 256, no text copy, 2 repeats",
      ok and err is None and seen[0][0] == "https://api.callmebot.com/start.php"
      and seen[0][1]["user"] == "@gm" and len(seen[0][1]["text"]) == 256
      and seen[0][1]["cc"] == "no" and seen[0][1]["rpt"] == 2 and "lang" not in seen[0][1], seen)
alerts.requests.get = lambda url, params=None, timeout=None: FakeResp(200, "<p>Error: user not authorized. Send /start</p>")
ok, err = cm.call("hello")
check("CallMeBot error page is a failure with its text", not ok and "not authorized" in err, err)
page = ('<script>window.dataLayer = window.dataLayer || []; gtag("config","UA-1");</script>'
        '<p>Checking Authorization for @gm...</p><p>Authorization for user @gm is NOT granted</p>')
check("CallMeBot reply: script stripped, starts at the authorization line",
      alerts.callmebot_text(page) == "Checking Authorization for @gm... Authorization for user @gm is NOT granted",
      alerts.callmebot_text(page))
alerts.requests.get = lambda url, params=None, timeout=None: FakeResp(500, "")
check("CallMeBot HTTP 500 is a failure", cm.call("hello")[0] is False)
os.environ["CALLMEBOT_LANG"] = "en-GB-Standard-B"
seen.clear()
alerts.requests.get = fake_get
alerts.Notifier("").call("hi")
check("CALLMEBOT_LANG is passed when set", seen[0][1].get("lang") == "en-GB-Standard-B", seen)
os.environ.pop("CALLMEBOT_LANG")
calls_http = []
def https_down(url, params=None, timeout=None):
    calls_http.append(url)
    if url.startswith("https"):
        raise alerts.requests.exceptions.SSLError("bad cert")
    return FakeResp(200, "queued")
alerts.requests.get = https_down
check("CallMeBot falls back to http when https fails",
      cm.call("hello") == (True, None) and calls_http[-1].startswith("http://"), calls_http)
alerts.requests.get = real_get
os.environ.pop("CALLMEBOT_USER")
check("engine off unless ALERTS_ENABLED", alerts.engine_on() is False)
os.environ["ALERTS_ENABLED"] = "1"
check("engine on with ALERTS_ENABLED=1", alerts.engine_on() is True)
os.environ.pop("ALERTS_ENABLED")
check("no public URL: calls carry no press-1 link", alerts.ack_url(5) is None)
os.environ["ALERTS_PUBLIC_URL"] = "https://api.example.com/"
u = alerts.ack_url(5)
check("press-1 link is signed", u == f"https://api.example.com/alerts/voice-ack?s=5&t={alerts.ack_signature(5)}", u)

# ── 5. Routes ─────────────────────────────────────────────────────────────
app = FastAPI()
app.include_router(hub.router)
app.include_router(mission.router)
app.include_router(alerts.router)
app.include_router(alerts.public_router)
app.dependency_overrides[require_pool_owner] = lambda: User(id=1)
client = TestClient(app)
guarded = FastAPI()
guarded.include_router(alerts.router)
anon = TestClient(guarded)

check("settings need login", anon.get("/mission/alerts/settings").status_code == 401)
r = client.get("/mission/alerts/settings").json()
check("defaults: off, telegram, calls on", r["enabled"] is False and r["text_channels"] == ["telegram"] and r["calls"])
body = dict(alerts.DEFAULTS, enabled=True, phone="+1 (346) 555-0123", text_channels=["sms", "telegram"])
r = client.put("/mission/alerts/settings", json=body)
check("save settings, phone cleaned", r.status_code == 200 and r.json()["phone"] == "+13465550123"
      and r.json()["enabled"], r.text)
check("bad phone rejected", client.put("/mission/alerts/settings",
                                        json=dict(body, phone="3465550123")).status_code == 422)
check("call distance above text distance rejected",
      client.put("/mission/alerts/settings", json=dict(body, near_call_pct=2.0)).status_code == 422)
check("unknown channel rejected",
      client.put("/mission/alerts/settings", json=dict(body, text_channels=["fax"])).status_code == 422)
r = client.post("/mission/alerts/test", json={"channel": "telegram"})
check("test with no keys: 502 with the reason", r.status_code == 502 and "not configured" in r.text, r.text)
s = client.get("/mission/summary").json()
check("summary carries the alerts block", "alerts" in s and s["alerts"]["enabled"] is True
      and s["alerts"]["engine"] is False and any(l["action"] == "test" for l in s["alerts"]["log"]),
      s.get("alerts"))

db = SessionLocal()
live = alerts.AlertState(user_id=1, key="k1", kind="missing", title="t", message="m", active=True,
                         first_seen=datetime.utcnow(), last_seen=datetime.utcnow())
db.add(live)
db.commit()
sid = live.id
db.close()
r = client.post(f"/mission/alerts/{sid}/ack")
check("ack from the app", r.status_code == 200 and any(a["id"] == sid and a["acked"] for a in r.json()["active"]))
check("ack unknown id: 404", client.post("/mission/alerts/999999/ack").status_code == 404)
check("voice ack bad signature: 403",
      client.post(f"/alerts/voice-ack?s={sid}&t=nope", data={"Digits": "1"}).status_code == 403)
db = SessionLocal()
live2 = alerts.AlertState(user_id=1, key="k2", kind="sl", title="t2", message="m", active=True,
                          first_seen=datetime.utcnow(), last_seen=datetime.utcnow())
db.add(live2)
db.commit()
sid2 = live2.id
db.close()
r = client.post(f"/alerts/voice-ack?s={sid2}&t={alerts.ack_signature(sid2)}", data={"Digits": "2"})
check("voice ack other key: not acked", r.status_code == 200 and "Not acknowledged" in r.text)
r = client.post(f"/alerts/voice-ack?s={sid2}&t={alerts.ack_signature(sid2)}", data={"Digits": "1"})
db = SessionLocal()
check("voice ack press 1: acked, TwiML answer", r.status_code == 200 and "Acknowledged" in r.text
      and db.get(alerts.AlertState, sid2).acked_at is not None)
db.close()
r = client.post("/mission/alerts/ack-all")
check("ack all", all(a["acked"] for a in r.json()["active"]))
h = client.get("/health")
check("health is public", h.status_code == 200 and h.json()["ok"] is True)

print(f"\n{len(PASSED)} checks passed")
