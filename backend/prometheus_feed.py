"""
Read-only, machine-to-machine positions feed for Prometheus.

GET /internal/prometheus/positions   header X-Prometheus-Token

The token is the PROMETHEUS_READ_TOKEN env var; unset or empty means deny-all.
The data is the pool owner's Mission Control summary, reduced to the fields
listed here. Nothing is passed through: a field added to the summary later stays
private until it is named in this file.
"""

from __future__ import annotations

import hmac
import os
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy.orm import Session

import ladder_check
import mission
from auth import pool_owner_id
from database import get_db

FEED_ERROR_MAX = 120
PLAN_REASON_MAX = 120
_UNCHECKED = (ladder_check.NOT_READABLE, ladder_check.VERIFY)   # grey: nothing to conclude

router = APIRouter(prefix="/internal/prometheus", tags=["Prometheus"], include_in_schema=False)


def _owner_id(x_prometheus_token: Optional[str] = Header(default=None)) -> int:
    expected = os.environ.get("PROMETHEUS_READ_TOKEN", "")
    if (not expected or not x_prometheus_token
            or not hmac.compare_digest(x_prometheus_token.encode(), expected.encode())):
        raise HTTPException(status_code=403, detail="Forbidden.")
    owner = pool_owner_id()
    if owner is None:
        raise HTTPException(status_code=403, detail="Forbidden.")
    return owner


def _pick(src: dict, *keys: str) -> dict:
    return {k: src.get(k) for k in keys}


def _totals(t: dict) -> dict:
    closest = t.get("closest")
    return {**_pick(t, "open", "margin", "upnl", "roe_pct", "notional", "longs", "shorts", "at_risk"),
            "closest": None if not closest else
            _pick(closest, "account", "symbol", "side", "liq_distance_pct", "risk")}


def _account(a: dict) -> dict:
    error = a["feed"].get("error")
    return {**_pick(a, "name", "exchange", "unlisted", "open", "margin", "upnl", "roe_pct"),
            "feed": _pick(a["feed"], "status", "via", "age_seconds", "last_at", "paused"),
            "feed_error": error[:FEED_ERROR_MAX] if error else None}


def _position(p: dict) -> dict:
    ladder, nxt, plan = p.get("ladder"), p.get("next_entry"), p.get("plan_check")
    checks = (plan or {}).get("checks", [])
    return {
        **_pick(p, "account", "exchange", "source", "symbol", "asset", "side", "leverage", "avg_entry",
                "mark_est", "margin", "unrealized_pnl", "roe_pct", "liq_price", "liq_estimated",
                "liq_distance_pct", "risk", "stale", "age_seconds"),
        "ladder": None if not ladder else _pick(ladder, "filled", "total"),
        "next_entry": None if not nxt else _pick(nxt, "price", "distance_pct"),
        # TP / SL of the position itself, not presets attached to pending entry orders
        "has_tp": any(o.get("tp") for o in p.get("exit_orders") or []),
        "has_sl": any(o.get("sl") for o in p.get("exit_orders") or []),
        "plan_badge": (plan or {}).get("badge"),
        "plan_issues": [{**_pick(c, "key", "label", "status"),
                         "reason": (c.get("reason") or "")[:PLAN_REASON_MAX]}
                        for c in checks if c["status"] not in (ladder_check.OK, *_UNCHECKED)],
        "plan_unchecked": sum(c["status"] in _UNCHECKED for c in checks),
    }


def project(summary: dict) -> dict:
    alerts = summary.get("alerts") or {}
    return {
        "server_time": summary["server_time"],
        "thresholds": _pick(summary["thresholds"], "danger_pct", "warn_pct"),
        "totals": _totals(summary["totals"]),
        "accounts": [_account(a) for a in summary["accounts"]],
        "positions": [_position(p) for p in summary["positions"]],
        "alerts": {**_pick(alerts, "enabled", "engine"),
                   "active": [_pick(s, "kind", "title", "acked", "first_seen")
                              for s in alerts.get("active", [])]},
    }


@router.get("/positions")
def positions(owner_id: int = Depends(_owner_id), db: Session = Depends(get_db)):
    try:
        return project(mission.build_summary(db, owner_id))
    finally:
        db.rollback()          # read-only: nothing from this request may be kept
