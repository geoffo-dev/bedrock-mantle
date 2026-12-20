"""Environment settings and the optional models.yaml file."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Literal

import yaml
from pydantic import AliasChoices, BaseModel, ConfigDict, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

log = logging.getLogger(__name__)

ApiKind = Literal["chat", "responses", "messages", "bedrock"]
BaseKind = Literal["v1", "openai/v1"]
ThinkingMode = Literal["adaptive", "budget", "none"]

DEFAULT_MODELS_CONFIG_PATHS = (Path("/app/config/models.yaml"), Path("config/models.yaml"))


class Settings(BaseSettings):
    """Runtime configuration, read from environment variables (case-insensitive)."""

    model_config = SettingsConfigDict(extra="ignore", populate_by_name=True)

    # Inbound auth: comma-separated list of keys clients (e.g. Open WebUI) must present.
    api_key: str = ""
    allow_no_auth: bool = False

    # Upstream (AWS)
    aws_region: str = Field(
        default="us-east-1", validation_alias=AliasChoices("AWS_REGION", "AWS_DEFAULT_REGION", "aws_region")
    )
    aws_bearer_token_bedrock: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "AWS_BEARER_TOKEN_BEDROCK", "BEDROCK_API_KEY", "aws_bearer_token_bedrock"
        ),
    )
    mantle_base_url: str | None = None
    bedrock_runtime_url: str | None = None
    token_refresh_seconds: int = 600
    # Refuse cross-region inference profiles (eu./us./global. ... IDs and inference-profile ARNs), so every
    # request is processed in AWS_REGION. Mantle itself is always regional.
    in_region_only: bool = False

    # Model catalog
    models_config: str | None = None
    model_discovery: bool = True
    model_cache_ttl: int = 600

    # Behaviour
    reasoning_format: Literal["reasoning_content", "think_tags", "none"] = "reasoning_content"
    anthropic_version: str = "2023-06-01"
    claude_prompt_caching: bool = False
    fetch_remote_images: bool = True
    max_image_bytes: int = 20 * 1024 * 1024
    embedding_concurrency: int = 8

    # Server
    request_timeout: float = 600.0
    log_level: str = "INFO"
    log_format: Literal["text", "json"] = "text"
    max_body_bytes: int = 100 * 1024 * 1024  # 0 = unlimited
    # Browser origins allowed to call /v1 directly (comma-separated, or * for any). Empty = no CORS headers.
    cors_allow_origins: str = ""

    # Optional security controls (all off by default; see README "Security controls")
    security_config: str | None = None  # security.yaml: named keys, per-key policy, limits, DLP detectors
    auth_fail_limit: int = 0  # failed auth attempts per client address per minute before 429 (0 = off)
    audit_log: bool = False  # one JSON line per /v1 request on stdout
    audit_log_content: bool = False  # also record prompt / response text (sensitive!)
    audit_content_max_bytes: int = 16384
    audit_user_header: str = ""  # e.g. x-openwebui-user-email: recorded as end_user in audit events
    metrics_enabled: bool = False  # Prometheus /metrics
    metrics_token: str = ""  # Bearer token required for /metrics when set
    redis_url: str | None = None  # share rate-limit counters across replicas
    rate_limit_fail_open: bool = True  # if Redis is down: per-replica limits (true) or 503 (false)
    dlp_enabled: bool = False  # built-in pattern scanning of prompts
    guardrail_id: str | None = None  # Bedrock guardrail ID or ARN to apply to prompts
    guardrail_version: str = "DRAFT"
    guardrail_fail_open: bool = False  # if ApplyGuardrail fails: let the request through (true) or 503
    guardrail_timeout: float = 10.0
    inspect_scope: Literal["last_user", "all"] = "last_user"
    inspect_output: bool = False  # also inspect model output (streams: detect-only)

    # Optional admin UI at /admin (README "Admin UI"): usage per key, key management, OIDC login
    admin_ui_enabled: bool = False
    admin_base_url: str = ""  # public URL of the gateway, e.g. https://gateway.example.com
    oidc_issuer: str = ""  # e.g. https://keycloak.example.com/realms/main
    oidc_client_id: str = ""
    oidc_client_secret: str = ""
    oidc_scopes: str = "openid profile email"
    oidc_admin_claim: str = "realm_access.roles"  # dotted path to a claim holding roles / groups
    oidc_admin_value: str = "mantle-admin"  # the role / group that makes someone an admin
    admin_session_secret: str = ""  # signs the session cookie; at least 32 characters
    admin_session_hours: float = 8
    usage_retention_days: int = 30
    ui_events_max: int = 10000  # recent events kept for the activity view
    # Lets admins record prompt and response text for chosen keys, people or tiers (the `record`
    # control) and read it in the admin UI. Off: the control has no effect and nothing is stored.
    activity_content: bool = False
    activity_content_days: int = 7  # how long recorded text stays readable
    key_refresh_seconds: float = 15  # how often replicas pick up key changes made in the UI
    # Optional self-service portal at /portal (README "Self-service keys"): users issue their own keys
    self_service_enabled: bool = False
    portal_base_url: str = ""  # public URL users reach the portal on; defaults to ADMIN_BASE_URL
    oidc_user_claim: str = ""  # claim holding the user's roles / groups; defaults to OIDC_ADMIN_CLAIM
    oidc_user_value: str = "mantle-user"  # role / group allowed to self-serve; "*" = anyone who can sign in
    self_service_max_keys: int = 3  # keys one person may hold
    self_service_key_days: int = 90  # keys expire this long after issue or renewal (0 = never)

    @property
    def portal_url(self) -> str:
        return (self.portal_base_url or self.admin_base_url).rstrip("/")

    @property
    def user_claim(self) -> str:
        return self.oidc_user_claim or self.oidc_admin_claim

    @property
    def web_ui(self) -> bool:
        return self.admin_ui_enabled or self.self_service_enabled

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip().rstrip("/") for o in self.cors_allow_origins.split(",") if o.strip()]

    @property
    def api_keys(self) -> list[str]:
        return [k.strip() for k in self.api_key.split(",") if k.strip()]

    @property
    def mantle_url(self) -> str:
        return (self.mantle_base_url or f"https://bedrock-mantle.{self.aws_region}.api.aws").rstrip("/")

    @property
    def runtime_url(self) -> str:
        return (
            self.bedrock_runtime_url or f"https://bedrock-runtime.{self.aws_region}.amazonaws.com"
        ).rstrip("/")


class Price(BaseModel):
    """Price per million tokens, in `ModelsFile.currency`. Cache prices default to the input price."""

    model_config = ConfigDict(extra="forbid")

    input: float = Field(default=0, ge=0)
    output: float = Field(default=0, ge=0)
    cache_read: float | None = Field(default=None, ge=0)
    cache_write: float | None = Field(default=None, ge=0)


class ModelEntry(BaseModel):
    """One model in models.yaml. Every field except `id` is optional."""

    id: str
    alias: str | None = None
    name: str | None = None
    price: Price | None = None  # what you pay per million tokens; enables cost estimates and budgets
    type: Literal["chat", "embedding"] = "chat"
    api: ApiKind | None = None
    base: BaseKind | None = None
    max_tokens: int | None = None
    default_effort: str | None = None
    thinking: ThinkingMode | None = None
    allow_sampling: bool | None = None
    forced_tool_choice: bool | None = None
    hidden: bool = False
    owned_by: str | None = None
    # Embedding options
    dimensions: int | None = None
    input_type: str | None = None

    @property
    def public_id(self) -> str:
        return self.alias or self.id


class ModelsFile(BaseModel):
    currency: str = "USD"  # label for `price` values; nothing is converted
    discovery: bool = True
    allow_list: bool = False
    hide: list[str] = Field(default_factory=list)
    models: list[ModelEntry] = Field(default_factory=list)


def load_models_file(settings: Settings) -> ModelsFile:
    path: Path | None = None
    if settings.models_config:
        path = Path(settings.models_config)
        if not path.is_file():
            raise FileNotFoundError(f"MODELS_CONFIG points to a missing file: {path}")
    else:
        path = next((p for p in DEFAULT_MODELS_CONFIG_PATHS if p.is_file()), None)
    if path is None:
        log.info("No models.yaml found; using model discovery and built-in routing rules only")
        return ModelsFile()
    data = yaml.safe_load(path.read_text()) or {}
    models_file = ModelsFile.model_validate(data)
    log.info("Loaded %d model entries from %s", len(models_file.models), path)
    return models_file
