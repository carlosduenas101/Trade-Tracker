"""
Prometheus feed tests, run with:  venv/Scripts/python backend/test_prometheus_feed.py

A TEMPORARY sqlite database (DATABASE_URL is forced before anything is imported),
a mini FastAPI app with only this router and a fixed price. Nothing touches the
real database or any exchange.
"""

import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

TMP = tempfile.mkdtemp()
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(TMP) / 'prometheus_test.db').as_posix()}"
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastapi import FastAPI                                  # noqa: E402
from fastapi.testclient import TestClient                    # noqa: E402

import hub                                                   # noqa: E402
import hub_ladder                                            # noqa: E402,F401  (tables)
import ladder_check                                          # noqa: E402
import mission                                               # noqa: E402
import prometheus_feed                                       # noqa: E402
from database import Base, SessionLocal, User, engine        # noqa: E402

assert engine.url.get_backend_name() == "sqlite" and "prometheus_test" in str(engine.url)
Base.metadata.create_all(bind=engine)
mission.live_price = lambda symbol: 100.0

app = FastAPI()
app.include_router(prometheus_feed.router)
client = TestClient(app)

URL = "/internal/prometheus/positions"
TOKEN = "test-token"
PASSED = []


def check(name, cond, extra=""):
    if not cond:
        print(f"FAIL  {name} {extra}")
        sys.exit(1)
    PASSED.append(name)
    print(f"ok    {name}")


def get(token=TOKEN):
    return client.get(URL, headers={} if token is None else {"X-Prometheus-Token": token})


db = SessionLocal()
db.add(User(id=1, username="owner", email="owner@example.com", hashed_password="x", is_active=True))
now = datetime.utcnow()
# long, price 100, liq 95: 5% from liquidation
db.add(hub.HubPosition(user_id=1, exchange="kcex", device="Hand", source="manual", external_id="m-1",
                       symbol="BTCUSDT", side="long", qty=1.0, avg_entry=110.0, leverage=5, margin=22.0,
                       liq_price=95.0, status="open", opened_at=now, last_seen_at=now))
db.add(hub.HubOrder(user_id=1, exchange="kcex", device="Hand", source="manual", order_id="m-1:tp",
                    symbol="BTCUSDT", side="sell", kind="exit", price=120.0, qty=1.0, filled_qty=0.0,
                    status="NEW", tp_price=120.0))
db.add(hub.HubOrder(user_id=1, exchange="kcex", device="Hand", source="manual", order_id="m-1:e2",
                    symbol="BTCUSDT", side="buy", kind="entry", price=98.0, qty=1.0, filled_qty=0.0,
                    status="NEW"))
db.commit()
db.close()

os.environ.pop("PROMETHEUS_READ_TOKEN", None)
os.environ["POOL_OWNER_USER_ID"] = "1"
check("token env unset: 403", get().status_code == 403)
os.environ["PROMETHEUS_READ_TOKEN"] = ""
check("token env empty: 403", get("").status_code == 403)

os.environ["PROMETHEUS_READ_TOKEN"] = TOKEN
r = get(None)
check("header missing: 403", r.status_code == 403 and r.json() == {"detail": "Forbidden."})
check("wrong token: 403", get("nope").status_code == 403)
os.environ.pop("POOL_OWNER_USER_ID")
check("owner unset: 403", get().status_code == 403)
os.environ["POOL_OWNER_USER_ID"] = "1"

r = get()
check("right token: 200", r.status_code == 200, r.text)
body = r.json()
check("top keys", set(body) == {"server_time", "thresholds", "totals", "accounts", "positions", "alerts"}, set(body))
check("totals keys", set(body["totals"]) == {"open", "margin", "upnl", "roe_pct", "notional", "longs",
                                             "shorts", "at_risk", "closest"})
check("alerts keys", set(body["alerts"]) == {"enabled", "engine", "active"})
acc = next(a for a in body["accounts"] if a["name"] == "Hand")
check("account keys", set(acc) == {"name", "exchange", "unlisted", "open", "margin", "upnl", "roe_pct",
                                   "feed", "feed_error"})
check("feed keys", set(acc["feed"]) == {"status", "via", "age_seconds", "last_at", "paused"})

check("one position", len(body["positions"]) == 1)
p = body["positions"][0]
check("position keys", set(p) == {
    "account", "exchange", "source", "symbol", "asset", "side", "leverage", "avg_entry", "mark_est",
    "margin", "unrealized_pnl", "roe_pct", "liq_price", "liq_estimated", "liq_distance_pct", "risk",
    "stale", "age_seconds", "ladder", "next_entry", "has_tp", "has_sl", "plan_issues",
    "plan_badge", "plan_unchecked"}, set(p))
check("manual position with risk", p["source"] == "manual" and p["risk"] in ("danger", "warn", "ok"), p["risk"])
check("liq distance 5%", abs(p["liq_distance_pct"] - 5.0) < 1e-6, p["liq_distance_pct"])
check("next entry reduced", set(p["next_entry"]) == {"price", "distance_pct"})
check("has_tp / has_sl", p["has_tp"] is True and p["has_sl"] is False)
check("plan_issues shape", all(set(x) == {"key", "label", "status", "reason"} for x in p["plan_issues"]),
      p["plan_issues"])


def plan_of(badge, *checks):
    return prometheus_feed._position({"plan_check": {"badge": badge, "checks": [
        {"key": k, "label": k.title(), "status": s, "reason": r, "expected": None, "actual": None}
        for k, s, r in checks]}})


q = plan_of("grey", ("avg", ladder_check.OK, ""), ("next", ladder_check.NOT_READABLE, "x"),
            ("tp", ladder_check.VERIFY, "y"))
check("grey only: no issues", q["plan_issues"] == [] and q["plan_unchecked"] == 2 and q["plan_badge"] == "grey", q)
q = plan_of("red", ("next", ladder_check.MISSING, "r" * 300), ("tp", ladder_check.VERIFY, ""))
check("missing reported", [(i["key"], i["status"]) for i in q["plan_issues"]] == [("next", "Missing")], q)
check("reason trimmed", len(q["plan_issues"][0]["reason"]) == 120)
q = plan_of("yellow", ("tp", ladder_check.PARTIAL, "half"), ("sl", ladder_check.OK, ""))
check("partial reported", [i["status"] for i in q["plan_issues"]] == ["Partial"] and q["plan_unchecked"] == 0, q)
q = prometheus_feed._position({})
check("no plan check", q["plan_issues"] == [] and q["plan_badge"] is None and q["plan_unchecked"] == 0)

for word in ("order_id", "phone", "credential", "api_key", "secret"):
    check(f"response has no '{word}'", word not in r.text.lower())
check("GET only", client.post(URL, headers={"X-Prometheus-Token": TOKEN}).status_code == 405)

print(f"\n{len(PASSED)} checks passed")
