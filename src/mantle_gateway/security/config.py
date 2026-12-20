"""security.yaml: named API keys, per-key policy, limits and DLP detectors. Entirely optional."""

from __future__ import annotations

import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..config import Settings

log = logging.getLogger(__name__)

Endpoint = Literal["chat", "embeddings", "messages", "responses", "models"]
Action = Literal["block", "redact", "log", "off"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a typo in a security file must not silently disable a control


class Limits(_Strict):
    requests_per_minute: int | None = None
    tokens_per_minute: int | None = None
    tokens_per_day: int | None = None
    concurrent: int | None = None
    budget_per_month: float | None = Field(default=None, ge=0)  # estimated spend per UTC calendar month

    def merged(self, base: Limits) -> Limits:
        own = self.model_dump(exclude_none=True)
        return Limits(**{**base.model_dump(), **own})

    @property
    def any(self) -> bool:
        return any(v is not None for v in self.model_dump().values())


class Controls(_Strict):
    """Which content controls apply. None = inherit.

    The first that says on or off wins: the key, its person, the tier, `defaults`, the gateway setting.

    A control can only run if its engine is configured: `dlp` needs DLP_ENABLED, `guardrail` needs
    GUARDRAIL_ID. `output` also inspects model output with whichever of those apply. `record` keeps
    the prompt and response text for admins to read in the UI, and needs ACTIVITY_CONTENT.
    """

    dlp: bool | None = None
    guardrail: bool | None = None
    output: bool | None = None  # default: INSPECT_OUTPUT
    record: bool | None = None  # default: off

    def merged(self, base: Controls) -> Controls:
        return Controls(**{**base.model_dump(), **self.model_dump(exclude_none=True)})


class PolicyFields(_Strict):
    models: list[str] | None = None  # glob patterns; None = any model the gateway serves
    endpoints: list[Endpoint] | None = None  # None = all
    max_tokens: int | None = None  # cap on requested output tokens
    limits: Limits = Field(default_factory=Limits)
    inspect: bool | None = None  # False exempts the key from all content inspection
    controls: Controls = Field(default_factory=Controls)  # finer-grained: one control at a time


class KeyEntry(PolicyFields):
    id: str
    key_sha256: str
    disabled: bool = False
    owner: str | None = None  # who the key was issued to
    note: str | None = None
    expires_at: datetime | None = None  # refused after this time (ISO 8601; UTC if no offset)
    created_at: datetime | None = None
    tier: str | None = None  # take limits and policy from this tier (see `tiers`)
    user: str | None = None  # identity-provider subject of the person who self-issued the key

    @field_validator("key_sha256")
    @classmethod
    def _hex(cls, v: str) -> str:
        v = v.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", v):
            raise ValueError("key_sha256 must be the 64-character hex SHA-256 of the key")
        return v


class Tier(PolicyFields):
    """A named allowance. Self-service keys get the first tier whose `groups` match their owner."""

    name: str
    groups: list[str] = Field(default_factory=list)  # values of OIDC_USER_CLAIM; empty = everyone


class CustomPattern(_Strict):
    name: str
    pattern: str
    action: Literal["block", "redact", "log"] = "log"


class DlpConfig(_Strict):
    detectors: dict[str, Action] = Field(default_factory=dict)
    custom: list[CustomPattern] = Field(default_factory=list)


class SecurityFile(_Strict):
    defaults: PolicyFields = Field(default_factory=PolicyFields)
    keys: list[KeyEntry] = Field(default_factory=list)
    tiers: list[Tier] = Field(default_factory=list)
    dlp: DlpConfig = Field(default_factory=DlpConfig)


def load_security_file(settings: Settings) -> SecurityFile:
    if not settings.security_config:
        return SecurityFile()
    path = Path(settings.security_config)
    if not path.is_file():
        raise FileNotFoundError(f"SECURITY_CONFIG points to a missing file: {path}")
    sec = SecurityFile.model_validate(yaml.safe_load(path.read_text()) or {})
    log.info("Loaded security config from %s: %d named keys", path, len(sec.keys))
    return sec
