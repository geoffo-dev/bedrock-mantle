"""Amazon Bedrock Guardrails: the ApplyGuardrail API, independent of any model invocation."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from ...upstream import Upstream, UpstreamError

log = logging.getLogger(__name__)

_POLICIES = (
    "topicPolicy",
    "contentPolicy",
    "wordPolicy",
    "sensitiveInformationPolicy",
    "contextualGroundingPolicy",
    "automatedReasoningPolicy",
)


class GuardrailUnavailable(RuntimeError):
    pass


@dataclass
class Verdict:
    blocked: bool = False
    message: str | None = None
    masked: list[str] | None = None  # replacement texts when the guardrail only anonymised
    policies: dict[str, str] = field(default_factory=dict)  # policy -> block | redact | log


def _actions(node: Any, found: set[str]) -> None:
    if isinstance(node, dict):
        if isinstance(node.get("action"), str) and node.get("detected", True):
            found.add(node["action"])
        for value in node.values():
            _actions(value, found)
    elif isinstance(node, list):
        for item in node:
            _actions(item, found)


class Guardrail:
    def __init__(self, upstream: Upstream, guardrail_id: str, version: str, timeout: float) -> None:
        self.upstream = upstream
        self.timeout = timeout
        self.url = upstream.runtime(
            f"/guardrail/{quote(guardrail_id, safe='')}/version/{quote(version, safe='')}/apply"
        )

    async def apply(self, texts: list[str], source: str) -> Verdict:
        """source: INPUT | OUTPUT. Raises GuardrailUnavailable if the call fails or times out."""
        body = {"source": source, "content": [{"text": {"text": t}} for t in texts]}
        try:
            data = await asyncio.wait_for(
                self.upstream.request_json("POST", self.url, json_body=body), self.timeout
            )
        except TimeoutError as exc:
            raise GuardrailUnavailable(f"ApplyGuardrail timed out after {self.timeout:g}s") from exc
        except UpstreamError as exc:
            raise GuardrailUnavailable(f"ApplyGuardrail failed: {exc.message}") from exc
        verdict = Verdict()
        if not isinstance(data, dict) or data.get("action") != "GUARDRAIL_INTERVENED":
            return verdict
        for assessment in data.get("assessments") or []:
            for policy in _POLICIES:
                found: set[str] = set()
                _actions(assessment.get(policy), found)
                if "BLOCKED" in found:
                    verdict.policies[policy] = "block"
                elif "ANONYMIZED" in found:
                    verdict.policies.setdefault(policy, "redact")
                elif found - {"NONE"}:
                    verdict.policies.setdefault(policy, "log")
        outputs = [
            o["text"]
            for o in data.get("outputs") or []
            if isinstance(o, dict) and isinstance(o.get("text"), str)
        ]
        only_masked = bool(verdict.policies) and set(verdict.policies.values()) <= {"redact", "log"}
        if only_masked and len(outputs) == len(texts):
            verdict.masked = outputs
        else:
            # Blocked, or an intervention we cannot map back onto the request: refuse rather than guess.
            verdict.blocked = True
            verdict.message = outputs[0] if outputs else None
            if not verdict.policies:
                verdict.policies["guardrail"] = "block"
        return verdict
