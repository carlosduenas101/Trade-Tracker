"""
Storage for the ladder checker (the grading itself is in ladder_check.py).

* ladder_plans  : one row per user, the plan settings as JSON (same pattern as
                  user_settings.py).
* ladder_events : one row per change of a ladder. An exchange merges its fills, so
                  one account + symbol + side is one ladder. The current ladder is
                  the rows from the latest start row (kind seed or legacy) onward;
                  older rows are kept.

Routes (owner only, like the rest of Mission Control)
  GET /mission/ladder-plan
  PUT /mission/ladder-plan
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import Boolean, Column, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Session

import ladder_check
from auth import require_pool_owner
from database import Base, User, get_db


class LadderPlan(Base):
    __tablename__ = "ladder_plans"

    id         = Column(Integer, primary_key=True, autoincrement=True)
    user_id    = Column(Integer, ForeignKey("users.id"), nullable=False, unique=True, index=True)
    plan_json  = Column(Text, nullable=False, default="{}")
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class LadderEvent(Base):
    __tablename__ = "ladder_events"

    id           = Column(Integer, primary_key=True, autoincrement=True)
    user_id      = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    account      = Column(String(40), nullable=False)
    symbol       = Column(String(30), nullable=False)
    side         = Column(String(5), nullable=False)       # long | short
    entry_no     = Column(Integer, nullable=False)
    margin_added = Column(Float, nullable=False)
    fill_price   = Column(Float, nullable=True)            # null if it cannot be worked out
    avg_after    = Column(Float, nullable=False)
    liq_after    = Column(Float, nullable=True)
    margin_total = Column(Float, nullable=False)
    created_at   = Column(DateTime, default=datetime.utcnow, nullable=False)
    kind         = Column(String(12), nullable=False, default="entry")  # seed|legacy|entry|partial|margin_added
    e1_margin    = Column(Float, nullable=True)            # on the start row only
    blended      = Column(Boolean, nullable=False, default=False)  # fill_price covers 2+ entries


START_KINDS = ("seed", "legacy")
EVENT_FIELDS = ("kind", "entry_no", "margin_added", "fill_price", "avg_after", "margin_total",
                "e1_margin", "blended")


def as_dict(row: LadderEvent) -> dict:
    return {k: getattr(row, k) for k in EVENT_FIELDS}


class PlanBody(BaseModel):
    name: str = Field(default=ladder_check.DEFAULT_PLAN["name"], min_length=1, max_length=30)
    sizes_after_e1: list[float] = Field(
        default_factory=lambda: list(ladder_check.DEFAULT_PLAN["sizes_after_e1"]),
        min_length=4, max_length=4)
    e1_min: float = Field(default=8.00, gt=0)
    e1_max: float = Field(default=25.00, gt=0)
    liq_buffer_pct: float = Field(default=1.5, ge=0, le=20)
    tp_min_pct: float = Field(default=1.0, ge=0, le=100)
    sl_pct: float = Field(default=2.618, gt=0, lt=100)
    ladder_cap: float = Field(default=320.00, gt=0)
    margin_tol: float = Field(default=0.50, ge=0, le=10)
    price_tol_pct: float = Field(default=0.10, ge=0, le=5)
    mmr_pct: float = Field(default=0.5, ge=0, le=10)

    @classmethod
    def checked(cls, data: dict) -> dict:
        plan = cls(**data).model_dump()
        if any(not (x > 0) for x in plan["sizes_after_e1"]):
            raise ValueError("Entry sizes must be above 0")
        if plan["e1_min"] > plan["e1_max"]:
            raise ValueError("e1_min must not be above e1_max")
        return plan


def load_plan(db: Session, user_id: int) -> dict:
    row = db.query(LadderPlan).filter_by(user_id=user_id).first()
    if row is None:
        return PlanBody().model_dump()
    try:
        return PlanBody.checked(json.loads(row.plan_json))
    except (ValueError, TypeError):
        return PlanBody().model_dump()


def _symbol(symbol: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (symbol or "").upper())


def key_of(account: str, symbol: str, side: str) -> tuple[str, str, str]:
    return account, _symbol(symbol), side


def current_events(db: Session, user_id: int, account: str, symbol: str, side: str) -> list[LadderEvent]:
    """The open ladder of this account + symbol + side, oldest first."""
    rows = (db.query(LadderEvent)
            .filter_by(user_id=user_id, account=account, symbol=_symbol(symbol), side=side)
            .order_by(LadderEvent.id.desc()).limit(200).all())
    out = []
    for r in rows:
        out.append(r)
        if r.kind in START_KINDS:
            return out[::-1]
    return []                      # no start row: treat as no history


def record(db: Session, user_id: int, account: str, p: dict, *, new: bool, vanished: tuple = ()) -> None:
    """Called for every reading of an open position. new=True starts a new ladder.
    vanished = prices of entry orders gone since the previous reading.

    Does not commit: the caller's transaction does."""
    margin, avg = p.get("margin"), p.get("avg_entry")
    if not margin or margin <= 0 or not avg or avg <= 0:
        return
    events = [] if new else [as_dict(e) for e in current_events(db, user_id, account, p["symbol"], p["side"])]
    rows = ladder_check.step(load_plan(db, user_id), events, p, vanished)
    for r in rows:
        db.add(LadderEvent(user_id=user_id, account=account, symbol=_symbol(p["symbol"]), side=p["side"],
                           liq_after=p.get("liq_price"), **r))
    if rows:
        db.flush()


router = APIRouter(prefix="/mission", tags=["Mission Control"])


@router.get("/ladder-plan")
def get_plan(db: Session = Depends(get_db), user: User = Depends(require_pool_owner)):
    return load_plan(db, user.id)


@router.put("/ladder-plan")
def put_plan(body: PlanBody, db: Session = Depends(get_db), user: User = Depends(require_pool_owner)):
    try:
        plan = PlanBody.checked(body.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    row = db.query(LadderPlan).filter_by(user_id=user.id).first()
    if row is None:
        row = LadderPlan(user_id=user.id)
        db.add(row)
    row.plan_json = json.dumps(plan)
    db.commit()
    return plan
