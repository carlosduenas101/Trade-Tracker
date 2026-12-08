"""
PRIME-5 ladder checker. Pure functions only: no database, no network.

evaluate(plan, position, pending, events) grades one open position against the
plan: which stage it is at, whether the next entry order, TP, SL and total budget
are right, and what the remaining entries should look like.
step(plan, events, position, vanished) says what to add to the history when a
new reading of the position arrives.

position : {account, symbol, side, leverage, avg_entry, margin, liq_price,
            tp_price, sl_price, entries_readable, tpsl_readable}
           The two *_readable flags say whether the feed can see those orders at
           all (default True). If it cannot, an absent order is never "Missing".
pending  : pending ENTRY orders of this symbol + side: [{price, margin}]
events   : this ladder's history, oldest first. The first row starts the ladder:
           [{kind, entry_no, fill_price, avg_after, margin_added, margin_total,
             e1_margin, blended}]
           kind = seed | legacy (ladder start) | entry | partial | margin_added

Long is the base case in the comments; short is the mirror.
"""

from __future__ import annotations

from typing import Optional

DEFAULT_PLAN = {
    "name": "PRIME-5",
    "sizes_after_e1": [28.50, 36.00, 72.00, 154.50],   # margin $ of E2..E5; E1 is whatever filled
    "e1_min": 8.00,           # E1 size range, used to place a ladder first seen mid-way
    "e1_max": 25.00,
    "liq_buffer_pct": 1.5,
    "tp_min_pct": 1.0,
    "sl_pct": 2.618,
    "ladder_cap": 320.00,
    "margin_tol": 0.50,       # $ per filled entry
    "price_tol_pct": 0.10,
    "mmr_pct": 0.5,
}

OK, OFF, MISSING, EXTRA = "OK", "Off", "Missing", "Extra"
PARTIAL = "Partial"                                    # yellow
NOT_READABLE, VERIFY = "Not readable", "Verify manually"   # grey: nothing to conclude
SAME_AVG_PCT = 0.01            # margin up with the average this still = a top-up, not an entry
_EPS = 1e-6                    # float noise at a tolerance edge is not a failure


def _sign(side: str) -> int:
    return 1 if side == "long" else -1


def liq_formula(side: str, avg: float, leverage: float, mmr_pct: float) -> float:
    """Isolated liquidation estimate: long avg x (1 - 1/L + mmr)."""
    return avg * (1 - _sign(side) * (1 / leverage - mmr_pct / 100))


def infer_fill_price(m1: float, avg1: float, m2: float, avg2: float, leverage: float) -> Optional[float]:
    """Price of the entry that took the position from (m1, avg1) to (m2, avg2).
    Uses margin and average only: the reported size drifts."""
    if not (avg1 and avg2 and leverage) or avg1 <= 0 or avg2 <= 0 or leverage <= 0:
        return None
    qty_added = m2 * leverage / avg2 - m1 * leverage / avg1
    if qty_added <= 0:
        return None
    price = (m2 - m1) * leverage / qty_added
    return price if price > 0 else None


def running_totals(plan: dict, e1_margin: float) -> list[float]:
    totals = [e1_margin]
    for size in plan["sizes_after_e1"]:
        totals.append(totals[-1] + size)
    return totals


def find_stage(plan: dict, e1_margin: float, margin: float) -> Optional[int]:
    """1..5 when the entry margin matches a running total, else None (unplanned size).
    The tolerance grows with the number of filled entries."""
    totals = running_totals(plan, e1_margin)
    hits = [(abs(margin - t), n) for n, t in enumerate(totals, 1)
            if abs(margin - t) <= plan["margin_tol"] * n + _EPS]
    return min(hits)[1] if hits else None


def reached_stage(plan: dict, e1_margin: float, margin: float) -> int:
    """Highest stage whose running total has been reached (at least E1)."""
    totals = running_totals(plan, e1_margin)
    return max([n for n, t in enumerate(totals, 1) if margin >= t - plan["margin_tol"] * n - _EPS] or [1])


def seed_stage(plan: dict, margin: float) -> Optional[tuple[int, float]]:
    """(stage, implied E1 margin) for a ladder first seen at this size: the stage
    whose implied E1 falls in the E1 size range. None = no band fits ("Legacy")."""
    for k in range(1, len(plan["sizes_after_e1"]) + 2):
        e1 = margin - sum(plan["sizes_after_e1"][:k - 1])
        if plan["e1_min"] - _EPS <= e1 <= plan["e1_max"] + _EPS:
            return k, round(e1, 8)
    return None


def _topups(events: list[dict]) -> float:
    """Margin added by hand: money in the position that is not part of any entry."""
    return sum(e.get("margin_added") or 0 for e in events if e.get("kind") == "margin_added")


def _event(kind: str, entry_no: int, added: float, total: float, position: dict,
           fill: Optional[float] = None, e1: Optional[float] = None, blended: bool = False) -> dict:
    return {"kind": kind, "entry_no": entry_no, "margin_added": added, "margin_total": total,
            "fill_price": fill, "avg_after": position["avg_entry"], "e1_margin": e1, "blended": blended}


def step(plan: dict, events: list[dict], position: dict, vanished: tuple = ()) -> list[dict]:
    """New history rows for this reading of an open position ([] = nothing happened).

    vanished: prices of pending entry orders that were in the previous reading and
    are gone now. They are the real fill prices; the formula is only a fallback."""
    margin, avg, lev = position["margin"], position["avg_entry"], position.get("leverage")
    if not events:                       # first sight of this ladder
        seeded = seed_stage(plan, margin)
        if seeded is None:
            return [_event("legacy", 1, margin, margin, position)]
        k, e1 = seeded
        return [_event("seed", k, margin, margin, position, fill=avg if k == 1 else None, e1=e1)]
    if events[0].get("kind") == "legacy":
        return []

    last = events[-1]
    added = margin - last["margin_total"]
    if added <= plan["margin_tol"]:
        return []
    if last.get("avg_after") and abs(avg - last["avg_after"]) / last["avg_after"] * 100 <= SAME_AVG_PCT + _EPS:
        return [_event("margin_added", last["entry_no"], added, margin, position)]

    e1 = events[0].get("e1_margin") or events[0]["margin_total"]
    topup = _topups(events)
    m1, m2 = last["margin_total"] - topup, margin - topup
    formula = infer_fill_price(m1, last.get("avg_after"), m2, avg, lev)
    totals = running_totals(plan, e1)
    before, after = reached_stage(plan, e1, m1), reached_stage(plan, e1, m2)
    prices = sorted(vanished, reverse=position["side"] == "long")     # nearest fill first

    if after <= before or after - before == 1:
        # one entry: finished, or still partly filled if its total is not reached yet
        partial = after == before and before < len(totals)
        if prices:
            fill = min(prices, key=lambda p: abs(p - formula)) if formula else prices[0]
        else:
            fill = formula
        return [_event("partial" if partial else "entry", before + 1, added, margin, position, fill=fill)]

    rows, running = [], m1
    for i, n in enumerate(range(before + 1, after + 1)):      # the jump covers 2+ entries
        upto = m2 if n == after else totals[n - 1]
        fill = prices[i] if i < len(prices) else None
        rows.append(_event("entry", n, upto - running, upto + topup, position,
                           fill=fill if fill else formula, blended=not fill))
        running = upto
    return rows


def _near_price(plan: dict, actual: float, expected: float) -> bool:
    return abs(actual - expected) <= expected * plan["price_tol_pct"] / 100 + _EPS


def _check(key: str, label: str, status: str, reason: str = "",
           expected: Optional[dict] = None, actual: Optional[dict] = None) -> dict:
    return {"key": key, "label": label, "status": status, "reason": reason,
            "expected": expected or {}, "actual": actual or {}}


def project(plan: dict, position: dict, stage: int, next_price: Optional[float] = None,
            topup: float = 0.0, next_filled: float = 0.0) -> list[dict]:
    """Remaining entries after `stage`. The next one is placed off the exchange's
    liq price; later ones off the formula. E2's price is the user's choice, so it
    is only projected when there is a price for it (next_price).
    topup is margin that bought nothing; next_filled is the part of the next
    entry that has already filled."""
    side, lev = position["side"], position["leverage"]
    avg, margin = position["avg_entry"], position["margin"]
    if not (lev and lev > 0 and avg and avg > 0 and margin):
        return []
    liq = position.get("liq_price") or liq_formula(side, avg, lev, plan["mmr_pct"])
    margin -= topup
    buffer = 1 + _sign(side) * plan["liq_buffer_pct"] / 100
    out = []
    for n in range(stage + 1, len(plan["sizes_after_e1"]) + 2):
        size = plan["sizes_after_e1"][n - 2] - (next_filled if n == stage + 1 else 0)
        price = next_price if n == 2 else liq * buffer
        if not price or price <= 0:
            break
        avg = (margin + size) * lev / (margin * lev / avg + size * lev / price)
        margin += size
        liq = liq_formula(side, avg, lev, plan["mmr_pct"])
        out.append({"entry_no": n, "price": price, "margin": size, "avg_after": avg,
                    "liq_after": liq, "margin_total": margin})
    return out


def evaluate(plan: dict, position: dict, pending: list[dict], events: list[dict]) -> Optional[dict]:
    """None when the position has no margin or entry price to grade."""
    margin, avg = position.get("margin"), position.get("avg_entry")
    if not margin or margin <= 0 or not avg or avg <= 0:
        return None
    side, lev, liq = position["side"], position.get("leverage"), position.get("liq_price")
    entries_ok = position.get("entries_readable", True)
    tpsl_ok = position.get("tpsl_readable", True)
    s = _sign(side)
    stages = len(plan["sizes_after_e1"]) + 1
    events = events or step(plan, [], position)       # no history yet: place it by size
    first = events[0]
    result = {"plan": plan["name"], "stage": None, "stages": stages, "unplanned": False, "legacy": False,
              "badge": "red", "over_budget": False, "checks": [], "projection": [], "sl_projected": None}
    if first.get("kind") == "legacy":
        result.update(legacy=True, badge="grey")
        return result

    e1_margin = first.get("e1_margin") or first["margin_total"]
    core = [e for e in events if e.get("kind") != "margin_added"]
    e1_price = core[0].get("fill_price") if core[0]["entry_no"] == 1 else None
    topup = _topups(events)
    filled = margin - topup                            # margin that belongs to entries
    totals = running_totals(plan, e1_margin)
    stage = find_stage(plan, e1_margin, filled)
    part = 0.0                                         # filled part of the next entry
    if stage is None and core[-1].get("kind") == "partial":
        k = reached_stage(plan, e1_margin, filled)
        amount = filled - totals[k - 1]
        if k < stages and amount > 0:
            stage, part = k, amount
    result.update(stage=stage, unplanned=stage is None, topup=topup)
    if stage is None:
        result["unplanned_margin"] = {"actual": filled, "expected": totals}
        return result

    checks = result["checks"]
    one = pending[0] if len(pending) == 1 else None
    nxt = stage + 1 if stage < stages else None
    if part:
        size = plan["sizes_after_e1"][nxt - 2]
        checks.append(_check("partial", f"E{nxt} partial ${part:,.2f} of ${size:,.2f}", PARTIAL,
                             f"stays at E{stage} until the full size has filled",
                             {"margin": size}, {"margin": part}))

    # a) exactly one pending entry order, none after the last entry
    count = len(pending)
    seen = {"count": count}
    unread = "this feed cannot see all entry orders"
    if nxt is None:
        if count:
            checks.append(_check("next_entry", "Next entry", EXTRA,
                                 f"{count} entry order(s) open after E{stages}", {"count": 0}, seen))
        else:
            checks.append(_check("next_entry", "Next entry", OK if entries_ok else NOT_READABLE,
                                 "none needed" if entries_ok else unread, {"count": 0}, seen))
    elif count == 1:
        checks.append(_check("next_entry", "Next entry", OK, f"E{nxt} order is open", {"count": 1}, seen))
    elif count:
        checks.append(_check("next_entry", "Next entry", EXTRA,
                             f"{count} entry orders open, expected 1", {"count": 1}, seen))
    else:
        checks.append(_check("next_entry", "Next entry", MISSING if entries_ok else NOT_READABLE,
                             f"no E{nxt} order" if entries_ok else unread, {"count": 1}, seen))

    # b) / c) the price and size of that order
    if nxt and one:
        price, size = one.get("price"), one.get("margin")
        label = f"E{nxt} price"
        if not price:
            checks.append(_check("entry_price", label, OFF, "order has no price"))
        elif nxt == 2:                                       # the user's own price
            problem = ""
            if e1_price and s * (price - e1_price) >= 0:
                problem = ("not below E1" if s > 0 else "not above E1")
            elif liq and s * (price - liq) <= 0:
                problem = ("at or below liquidation" if s > 0 else "at or above liquidation")
            elif not liq:
                problem = "no liq price to compare with"
            checks.append(_check("entry_price", label, OFF if problem else OK,
                                 problem or "between E1 and liquidation",
                                 {"below" if s > 0 else "above": e1_price,
                                  "above" if s > 0 else "below": liq},
                                 {"price": price}))
        elif not liq:
            checks.append(_check("entry_price", label, OFF, "no liq price to compare with",
                                 actual={"price": price}))
        else:
            want = liq * (1 + s * plan["liq_buffer_pct"] / 100)
            good = _near_price(plan, price, want)
            checks.append(_check("entry_price", label, OK if good else OFF,
                                 f"{plan['liq_buffer_pct']}% from liq" if good
                                 else f"off by {price - want:+,.2f}",
                                 {"price": want}, {"price": price}))
        want_size = plan["sizes_after_e1"][nxt - 2] - part
        if size is None:
            checks.append(_check("entry_margin", f"E{nxt} margin", OFF, "order size unknown",
                                 {"margin": want_size}))
        else:
            good = abs(size - want_size) <= plan["margin_tol"] + _EPS
            checks.append(_check("entry_margin", f"E{nxt} margin", OK if good else OFF,
                                 "" if good else f"off by {size - want_size:+.2f}",
                                 {"margin": want_size}, {"margin": size}))

    # d) take profit
    tp = position.get("tp_price")
    exact = stage == 2
    want = e1_price if exact else avg * (1 + s * plan["tp_min_pct"] / 100)
    expected = ({"price": want} if exact else {"min" if s > 0 else "max": want}) if want else {}
    if not tp:
        checks.append(_check("tp", "Take profit", MISSING if tpsl_ok else NOT_READABLE,
                             "no TP set" if tpsl_ok else "this feed cannot see the position TP", expected))
    elif not want:
        checks.append(_check("tp", "Take profit", VERIFY, "E1 price unknown, should be the E1 price",
                             actual={"price": tp}))
    elif exact:
        good = _near_price(plan, tp, want)
        checks.append(_check("tp", "Take profit", OK if good else OFF,
                             "at E1 price" if good else "should be the E1 price",
                             expected, {"price": tp}))
    else:
        good = s * (tp - want) >= -_EPS
        checks.append(_check("tp", "Take profit", OK if good else OFF,
                             "" if good else f"closer than {plan['tp_min_pct']}% from avg entry",
                             expected, {"price": tp}))

    # e) stop loss, last entry only
    if stage == stages:
        sl = position.get("sl_price")
        last_fill = next((e for e in reversed(core) if e["entry_no"] == stages), None)
        blended = bool(last_fill and last_fill.get("blended"))
        fill = None if not last_fill or blended else last_fill.get("fill_price")
        want = fill * (1 - s * plan["sl_pct"] / 100) if fill else None
        expected = {"price": want} if want else {}
        if not sl:
            checks.append(_check("sl", "Stop loss", MISSING if tpsl_ok else NOT_READABLE,
                                 "no SL set" if tpsl_ok else "this feed cannot see the position SL", expected))
        elif not want:
            checks.append(_check("sl", "Stop loss", VERIFY,
                                 f"E{stages} fill price is blended" if blended
                                 else f"E{stages} fill price unknown", actual={"price": sl}))
        else:
            good = _near_price(plan, sl, want)
            checks.append(_check("sl", "Stop loss", OK if good else OFF,
                                 f"{plan['sl_pct']}% past E{stages}" if good else f"off by {sl - want:+,.2f}",
                                 expected, {"price": sl}))

    # f) budget: filled + pending + planned entries that have no order yet
    pend_margin = sum(o.get("margin") or 0 for o in pending)
    unordered = list(plan["sizes_after_e1"][stage - 1:])
    if unordered:
        unordered[0] -= part
        if pending:
            unordered = unordered[1:]
    total = margin + pend_margin + sum(unordered)
    over = total > plan["ladder_cap"] + _EPS
    result["over_budget"] = over
    checks.append(_check("budget", "Budget", OFF if over else OK, "over the cap" if over else "",
                         {"max": plan["ladder_cap"]}, {"margin": total}))

    # g) projection
    result["projection"] = project(plan, position, stage, one.get("price") if one else None, topup, part)
    last = result["projection"][-1] if result["projection"] else None
    if last and last["entry_no"] == stages:
        result["sl_projected"] = last["price"] * (1 - s * plan["sl_pct"] / 100)

    statuses = {c["status"] for c in checks}
    if over or statuses & {MISSING, EXTRA}:
        result["badge"] = "red"
    elif statuses & {OFF, PARTIAL}:
        result["badge"] = "yellow"
    else:
        result["badge"] = "grey" if statuses & {NOT_READABLE, VERIFY} else "green"
    return result
