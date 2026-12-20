"""API keys managed from the admin UI, kept in Redis so every replica sees the same set.

Only the SHA-256 of a key is stored. Replicas poll a version counter and reload when it changes.
"""

from __future__ import annotations

import json
import logging

from .config import KeyEntry, PolicyFields
from .identity import IdentityStore

log = logging.getLogger(__name__)

KEYS, VERSION, BLOCKED = "mgw:keys", "mgw:keys:version", "mgw:users:blocked"
POLICIES = "mgw:users:policy"


class KeyStore:
    def __init__(self, redis, identity: IdentityStore) -> None:
        self._redis = redis
        self._identity = identity
        self._seen: str | None = None
        self.available = False  # whether the last read from Redis succeeded

    async def refresh(self, force: bool = False) -> None:
        """Reload managed keys if they changed. On a Redis error the last known set stays in force."""
        try:
            version = await self._redis.get(VERSION) or "0"
            if force or version != self._seen:
                raw = await self._redis.hgetall(KEYS)
                entries = []
                for key_id, value in raw.items():
                    try:
                        entries.append(KeyEntry.model_validate_json(value))
                    except ValueError as exc:
                        log.warning("Ignoring invalid stored key %r: %s", key_id, exc)
                blocked = {}
                for user, value in (await self._redis.hgetall(BLOCKED)).items():
                    try:
                        blocked[user] = json.loads(value)
                    except ValueError:
                        blocked[user] = {}
                policies = {}
                for user, value in (await self._redis.hgetall(POLICIES)).items():
                    try:
                        policies[user] = PolicyFields.model_validate_json(value)
                    except ValueError as exc:
                        log.warning("Ignoring invalid stored policy for %r: %s", user, exc)
                self._identity.set_managed(entries, blocked, policies)
                self._seen = version
            self.available = True
        except Exception as exc:  # noqa: BLE001 - keep serving with the keys already loaded
            if self.available or self._seen is None:
                log.warning("Could not read managed API keys from Redis (%s); keeping the current set", exc)
            self.available = False
            self._seen = self._seen or ""

    async def put(self, entry: KeyEntry) -> None:
        await self._redis.hset(KEYS, entry.id, entry.model_dump_json(exclude_none=True))
        await self._redis.incr(VERSION)
        await self.refresh(force=True)

    async def delete(self, key_id: str) -> None:
        await self._redis.hdel(KEYS, key_id)
        await self._redis.incr(VERSION)
        await self.refresh(force=True)

    async def set_user_policy(self, user: str, policy: PolicyFields | None) -> None:
        """Set (or with None, clear) one person's overrides; they apply to all their self-service keys."""
        if policy is None:
            await self._redis.hdel(POLICIES, user)
        else:
            await self._redis.hset(POLICIES, user, policy.model_dump_json(exclude_none=True))
        await self._redis.incr(VERSION)
        await self.refresh(force=True)

    async def set_blocked(self, user: str, info: dict | None) -> None:
        """Block (info given) or unblock (None) a person: all their self-service keys are refused."""
        if info is None:
            await self._redis.hdel(BLOCKED, user)
        else:
            await self._redis.hset(BLOCKED, user, json.dumps(info))
        await self._redis.incr(VERSION)
        await self.refresh(force=True)
