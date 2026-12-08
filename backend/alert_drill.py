"""
Alert fire drill: proves the real alert channels work, from this PC, before deploy.

    venv\\Scripts\\python backend\\alert_drill.py          all three steps
    venv\\Scripts\\python backend\\alert_drill.py text     1. Telegram message (Prometheus bot)
    venv\\Scripts\\python backend\\alert_drill.py call     2. Telegram voice call (CallMeBot)
    venv\\Scripts\\python backend\\alert_drill.py engine   3. full alert engine on a fake trade

Safe by design
--------------
* Uses a THROWAWAY sqlite database in a temp folder: your real database (local or
  Neon) is never opened, nothing is written to it.
* Reads TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID and CALLMEBOT_USER from backend/.env.
  Nothing else is sent anywhere; no exchange is touched.
* Step 3 invents a manual BTCUSDT long on an account named "DRILL" whose
  liquidation price sits 0.5% under the live Bitunix price. The engine must send
  one Telegram text + one Telegram call, then a "Resolved" text after the fake
  trade is closed. Every message says DRILL.
"""

import os
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(tempfile.mkdtemp()) / 'alert_drill.db').as_posix()}"
os.environ["POOL_OWNER_USER_ID"] = "1"
sys.path.insert(0, str(HERE))

try:                                   # same fix as main.py for Windows HTTPS interception
    import truststore
    truststore.inject_into_ssl()
except Exception:
    pass

from dotenv import load_dotenv         # noqa: E402
load_dotenv(HERE / ".env", override=False)   # never overrides the temp DATABASE_URL above

import alerts                          # noqa: E402
import hub                             # noqa: E402
import hub_ladder                      # noqa: E402,F401  (tables for the summary)
import journal                         # noqa: E402,F401
import ladder_history                  # noqa: E402,F401
import mission                         # noqa: E402
from database import Base, SessionLocal, User, engine   # noqa: E402

if engine.url.get_backend_name() != "sqlite" or "alert_drill" not in str(engine.url):
    sys.exit("ABORT: the drill must run on its throwaway sqlite database, not " + engine.url.get_backend_name())

OK, BAD = "PASS", "FAIL"
results = []


def report(step: str, ok: bool, detail: str = "") -> None:
    results.append((step, ok))
    print(f"[{OK if ok else BAD}] {step}" + (f"  ->  {detail}" if detail else ""))


def step_text() -> None:
    n = alerts.Notifier("")
    if not n.ready()["telegram"]:
        report("1. Telegram message", False, "TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID missing in backend/.env")
        return
    ok, err = n.telegram("Illustrade DRILL 1/3: Mission Control alerts reach you through Prometheus. "
                         "No action needed.")
    report("1. Telegram message", ok, err or "check Telegram: a DRILL 1/3 message from Prometheus")


def step_call() -> None:
    n = alerts.Notifier("")
    if not n.cmb_user:
        report("2. Telegram voice call", False, "CALLMEBOT_USER is empty in backend/.env (put @yourusername)")
        return
    ok, err = n.callmebot("Illustrade drill, step 2. This is a test call from Mission Control. "
                          "Your urgent alerts will ring like this.")
    report("2. Telegram voice call", ok, err or f"CallMeBot accepted it: {n.cmb_user} should ring within a minute")


def step_engine() -> None:
    price = mission.live_price("BTCUSDT")
    if not price:
        report("3. Alert engine", False, "could not read the live BTCUSDT price from Bitunix")
        return
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    db.add(User(id=1, username="drill", email="drill@example.com", hashed_password="x", is_active=True))
    liq = round(price * 0.995, 1)                # 0.5% under price: inside the 1% "near liquidation" line
    db.add(hub.HubPosition(user_id=1, exchange="kcex", device="DRILL", source="manual", external_id="drill-1",
                           symbol="BTCUSDT", side="long", qty=0.001, avg_entry=round(price * 1.02, 1),
                           leverage=5, margin=20.0, liq_price=liq, status="open",
                           opened_at=datetime.utcnow(), last_seen_at=datetime.utcnow()))
    db.commit()
    cfg = dict(alerts.DEFAULTS, enabled=True, text_channels=["telegram"])
    notifier = alerts.Notifier("")
    print(f"     fake DRILL BTCUSDT long: price {price:,.1f}, liq {liq:,.1f} (0.5% away)")

    conds = alerts.evaluate(mission.build_summary(db, 1), cfg, mission.live_price)
    kinds = [c["kind"] for c in conds]
    report("3a. Engine sees the danger", kinds == ["liq"], f"alerts raised: {kinds}")
    alerts.process(db, 1, conds, cfg, notifier)
    sent = db.query(alerts.AlertLog).order_by(alerts.AlertLog.id).all()
    for row in sent:
        print(f"     sent {row.action:<8} via {row.channel:<9} ok={row.ok} {row.error or ''}")
    report("3b. Text + call sent", any(r.channel == "telegram" and r.ok for r in sent)
           and any(r.action == "call" and r.ok for r in sent),
           "expect a DRILL near-liquidation message and a Telegram call")

    pos = db.query(hub.HubPosition).filter_by(external_id="drill-1").one()
    pos.status, pos.closed_at = "closed", datetime.utcnow()
    db.commit()
    later = datetime.utcnow() + timedelta(seconds=alerts.RESOLVE_AFTER_S + 5)   # as if 50 s passed
    print("     fake trade closed; checking again as if 50 s had passed...")
    alerts.process(db, 1, alerts.evaluate(mission.build_summary(db, 1), cfg, mission.live_price), cfg,
                   notifier, now=later)
    resolved = db.query(alerts.AlertLog).filter_by(action="resolved").all()
    report("3c. Resolved text sent", any(r.ok for r in resolved),
           "expect 'Illustrade resolved: DRILL BTC/USDT LONG near liquidation.'")
    db.close()


if __name__ == "__main__":
    which = (sys.argv[1] if len(sys.argv) > 1 else "all").lower()
    print("Illustrade alert drill (throwaway database, nothing touches Render or your real data)\n")
    if which in ("all", "text"):
        step_text()
    if which in ("all", "call"):
        if which == "all":
            time.sleep(2)
        step_call()
    if which in ("all", "engine"):
        if which == "all":
            print("     waiting 60 s so the step 2 call can finish before the engine calls again...")
            time.sleep(60)
        step_engine()
    passed = sum(1 for _, ok in results if ok)
    print(f"\n{passed}/{len(results)} passed")
    sys.exit(0 if passed == len(results) else 1)
