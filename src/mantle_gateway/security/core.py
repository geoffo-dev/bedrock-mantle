"""The gateway's optional security controls, wired together. Everything here is off unless configured."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException, Request

from ..config import Settings
from .audit import AuditLog, build_event
from .config import SecurityFile
from .context import Finding, RequestContext
from .identity import IdentityStore
from .inspect.dlp import Dlp
from .inspect.guardrails import Guardrail, GuardrailUnavailable
from .inspect.text import Ref, request_refs, response_refs
from .keystore import KeyStore
from .limits import (
    ConcurrencyGate,
    FailureThrottle,
    LimiterUnavailable,
    MemoryLimiter,
    RedisLimiter,
    redis_from_url,
    spawn,
)
from .metrics import Metrics
from .usage_store import MemoryUsageStore, RedisUsageStore

log = logging.getLogger(__name__)

_THREAD_SCAN_CHARS = 200_000  # scan bigger inputs off the event loop
BLOCK_STATUS = 400
FLUSH_SECONDS = 5.0


def extract_client_key(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.headers.get("x-api-key") or request.headers.get("api-key")


def deny(ctx: RequestContext, status: int, event: str, message: str, retry_after: int | None = None):
    ctx.event, ctx.detail = event, message
    headers = {"retry-after": str(retry_after)} if retry_after else None
    return HTTPException(status_code=status, detail=message, headers=headers)


class Security:
    def __init__(self, settings: Settings, sec: SecurityFile, limiter=None, redis=None) -> None:
        self.settings = settings
        self.identity = IdentityStore(settings, sec)
        self.metrics = Metrics() if settings.metrics_enabled else None
        self.audit = (
            AuditLog(on_drop=self.metrics.audit_dropped.inc if self.metrics else None)
            if settings.audit_log
            else None
        )
        self.dlp = Dlp(sec.dlp) if settings.dlp_enabled else None
        self.guardrail: Guardrail | None = None
        self.gate = ConcurrencyGate()
        self.throttle = FailureThrottle(settings.auth_fail_limit)
        # One Redis client, shared by the limiter, the UI-managed keys and the usage store.
        self.redis = (
            redis
            if redis is not None
            else (redis_from_url(settings.redis_url) if settings.redis_url else None)
        )
        if limiter is not None:
            self.limiter = limiter
        elif self.redis is not None:
            self.limiter = RedisLimiter(
                self.redis,
                settings.rate_limit_fail_open,
                self.metrics.limiter_errors.inc if self.metrics else None,
            )
        else:
            self.limiter = MemoryLimiter()
        self.keys = KeyStore(self.redis, self.identity) if self.redis is not None else None
        self.usage = None
        content_ttl = max(1, settings.activity_content_days) * 86400
        history = (settings.usage_retention_days, settings.ui_events_max, content_ttl)
        if settings.web_ui:
            self.usage = (
                RedisUsageStore(self.redis, *history)
                if self.redis is not None
                else MemoryUsageStore(*history)
            )
        self.capture = bool(self.audit and settings.audit_log_content)  # text into the audit log
        # Text kept for the admin UI, for callers whose policy has `record` on.
        self.recording = bool(self.usage and settings.activity_content)
        self.currency, self.priced = "USD", False  # set from models.yaml by the app factory
        self._tasks: set = set()

    def attach_upstream(self, upstream) -> None:
        s = self.settings
        if s.guardrail_id:
            self.guardrail = Guardrail(upstream, s.guardrail_id, s.guardrail_version, s.guardrail_timeout)

    @property
    def inspecting(self) -> bool:
        return self.dlp is not None or self.guardrail is not None

    @property
    def metering(self) -> bool:
        """Whether anything consumes token counts (so streams need to report usage)."""
        return bool(self.audit or self.metrics or self.usage or self.identity.any_limits)

    @property
    def want_output_text(self) -> bool:
        """Whether any request's output text may be needed (so streams should keep it)."""
        wanted = self.settings.inspect_output or self.identity.any_output
        recorded = self.recording and self.identity.any_record
        return self.capture or recorded or (wanted and self.inspecting)

    def records(self, ctx: RequestContext) -> bool:
        """Whether this caller's prompt and response text is kept for the admin UI."""
        return bool(self.recording and ctx.principal and ctx.principal.policy.record)

    def _keeps_text(self, ctx: RequestContext) -> bool:
        return self.capture or self.records(ctx)

    def output_inspected(self, ctx: RequestContext) -> bool:
        """Whether this caller's model output is inspected (a key, person or tier can turn it on or off)."""
        if not self.inspecting:
            return False
        chosen = ctx.principal.policy.output if ctx.principal else None
        return self.settings.inspect_output if chosen is None else chosen

    # ------------------------------------------------------------------ authentication and limits
    async def authenticate(self, request: Request, endpoint: str) -> None:
        ctx: RequestContext = request.state.ctx
        ctx.endpoint = endpoint
        settings = self.settings
        if settings.audit_user_header:
            ctx.end_user = request.headers.get(settings.audit_user_header) or None
        wait = self.throttle.blocked(ctx.client_ip)
        if wait:
            raise deny(ctx, 429, "auth_failure", "Too many failed authentication attempts", wait)
        if not self.identity:
            if not settings.allow_no_auth:
                raise HTTPException(
                    status_code=500, detail="Gateway misconfigured: set API_KEY (or ALLOW_NO_AUTH=true)"
                )
            principal = self.identity.anonymous
        else:
            principal = self.identity.lookup(extract_client_key(request))
            if principal is None:
                self.throttle.record(ctx.client_ip)
                raise deny(ctx, 401, "auth_failure", "Invalid or missing API key")
        ctx.principal = principal
        policy = principal.policy
        if not policy.allows_endpoint(endpoint):
            raise deny(ctx, 403, "policy_denied", f"This API key may not use the {endpoint} endpoint")
        limits = policy.limits
        if not limits.any:
            return
        if not self.gate.acquire(principal.limit_key, limits.concurrent):
            raise deny(ctx, 429, "rate_limited", "Too many concurrent requests for this API key", 1)
        ctx.slot_held = limits.concurrent is not None
        try:
            denial = await self.limiter.acquire(principal.limit_key, limits)
        except LimiterUnavailable as exc:
            raise deny(ctx, 503, "rate_limited", "Rate limiting is temporarily unavailable", 5) from exc
        if denial:
            what = "Monthly budget reached" if denial.limit == "budget_per_month" else "Rate limit exceeded"
            raise deny(ctx, 429, "rate_limited", f"{what} ({denial.limit})", denial.retry_after)

    def check_model(self, ctx: RequestContext, *names: str) -> None:
        principal = ctx.principal
        if principal and not principal.policy.allows_model(*names):
            raise deny(ctx, 403, "policy_denied", f"This API key may not use model {names[0]!r}")

    def cap_tokens(self, ctx: RequestContext, body: dict, kind: str) -> None:
        cap = ctx.principal.policy.max_tokens if ctx.principal else None
        if cap is None:
            return
        keys = {"responses": ("max_output_tokens",), "messages": ("max_tokens",)}.get(
            kind, ("max_tokens", "max_completion_tokens")
        )
        present = [k for k in keys if isinstance(body.get(k), int | float)]
        for key in present:
            body[key] = min(int(body[key]), cap)
        if not present:
            body[keys[0]] = cap

    # ------------------------------------------------------------------ content inspection
    def _dlp_scan(self, refs: list[Ref], where: str, enforce: bool) -> tuple[list[Finding], list[str]]:
        findings: list[Finding] = []
        blocked: list[str] = []
        for container, key in refs:
            hits, new = self.dlp.scan(container[key])
            for hit in hits:
                action = hit.action if enforce else "log"
                findings.append(Finding("dlp", hit.detector, action, where, hit.count))
                if action == "block":
                    blocked.append(hit.detector)
            if enforce and new != container[key]:
                container[key] = new
        return findings, blocked

    async def _inspect(self, ctx: RequestContext, refs: list[Ref], where: str, enforce: bool = True) -> None:
        """Run DLP then the guardrail over the referenced texts. Raises (after recording) on a block."""
        refs = [(c, k) for c, k in refs if isinstance(c[k], str) and c[k]]
        policy = ctx.principal.policy if ctx.principal else None
        use_dlp = self.dlp is not None and (policy is None or policy.dlp)
        use_guardrail = self.guardrail is not None and (policy is None or policy.guardrail)
        if not refs or not (use_dlp or use_guardrail):
            return
        noun = "Request" if where == "input" else "Response"
        if use_dlp:
            size = sum(len(c[k]) for c, k in refs)
            if size > _THREAD_SCAN_CHARS:
                findings, blocked = await asyncio.to_thread(self._dlp_scan, refs, where, enforce)
            else:
                findings, blocked = self._dlp_scan(refs, where, enforce)
            ctx.findings.extend(findings)
            if blocked:
                names = ", ".join(sorted(set(blocked)))
                raise deny(
                    ctx, BLOCK_STATUS, "inspection_blocked", f"{noun} blocked by content policy ({names})"
                )
        if use_guardrail:
            try:
                verdict = await self.guardrail.apply(
                    [c[k] for c, k in refs], "INPUT" if where == "input" else "OUTPUT"
                )
            except GuardrailUnavailable as exc:
                log.warning("%s", exc)
                ctx.findings.append(Finding("guardrail", "unavailable", "error", where))
                if enforce and not self.settings.guardrail_fail_open:
                    raise deny(
                        ctx, 503, "inspection_blocked", "Content inspection is temporarily unavailable"
                    ) from exc
                return
            for policy, action in verdict.policies.items():
                ctx.findings.append(Finding("guardrail", policy, action if enforce else "log", where))
            if not enforce:
                return
            if verdict.blocked:
                message = verdict.message or f"{noun} blocked by guardrail"
                raise deny(ctx, BLOCK_STATUS, "inspection_blocked", message)
            if verdict.masked:
                for (container, key), text in zip(refs, verdict.masked, strict=True):
                    container[key] = text

    def _captured(self, parts: list[str]) -> str:
        text = "\n\n".join(p for p in parts if p)
        if self.dlp:
            text = self.dlp.redact(text)
        limit = self.settings.audit_content_max_bytes
        raw = text.encode()
        if len(raw) > limit:
            text = raw[:limit].decode("utf-8", "ignore") + "…[truncated]"
        return text

    async def inspect_request(self, ctx: RequestContext, body: dict, kind: str) -> None:
        if not (self.inspecting or self._keeps_text(ctx)):
            return
        refs = request_refs(body, kind, self.settings.inspect_scope)
        try:
            await self._inspect(ctx, refs, "input")
        finally:
            if self._keeps_text(ctx):
                ctx.request_text = self._captured([c[k] for c, k in refs if isinstance(c[k], str)])

    async def finish_json(self, ctx: RequestContext, data: Any) -> Any:
        """Meter a complete (non-streaming) upstream response; inspect / capture its text if enabled."""
        if isinstance(data, dict):
            ctx.merge_usage(data.get("usage"))
        if not self.want_output_text:
            return data
        refs = response_refs(data)
        try:
            if self.output_inspected(ctx):
                await self._inspect(ctx, refs, "output")
        finally:
            if self._keeps_text(ctx):
                ctx.response_text = self._captured([c[k] for c, k in refs if isinstance(c[k], str)])
        return data

    async def finish_stream(self, ctx: RequestContext, text: str) -> None:
        """A stream has already been sent, so findings on it are recorded but cannot be enforced."""
        if not text:
            return
        holder = {"text": text}
        try:
            if self.output_inspected(ctx):
                await self._inspect(ctx, [(holder, "text")], "output", enforce=False)
        finally:
            if self._keeps_text(ctx):
                ctx.response_text = self._captured([text])

    # ------------------------------------------------------------------ completion
    def complete(self, ctx: RequestContext) -> None:
        duration = time.monotonic() - ctx.started
        principal = ctx.principal
        if principal and ctx.slot_held:
            ctx.slot_held = False
            self.gate.release(principal.limit_key)
        ctx.cost_micros = ctx.estimate_cost() if ctx.usage else None
        if principal:
            limits = principal.policy.limits
            tokens, cost = ctx.total_tokens, ctx.cost_micros or 0
            counted = tokens and (limits.tokens_per_minute is not None or limits.tokens_per_day is not None)
            if counted or (cost and limits.budget_per_month is not None):
                spawn(self.limiter.debit(principal.limit_key, limits, tokens, cost), self._tasks)
        if self.metrics:
            self.metrics.observe(ctx, duration)
        if (self.audit or self.usage) and ctx.path.startswith("/v1/"):
            event = build_event(ctx, duration, self.capture)
            if self.audit:
                self.audit.emit(event)
            if self.usage:
                # Event rows never hold prompt or response text. For callers being recorded it is
                # stored apart from the row, for a limited time (ACTIVITY_CONTENT_DAYS).
                row = {k: v for k, v in event.items() if k != "content"}
                content = None
                if self.records(ctx):
                    texts = {"request": ctx.request_text, "response": ctx.response_text}
                    content = {k: v for k, v in texts.items() if v is not None} or None
                    if content:
                        row["has_content"] = True
                        content["principal"] = row["principal"]
                self.usage.record(row, known_model=ctx.model_known or 0 < ctx.status < 400, content=content)

    def admin_event(
        self, ctx: RequestContext, name: str, admin: str | None, role: str = "admin", **fields: Any
    ) -> None:
        """Record what an admin or portal user did (or was refused) in the audit log and activity view."""
        event = {
            "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "event": name,
            "request_id": ctx.request_id,
            role: admin,
            "client_ip": ctx.client_ip,
            "method": ctx.method,
            "path": ctx.path,
            **fields,
        }
        if self.audit:
            self.audit.emit(event)
        if self.usage:
            self.usage.record(event)

    async def background(self) -> None:
        """Periodic work: flush usage to its store and pick up key changes made on other replicas."""
        refresh_every = max(1.0, self.settings.key_refresh_seconds)
        next_refresh = 0.0
        while True:
            if self.keys and time.monotonic() >= next_refresh:
                next_refresh = time.monotonic() + refresh_every
                await self.keys.refresh()
            if self.usage:
                await self.usage.flush()
            await asyncio.sleep(min(FLUSH_SECONDS, refresh_every))

    async def aclose(self) -> None:
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.limiter.aclose()
        if self.usage:
            await self.usage.flush()
        if self.redis is not None:
            await self.redis.aclose()
        if self.audit:
            self.audit.close()
