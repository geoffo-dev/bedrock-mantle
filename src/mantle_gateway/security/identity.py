"""Who is calling: API keys resolved to named principals with a policy."""

from __future__ import annotations

import fnmatch
import hashlib
import time
from dataclasses import dataclass, field
from datetime import UTC

from ..config import Settings
from .config import KeyEntry, Limits, PolicyFields, SecurityFile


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
        default = _policy(PolicyFields(), sec.defaults)
        self._file: dict[str, tuple[Principal, float | None]] = {
            hash_key(k): (Principal("default", default), None) for k in settings.api_keys
        }
        self.has_default_keys = bool(settings.api_keys)
        self.file_entries: dict[str, KeyEntry] = {}
        for entry in sec.keys:
            if entry.id in self.file_entries or entry.id in self.RESERVED:
                raise ValueError(f"Duplicate or reserved key id {entry.id!r} in security config")
            self.file_entries[entry.id] = entry
            if not entry.disabled:
                self._file[entry.key_sha256] = (
                    Principal(entry.id, _policy(entry, sec.defaults)),
                    _expiry(entry),
                )
        self.anonymous = Principal("anonymous", default)
        self.managed_entries: dict[str, KeyEntry] = {}
        self._managed: dict[str, tuple[Principal, float | None]] = {}
        self._refresh_flags()

    def _refresh_flags(self) -> None:
        principals = [p for p, _ in (*self._file.values(), *self._managed.values())]
        self.any_limits = any(p.policy.limits.any for p in [*principals, self.anonymous])

    @property
    def named(self) -> list[str]:
        return [*self.file_entries, *self.managed_entries]

    def set_managed(self, entries: list[KeyEntry]) -> None:
        """Replace the UI-managed keys. An id that collides with a file key is ignored (the file wins)."""
        usable = {e.id: e for e in entries if e.id not in self.file_entries and e.id not in self.RESERVED}
        managed = {
            e.key_sha256: (Principal(e.id, _policy(e, self._defaults)), _expiry(e))
            for e in usable.values()
            if not e.disabled and e.key_sha256 not in self._file
        }
        self.managed_entries, self._managed = usable, managed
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
