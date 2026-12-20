"""Who is calling: API keys resolved to named principals with a policy."""

from __future__ import annotations

import fnmatch
import hashlib
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC

from ..config import Settings
from .config import KeyEntry, Limits, PolicyFields, SecurityFile, Tier

log = logging.getLogger(__name__)


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


@dataclass(frozen=True)
class Policy:
    models: tuple[str, ...] | None = None
    endpoints: frozenset[str] | None = None
    max_tokens: int | None = None
    limits: Limits = field(default_factory=Limits)
    dlp: bool = True  # scan with the DLP patterns, when the gateway has DLP on
    guardrail: bool = True  # apply the Bedrock guardrail, when the gateway has one
    output: bool | None = None  # inspect model output too; None = the gateway's INSPECT_OUTPUT
    record: bool = False  # keep prompt and response text for the admin UI, when ACTIVITY_CONTENT is on

    @property
    def inspect(self) -> bool:
        return self.dlp or self.guardrail

    def allows_endpoint(self, endpoint: str) -> bool:
        return self.endpoints is None or endpoint in self.endpoints

    def allows_model(self, *names: str) -> bool:
        if self.models is None:
            return True
        return any(fnmatch.fnmatchcase(n, pat) for n in names if n for pat in self.models)


@dataclass(frozen=True)
class Principal:
    id: str
    policy: Policy = field(default_factory=Policy)
    bucket: str = ""  # shared by all of one person's self-service keys

    @property
    def limit_key(self) -> str:
        """What rate limits are counted against: the person for self-service keys, else the key."""
        return self.bucket or self.id


def user_bucket(user: str) -> str:
    return "u:" + hashlib.sha256(user.encode()).hexdigest()[:24]


def inherit(own: PolicyFields, base: PolicyFields) -> PolicyFields:
    """`own` with every unset field taken from `base`."""
    return PolicyFields(
        models=own.models if own.models is not None else base.models,
        endpoints=own.endpoints if own.endpoints is not None else base.endpoints,
        max_tokens=own.max_tokens if own.max_tokens is not None else base.max_tokens,
        limits=own.limits.merged(base.limits),
        inspect=own.inspect if own.inspect is not None else base.inspect,
        controls=own.controls.merged(base.controls),
    )


def _policy(own: PolicyFields, defaults: PolicyFields) -> Policy:
    models = own.models if own.models is not None else defaults.models
    endpoints = own.endpoints if own.endpoints is not None else defaults.endpoints
    inspect = own.inspect if own.inspect is not None else defaults.inspect
    controls = own.controls.merged(defaults.controls)
    exempt = inspect is False  # the older all-or-nothing switch still wins
    return Policy(
        models=tuple(models) if models is not None else None,
        endpoints=frozenset(endpoints) if endpoints is not None else None,
        max_tokens=own.max_tokens if own.max_tokens is not None else defaults.max_tokens,
        limits=own.limits.merged(defaults.limits),
        dlp=not exempt and controls.dlp is not False,
        guardrail=not exempt and controls.guardrail is not False,
        output=False if exempt else controls.output,
        record=bool(controls.record),
    )


def _expiry(entry: KeyEntry) -> float | None:
    if entry.expires_at is None:
        return None
    when = entry.expires_at
    return (when if when.tzinfo else when.replace(tzinfo=UTC)).timestamp()


class IdentityStore:
    """Looks keys up by SHA-256, so neither the config file nor memory comparisons expose key material.

    Keys from API_KEY become the `default` principal and security.yaml adds named keys; both are fixed
    for the life of the process. Keys managed in the admin UI are merged in with `set_managed`.
    """

    RESERVED = ("default", "anonymous")

    def __init__(self, settings: Settings, sec: SecurityFile) -> None:
        self._defaults = sec.defaults
        self.tiers: dict[str, Tier] = {}
        for tier in sec.tiers:
            if tier.name in self.tiers:
                raise ValueError(f"Duplicate tier {tier.name!r} in security config")
            self.tiers[tier.name] = tier
        self.blocked_users: dict[str, dict] = {}
        self.user_policies: dict[str, PolicyFields] = {}  # per-person overrides set by admins
        default = _policy(PolicyFields(), sec.defaults)
        self._file: dict[str, tuple[Principal, float | None]] = {
            hash_key(k): (Principal("default", default), None) for k in settings.api_keys
        }
        self.has_default_keys = bool(settings.api_keys)
        self.file_entries: dict[str, KeyEntry] = {}
        for entry in sec.keys:
            if entry.id in self.file_entries or entry.id in self.RESERVED:
                raise ValueError(f"Duplicate or reserved key id {entry.id!r} in security config")
            if entry.tier is not None and entry.tier not in self.tiers:
                raise ValueError(f"Key {entry.id!r} refers to unknown tier {entry.tier!r}")
            self.file_entries[entry.id] = entry
            if not entry.disabled:
                self._file[entry.key_sha256] = (self._principal(entry), _expiry(entry))
        self.anonymous = Principal("anonymous", default)
        self.managed_entries: dict[str, KeyEntry] = {}
        self._managed: dict[str, tuple[Principal, float | None]] = {}
        self._refresh_flags()

    def _refresh_flags(self) -> None:
        principals = [p for p, _ in (*self._file.values(), *self._managed.values())]
        self.any_limits = any(p.policy.limits.any for p in [*principals, self.anonymous])
        self.any_output = any(p.policy.output for p in [*principals, self.anonymous])
        self.any_record = any(p.policy.record for p in [*principals, self.anonymous])

    def base_policy(self, tier: str | None) -> PolicyFields:
        """The policy a key starts from: its tier over the defaults, or just the defaults."""
        return inherit(self.tiers[tier], self._defaults) if tier is not None else self._defaults

    def entry(self, key_id: str) -> KeyEntry | None:
        return self.file_entries.get(key_id) or self.managed_entries.get(key_id)

    def principal_of(self, entry: KeyEntry) -> Principal:
        """The principal a key resolves to, or would if its tier still existed."""
        return self._principal(
            entry if entry.tier in (None, *self.tiers) else entry.model_copy(update={"tier": None})
        )

    def person_policy(self, user: str | None, tier: str | None) -> PolicyFields:
        """What a person's keys start from: their own overrides, over their tier, over the defaults."""
        base = self.base_policy(tier)
        own = self.user_policies.get(user) if user else None
        return inherit(own, base) if own is not None else base

    def _principal(self, entry: KeyEntry) -> Principal:
        policy = _policy(entry, self.person_policy(entry.user, entry.tier))
        return Principal(entry.id, policy, user_bucket(entry.user) if entry.user else "")

    def tier_for(self, values: set[str]) -> str | None:
        """The first tier open to someone holding these roles / groups."""
        for tier in self.tiers.values():
            if not tier.groups or values.intersection(tier.groups):
                return tier.name
        return None

    def keys_of(self, user: str) -> list[KeyEntry]:
        return [e for e in self.managed_entries.values() if e.user == user]

    @property
    def named(self) -> list[str]:
        return [*self.file_entries, *self.managed_entries]

    def set_managed(
        self,
        entries: list[KeyEntry],
        blocked: dict[str, dict] | None = None,
        user_policies: dict[str, PolicyFields] | None = None,
    ) -> None:
        """Replace the UI-managed keys. An id that collides with a file key is ignored (the file wins).

        Keys of a blocked person, and keys whose tier no longer exists, are kept in the list but refused.
        """
        blocked = blocked or {}
        self.user_policies = dict(user_policies or {})
        usable = {e.id: e for e in entries if e.id not in self.file_entries and e.id not in self.RESERVED}
        managed = {}
        for e in usable.values():
            if e.disabled or e.key_sha256 in self._file or (e.user and e.user in blocked):
                continue
            if e.tier is not None and e.tier not in self.tiers:
                log.warning(
                    "Key %r refers to unknown tier %r and is refused until that is fixed", e.id, e.tier
                )
                continue
            managed[e.key_sha256] = (self._principal(e), _expiry(e))
        self.managed_entries, self._managed, self.blocked_users = usable, managed, dict(blocked)
        self._refresh_flags()

    def __bool__(self) -> bool:
        return bool(self._file or self._managed)

    def lookup(self, presented: str | None) -> Principal | None:
        if not presented:
            return None
        digest = hash_key(presented)
        found = self._file.get(digest) or self._managed.get(digest)
        if found is None or (found[1] is not None and time.time() >= found[1]):
            return None
        return found[0]
