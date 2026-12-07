from __future__ import annotations

from datetime import date

from pydantic import BaseModel, ConfigDict


class SourceCheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_date: date | None = None
    through_date: date | None = None


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str
    password: str


class ProposalDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision_note: str | None = None


class DocumentRegulatoryActsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    regulatory_act_external_ids: list[str]
