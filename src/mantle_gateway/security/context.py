"""Per-request security context, created by the middleware and filled in by auth and the routes."""

from __future__ import annotations

import contextvars
import time
from dataclasses import dataclass, field
from typing import Any

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")


@dataclass
class Finding:
    engine: str  # dlp | guardrail
    detector: str
    action: str  # block | redact | log | error
    where: str  # input | output
    count: int = 1

    def as_dict(self) -> dict:
        return {
            "engine": self.engine,
            "detector": self.detector,
            "action": self.action,
            "where": self.where,
            "count": self.count,
        }


@dataclass
class RequestContext:
    request_id: str
    method: str = ""
    path: str = ""
    client_ip: str | None = None
    started: float = field(default_factory=time.monotonic)
    principal: Any = None  # identity.Principal once authenticated
    endpoint: str | None = None
    model: str | None = None
    upstream_model: str | None = None
    model_known: bool = False
    stream: bool = False
    end_user: str | None = None
    status: int = 0
    bytes_in: int = 0
    bytes_out: int = 0
    usage: dict[str, Any] = field(default_factory=dict)
    event: str | None = None  # security event that ended the request (auth_failure, rate_limited, ...)
    detail: str | None = None
    error: str | None = None
    findings: list[Finding] = field(default_factory=list)
    slot_held: bool = False
    request_text: str | None = None
    response_text: str | None = None

    def merge_usage(self, usage: Any) -> None:
        """Keep the latest non-null usage counters (streams report them incrementally)."""
        if isinstance(usage, dict):
            self.usage.update({k: v for k, v in usage.items() if isinstance(v, int | float)})

    @property
    def input_tokens(self) -> int:
        u = self.usage
        if "prompt_tokens" in u:  # OpenAI chat / embeddings
            return int(u["prompt_tokens"])
        # Anthropic reports cache reads/writes separately from input_tokens; Responses includes them.
        cache = u.get("cache_read_input_tokens", 0) + u.get("cache_creation_input_tokens", 0)
        return int(u.get("input_tokens", 0) + cache)

    @property
    def output_tokens(self) -> int:
        u = self.usage
        return int(u.get("completion_tokens", u.get("output_tokens", 0)))

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens
