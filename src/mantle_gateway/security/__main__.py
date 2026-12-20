"""`python -m mantle_gateway.security new-key [id]` prints a new API key and its security.yaml entry."""

from __future__ import annotations

import secrets
import sys

from .identity import hash_key


def main(argv: list[str]) -> int:
    if not argv or argv[0] != "new-key":
        print("usage: python -m mantle_gateway.security new-key [id]", file=sys.stderr)
        return 2
    key_id = argv[1] if len(argv) > 1 else "my-app"
    key = "mgw_" + secrets.token_urlsafe(32)
    print(f"API key (give to the client, shown once):\n  {key}\n")
    print(f"security.yaml entry:\n  - id: {key_id}\n    key_sha256: {hash_key(key)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
