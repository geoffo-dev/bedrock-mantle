"""Who is calling: API keys resolved to named principals with a policy."""

from __future__ import annotations

import fnmatch
import hashlib
from dataclasses import dataclass, field

from ..config import Settings
from .config import Limits, PolicyFields, SecurityFile


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


@dataclass(frozen=True)
class Policy:
    models: tuple[str, ...] | None = None
    endpoints: frozenset[str] | None = None
    max_tokens: int | None = None
    limits: Limits = field(default_factory=Limits)
    inspect: bool = True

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


def _policy(own: PolicyFields, defaults: PolicyFields) -> Policy:
    models = own.models if own.models is not None else defaults.models
    endpoints = own.endpoints if own.endpoints is not None else defaults.endpoints
    inspect = own.inspect if own.inspect is not None else defaults.inspect
    return Policy(
        models=tuple(models) if models is not None else None,
        endpoints=frozenset(endpoints) if endpoints is not None else None,
        max_tokens=own.max_tokens if own.max_tokens is not None else defaults.max_tokens,
        limits=own.limits.merged(defaults.limits),
        inspect=True if inspect is None else inspect,
    )


class IdentityStore:
    """Looks keys up by SHA-256, so neither the config file nor memory comparisons expose key material.

    Keys from API_KEY become the `default` principal; security.yaml adds named keys.
    """

    def __init__(self, settings: Settings, sec: SecurityFile) -> None:
        default = _policy(PolicyFields(), sec.defaults)
        self._by_hash: dict[str, Principal] = {
            hash_key(k): Principal("default", default) for k in settings.api_keys
        }
        self.named: list[str] = []
        seen: set[str] = set()
        for entry in sec.keys:
            if entry.id in seen:
                raise ValueError(f"Duplicate key id {entry.id!r} in security config")
            seen.add(entry.id)
            if not entry.disabled:
                self.named.append(entry.id)
                self._by_hash[entry.key_sha256] = Principal(entry.id, _policy(entry, sec.defaults))
        self.anonymous = Principal("anonymous", default)
        self.any_limits = any(p.policy.limits.any for p in [*self._by_hash.values(), self.anonymous])

    def __bool__(self) -> bool:
        return bool(self._by_hash)

    def lookup(self, presented: str | None) -> Principal | None:
        return self._by_hash.get(hash_key(presented)) if presented else None
