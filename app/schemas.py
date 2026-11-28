"""Pydantic request models. All amounts are integer minimum token units."""
from __future__ import annotations

from pydantic import BaseModel, Field


class AdvanceBlockIn(BaseModel):
    to_block: int = Field(ge=0)


class StakeIn(BaseModel):
    amount: int = Field(gt=0)


class UnstakeIn(BaseModel):
    stake_id: int
    amount: int = Field(gt=0)


class SlashIn(BaseModel):
    slash_uid: str = Field(min_length=1, max_length=128)
    fault_block: int = Field(ge=0)
    percent: int = Field(ge=1, le=100)
