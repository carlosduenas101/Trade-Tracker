"""
PRIME-5 ladder checker tests, run with:  venv/Scripts/python backend/test_ladder_check.py

Part 1 is the pure checker with hand-checked numbers (5x long, E1 65,751.5,
E1 margin $11.84, mmr 0.5%). Part 2 runs feeds through the Position Hub on a
TEMPORARY sqlite database and reads the result from /mission/summary.
"""

import os
import sys
import tempfile
from pathlib import Path

TMP = tempfile.mkdtemp()
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(TMP) / 'ladder_test.db').as_posix()}"
os.environ["POOL_OWNER_USER_ID"] = "1"
os.environ["HUB_INGEST_TOKEN"] = "test-token"
os.environ["HUB_INGEST_USER_ID"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastapi import FastAPI                                  # noqa: E402
from fastapi.testclient import TestClient                    # noqa: E402

import hub                                                   # noqa: E402
import hub_ladder                                            # noqa: E402,F401
import ladder_check as lc                                    # noqa: E402
import ladder_history                                        # noqa: E402
import mission                                               # noqa: E402
from auth import require_pool_owner                          # noqa: E402
from database import Base, SessionLocal, User, engine        # noqa: E402

PASSED = []


def check(name, cond, extra=""):
    if not cond:
        print(f"FAIL  {name} {extra}")
        sys.exit(1)
    PASSED.append(name)
    print(f"ok    {name}")


def near(a, b, tol=0.1):
    return a is not None and abs(a - b) <= tol


PLAN = dict(lc.DEFAULT_PLAN)
E1, M1 = 65751.5, 11.84


def position(**kw):
    p = {"account": "KCEX 2", "symbol": "BTCUSDT", "side": "long", "leverage": 5, "avg_entry": E1,
         "margin": M1, "liq_price": 52928.7, "tp_price": 73381.9, "sl_price": None}
    p.update(kw)
    return p


def event(no, price, total):
    return {"entry_no": no, "fill_price": price, "margin_total": total}


def by_key(r):
    return {c["key"]: c for c in r["checks"]}


# ── 1. Pure checker ────────────────────────────────────────────────────────
check("liq formula E1", near(lc.liq_formula("long", E1, 5, 0.5), 52930.0, 0.05))
check("liq formula within tolerance of KCEX 52,928.7",
      abs(lc.liq_formula("long", E1, 5, 0.5) - 52928.7) / 52928.7 * 100 <= PLAN["price_tol_pct"])
for margin, stage in ((11.84, 1), (40.34, 2), (76.34, 3), (148.34, 4), (302.84, 5), (25.00, None)):
    check(f"stage for margin {margin}", lc.find_stage(PLAN, M1, margin) == stage)
check("fill price inference", near(lc.infer_fill_price(11.84, E1, 40.34, 56769.7, 5), 53721.0))

# Projection with E2 filled at 53,721.0 for $28.50
r = lc.evaluate(PLAN, position(avg_entry=56769.7, margin=40.34, liq_price=45699.6), [],
                [event(1, E1, M1), event(2, 53721.0, 40.34)])
p1 = lc.project(PLAN, position(), 1, 53721.0)
check("E2 projected avg and liq", near(p1[0]["avg_after"], 56769.7) and near(p1[0]["liq_after"], 45699.6))
for got, (price, avg, liq) in zip(r["projection"], ((46385.1, 51348.5, 41335.6), (41955.6, 46315.7, 37284.1),
                                                    (37843.4, 41568.0, 33462.2))):
    check(f"projection E{got['entry_no']}", near(got["price"], price) and near(got["avg_after"], avg)
          and near(got["liq_after"], liq), str(got))
check("projected SL and total", near(r["sl_projected"], 36852.7)
      and near(r["projection"][-1]["margin_total"], 302.84, 0.001) and 302.84 <= PLAN["ladder_cap"])

# Live case: KCEX 2 BTC at E1 with a $23.64 trigger order
live = [{"price": 53721.0, "margin": 118.18 / 5}]
r = lc.evaluate(PLAN, position(), live, [event(1, E1, M1)])
c = by_key(r)
check("live stage E1", r["stage"] == 1 and r["stages"] == 5)
check("live next entry present", c["next_entry"]["status"] == "OK")
check("live E2 price OK", c["entry_price"]["status"] == "OK")
check("live E2 margin Off by -4.86", c["entry_margin"]["status"] == "Off"
      and "-4.86" in c["entry_margin"]["reason"], c["entry_margin"]["reason"])
check("live TP OK (>= 66,409.0)", c["tp"]["status"] == "OK" and near(c["tp"]["expected"]["min"], 66409.0))
check("live budget 297.98 OK", c["budget"]["status"] == "OK" and near(c["budget"]["actual"]["margin"], 297.98, 0.01))
check("no SL check before E5", "sl" not in c)
check("live badge yellow", r["badge"] == "yellow")

# E2 fills, TP not moved
after = position(avg_entry=56769.7, margin=40.34, liq_price=45699.6)
history = [event(1, E1, M1), event(2, 53721.0, 40.34)]
c = by_key(lc.evaluate(PLAN, after, [{"price": 46385.1, "margin": 36.0}], history))
check("TP Off after E2", c["tp"]["status"] == "Off" and near(c["tp"]["expected"]["price"], E1))
check("E3 price and margin OK", c["entry_price"]["status"] == "OK" and c["entry_margin"]["status"] == "OK")
r = lc.evaluate(PLAN, dict(after, tp_price=E1), [{"price": 46385.1, "margin": 36.0}], history)
check("all OK is green", r["badge"] == "green" and all(x["status"] == "OK" for x in r["checks"]))
c = by_key(lc.evaluate(PLAN, after, [{"price": 46500.0, "margin": 36.0}], history))
check("E3 price follows the exchange liq", c["entry_price"]["status"] == "Off")

two = live + [{"price": 50000.0, "margin": 36.0}]
r = lc.evaluate(PLAN, position(), two, [event(1, E1, M1)])
check("two entry orders = Extra", by_key(r)["next_entry"]["status"] == "Extra" and r["badge"] == "red")
r = lc.evaluate(PLAN, position(), [], [event(1, E1, M1)])
check("no entry order = Missing", by_key(r)["next_entry"]["status"] == "Missing" and r["badge"] == "red")
check("no TP = Missing", by_key(lc.evaluate(PLAN, position(tp_price=None), live, []))["tp"]["status"] == "Missing")
r = lc.evaluate(PLAN, position(margin=25.0), live, [event(1, E1, M1)])
check("unplanned size: no other grades", r["unplanned"] and r["stage"] is None and r["checks"] == []
      and r["projection"] == [] and r["badge"] == "red")
r = lc.evaluate(PLAN, position(), [{"price": 53721.0, "margin": 60.0}], [event(1, E1, M1)])
check("over the cap is red", r["over_budget"] and r["badge"] == "red")

# E5: SL from the E5 fill price, no more entries
full = position(avg_entry=41568.0, margin=302.84, liq_price=33462.2, tp_price=42000.0, sl_price=36852.7)
hist5 = history + [event(3, 46385.1, 76.34), event(4, 41955.6, 148.34), event(5, 37843.4, 302.84)]
r = lc.evaluate(PLAN, full, [], hist5)
check("E5 all OK", r["stage"] == 5 and r["badge"] == "green" and by_key(r)["sl"]["status"] == "OK")
check("E5 SL missing", by_key(lc.evaluate(PLAN, dict(full, sl_price=None), [], hist5))["sl"]["status"] == "Missing")
check("E5 SL wrong", by_key(lc.evaluate(PLAN, dict(full, sl_price=36000), [], hist5))["sl"]["status"] == "Off")
check("E5 order left open = Extra",
      by_key(lc.evaluate(PLAN, full, [{"price": 30000, "margin": 10}], hist5))["next_entry"]["status"] == "Extra")

# Short mirrors long
short = position(side="short", avg_entry=100.0, margin=10.0, liq_price=119.5, tp_price=98.0)
r = lc.evaluate(PLAN, short, [{"price": 110.0, "margin": 28.5}], [])
check("short E1 all OK", r["badge"] == "green", str(r["checks"]))
check("short E2 below E1 is Off",
      by_key(lc.evaluate(PLAN, short, [{"price": 90.0, "margin": 28.5}], []))["entry_price"]["status"] == "Off")
check("no margin, no grade", lc.evaluate(PLAN, position(margin=None), [], []) is None)

# ── 2. Feeds -> history -> summary ─────────────────────────────────────────
Base.metadata.create_all(bind=engine)
app = FastAPI()
app.include_router(hub.router)
app.include_router(mission.router)
app.include_router(ladder_history.router)
app.dependency_overrides[require_pool_owner] = lambda: User(id=1)
client = TestClient(app)


def feed(positions, orders=(), device="KCEX 2", readable=True):
    r = client.post("/hub/kcex/snapshot", headers={"X-Hub-Token": "test-token"},
                    json={"device": device, "positions": positions, "orders": list(orders),
                          "entries_readable": readable, "tpsl_readable": readable})
    assert r.status_code == 200, r.text


def snap(margin, avg, liq, qty=0.0009):          # qty is deliberately nonsense: it is not used
    return {"symbol": "BTCUSDT", "side": "long", "qty": qty, "avg_entry": avg, "leverage": 5,
            "margin": margin, "liq_price": liq}


def entry(price, amount_usdt):                   # what the reader sends for an order card
    return {"symbol": "BTCUSDT", "side": "buy", "kind": "entry", "price": price, "qty": amount_usdt / price}


TP = {"symbol": "BTCUSDT", "side": "sell", "kind": "exit", "price": 73381.9, "qty": 0.0009,
      "tp_price": 73381.9}


def events():
    db = SessionLocal()
    try:
        return [(e.entry_no, e.margin_total, e.fill_price, e.margin_added)
                for e in db.query(ladder_history.LadderEvent).order_by(ladder_history.LadderEvent.id)]
    finally:
        db.close()


def grade():
    return client.get("/mission/summary").json()["positions"][0]["plan_check"]


check("default plan", client.get("/mission/ladder-plan").json() == lc.DEFAULT_PLAN)

feed([snap(11.84, E1, 52928.7)], [entry(53721.0, 118.18), TP])
check("new position is E1", len(events()) == 1 and events()[0][:3] == (1, 11.84, E1))
r = grade()
c = by_key(r)
check("summary live case", r["stage"] == 1 and c["entry_price"]["status"] == "OK"
      and "-4.86" in c["entry_margin"]["reason"] and c["tp"]["status"] == "OK"
      and near(c["budget"]["actual"]["margin"], 297.98, 0.01), str(r["checks"]))

feed([snap(12.10, E1, 52928.7)], [TP])
check("small margin drift records nothing", len(events()) == 1)
feed([snap(11.84, E1, 52928.7)], [TP])

feed([snap(40.34, 56769.7, 45699.6)], [TP])
ev = events()
check("E2 recorded with inferred fill", len(ev) == 2 and ev[1][0] == 2 and near(ev[1][2], 53721.0)
      and near(ev[1][3], 28.50, 0.001), str(ev))
c = by_key(grade())
check("summary TP Off after E2", c["tp"]["status"] == "Off" and near(c["tp"]["expected"]["price"], E1)
      and c["next_entry"]["status"] == "Missing")

feed([])
check("close keeps the rows", len(events()) == 2)
db = SessionLocal()                       # past the glitch window: a reopen is a new trade
for row in db.query(hub.HubPosition):
    row.closed_at = row.closed_at.replace(year=row.closed_at.year - 1)
db.commit()
db.close()
feed([snap(20.0, 60000.0, 48300.0)])
check("reopen starts a new ladder", events()[-1][:3] == (1, 20.0, 60000.0) and grade()["stage"] == 1)

bad = client.put("/mission/ladder-plan", json={"sizes_after_e1": [1, 2, 3, 0]})
check("bad plan rejected", bad.status_code == 422)
saved = client.put("/mission/ladder-plan", json={"ladder_cap": 100})
check("plan saved", saved.status_code == 200 and client.get("/mission/ladder-plan").json()["ladder_cap"] == 100)
check("saved plan is used", grade()["over_budget"] is True)

m = client.post("/mission/manual", json={"account": "Old Phone", "exchange": "kcex", "symbol": "ETHUSDT",
                                         "side": "long", "leverage": 5, "avg_entry": 3000, "margin": 10})
check("manual trade starts a ladder", m.status_code == 201 and events()[-1][:3] == (1, 10.0, 3000.0))

client.put("/mission/ladder-plan", json={})       # back to the defaults

# ── 3. Follow-up rules ─────────────────────────────────────────────────────
# a) a ladder first seen mid-way is placed by size
for margin, want in ((34.10, None), (31.40, None), (10.42, (1, 10.42)), (11.84, (1, 11.84)),
                     (44.00, (2, 15.50)), (76.34, (3, 11.84)), (302.84, (5, 11.84))):
    got = lc.seed_stage(PLAN, margin)
    check(f"seed {margin}", got == want if want is None else got[0] == want[0] and near(got[1], want[1], 1e-6), str(got))
    r = lc.evaluate(PLAN, position(margin=margin), [], [])
    check(f"grade first seen {margin}", (r["legacy"] and r["badge"] == "grey" and r["checks"] == []) if want is None
          else r["stage"] == want[0], str(r))


def history(device):
    db = SessionLocal()
    try:
        return [ladder_history.as_dict(e) for e in ladder_history.current_events(db, 1, device, "BTCUSDT", "long")]
    finally:
        db.close()


def graded(device):
    return next(p for p in client.get("/mission/summary").json()["positions"] if p["device"] == device)["plan_check"]


feed([snap(34.10, E1, 52928.7)], device="A")
check("legacy is seeded", [e["kind"] for e in history("A")] == ["legacy"] and graded("A")["legacy"])
feed([snap(76.34, 52000.0, 41860.0)], device="B")
ev = history("B")
check("mid-ladder seed", len(ev) == 1 and ev[0]["kind"] == "seed" and ev[0]["entry_no"] == 3
      and near(ev[0]["e1_margin"], 11.84, 1e-6) and ev[0]["fill_price"] is None and graded("B")["stage"] == 3)

# b) the vanished order gives the fill price. avg 56,800 makes the formula say something else
feed([snap(11.84, E1, 52928.7)], [entry(53721.0, 142.5)], device="C")
feed([snap(40.34, 56800.0, 45724.0)], device="C")
formula = lc.infer_fill_price(11.84, E1, 40.34, 56800.0, 5)
ev = history("C")
check("fill price from the vanished order", abs(formula - 53721.0) > 20 and ev[-1]["fill_price"] == 53721.0
      and ev[-1]["kind"] == "entry" and ev[-1]["entry_no"] == 2, str(ev[-1]))

# one jump over two entries: each takes its own vanished order
feed([snap(11.84, E1, 52928.7)], [entry(53721.0, 142.5), entry(46385.1, 180.0)], device="D")
feed([snap(76.34, 51348.5, 41335.6)], device="D")
ev = history("D")
check("two entries, two vanished orders", [(e["entry_no"], e["fill_price"], e["blended"]) for e in ev[1:]]
      == [(2, 53721.0, False), (3, 46385.1, False)], str(ev))
# no orders to go by: formula, marked blended, and SL at E5 is not graded
feed([snap(11.84, E1, 52928.7)], device="E")
feed([snap(302.84, 41568.0, 33462.2)], [dict(TP, price=42000.0, tp_price=42000.0),
     {"symbol": "BTCUSDT", "side": "sell", "kind": "exit", "price": 36852.7, "qty": 0, "sl_price": 36852.7}], device="E")
check("jump without orders is blended", len(history("E")) == 5 and all(e["blended"] for e in history("E")[1:]))
r = graded("E")
check("blended E5 fill: SL verify manually", r["stage"] == 5 and by_key(r)["sl"]["status"] == "Verify manually"
      and r["badge"] == "grey", str(r["checks"]))

# c) margin top-up is not an entry
feed([snap(11.84, E1, 52928.7)], device="F")
feed([snap(16.84, E1, 48000.0)], device="F")
ev = history("F")
r = graded("F")
check("top-up is margin_added", ev[-1]["kind"] == "margin_added" and near(ev[-1]["margin_added"], 5.0, 1e-6))
check("top-up keeps stage E1", r["stage"] == 1 and near(r["topup"], 5.0, 1e-6))
# E2 then fills for $28.50: margin 45.34, of which $40.34 are entries
feed([snap(45.34, 56769.7, 40000.0)], device="F")
check("E2 total ignores the top-up", graded("F")["stage"] == 2 and history("F")[-1]["kind"] == "entry"
      and near(history("F")[-1]["fill_price"], 53721.0), str(history("F")[-1]))

# d) partial fill
feed([snap(11.84, E1, 52928.7)], [entry(53721.0, 142.5)], device="G")
avg_part = 26.84 / (11.84 / E1 + 15.0 / 53721.0)
feed([snap(26.84, avg_part, 47000.0)], [entry(53721.0, 67.5), TP], device="G")
r = graded("G")
c = by_key(r)
check("partial keeps stage E1", r["stage"] == 1 and history("G")[-1]["kind"] == "partial")
check("partial label", c["partial"]["label"] == "E2 partial $15.00 of $28.50" and r["badge"] == "yellow",
      str(r["checks"]))
check("partial remainder and budget", c["entry_margin"]["status"] == "OK"
      and near(c["budget"]["actual"]["margin"], 302.84, 0.01), str(r["checks"]))
feed([snap(40.34, 56769.7, 45699.6)], device="G")
check("completing the partial reaches E2", graded("G")["stage"] == 2 and history("G")[-1]["entry_no"] == 2
      and history("G")[-1]["fill_price"] == 53721.0)

# e) what a feed cannot read is never Missing
db = SessionLocal()
hub.apply_state(db, user_id=1, exchange="bitunix", device="Bitunix", source="api", credential_id=None,
                positions=[dict(snap(11.84, E1, 52928.7), external_id="1")], orders=[])
db.close()
r = graded("Bitunix")
c = by_key(r)
check("bitunix: not readable, not red", c["tp"]["status"] == "Not readable"
      and c["next_entry"]["status"] == "Not readable" and r["badge"] == "grey", str(r))
feed([snap(11.84, E1, 52928.7)], device="H", readable=False)        # phone, Cycle tabs off
check("phone without cycle: not readable", {x["status"] for x in graded("H")["checks"]}
      == {"Not readable", "OK"} and graded("H")["badge"] == "grey")
check("lbank: entries unreadable, TP readable", mission._readable(
    {"source": "browser", "exchange": "lbank", "device": "x"}, []) == (False, True))
check("manual: nothing readable", by_key(graded("Old Phone"))["tp"]["status"] == "Not readable")

print(f"\n{len(PASSED)} checks passed")
