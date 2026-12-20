"""Prometheus metrics. Each app has its own registry; nothing is registered unless METRICS_ENABLED."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest

from .context import RequestContext

_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600)


class Metrics:
    def __init__(self) -> None:
        self.registry = reg = CollectorRegistry()
        ns = "mantle_gateway"
        self.requests = Counter(
            f"{ns}_requests", "Requests handled", ["endpoint", "model", "status", "outcome"], registry=reg
        )
        self.principal_requests = Counter(
            f"{ns}_principal_requests", "Requests per API key", ["principal", "outcome"], registry=reg
        )
        self.duration = Histogram(
            f"{ns}_request_duration_seconds",
            "Time until the response (or stream) finished",
            ["endpoint", "stream"],
            buckets=_BUCKETS,
            registry=reg,
        )
        self.tokens = Counter(
            f"{ns}_tokens", "Tokens metered", ["principal", "model", "direction"], registry=reg
        )
        self.cost = Counter(
            f"{ns}_estimated_cost",
            "Estimated cost of metered tokens, from the prices in models.yaml (in its currency)",
            ["principal", "model"],
            registry=reg,
        )
        self.in_flight = Gauge(f"{ns}_in_flight_requests", "Requests in progress", registry=reg)
        self.security_events = Counter(
            f"{ns}_security_events",
            "Requests ended or flagged by a security control",
            ["event"],
            registry=reg,
        )
        self.findings = Counter(
            f"{ns}_inspection_findings",
            "Content inspection findings",
            ["engine", "detector", "action", "where"],
            registry=reg,
        )
        self.audit_dropped = Counter(
            f"{ns}_audit_events_dropped", "Audit events dropped because the queue was full", registry=reg
        )
        self.limiter_errors = Counter(f"{ns}_limiter_errors", "Rate-limit store (Redis) errors", registry=reg)

    def observe(self, ctx: RequestContext, duration: float) -> None:
        endpoint = ctx.endpoint or "other"
        # Only label with models the gateway knows or the upstream accepted, so clients cannot mint series.
        model = ctx.model if ctx.model and (ctx.model_known or ctx.status < 400) else "-"
        if ctx.event:
            outcome = ctx.event
        elif ctx.status >= 500:
            outcome = "error"
        elif ctx.status >= 400:
            outcome = "rejected"
        else:
            outcome = "ok"
        self.requests.labels(endpoint, model, str(ctx.status), outcome).inc()
        if ctx.principal:
            self.principal_requests.labels(ctx.principal.id, outcome).inc()
        self.duration.labels(endpoint, "true" if ctx.stream else "false").observe(duration)
        if ctx.event:
            self.security_events.labels(ctx.event).inc()
        elif ctx.findings:
            self.security_events.labels("inspection_flagged").inc()
        for f in ctx.findings:
            self.findings.labels(f.engine, f.detector, f.action, f.where).inc(f.count)
        if ctx.principal and (ctx.input_tokens or ctx.output_tokens):
            self.tokens.labels(ctx.principal.id, model, "input").inc(ctx.input_tokens)
            self.tokens.labels(ctx.principal.id, model, "output").inc(ctx.output_tokens)
        if ctx.principal and ctx.cost_micros:
            self.cost.labels(ctx.principal.id, model).inc(ctx.cost_micros / 1_000_000)

    def render(self) -> bytes:
        return generate_latest(self.registry)
