"""Local pattern-based data-loss prevention: secrets and card numbers, plus custom patterns.

Matched text is never logged; findings carry only the detector name and a count.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..config import DlpConfig


def _luhn(match: re.Match) -> bool:
    digits = [int(c) for c in match.group() if c.isdigit()]
    if not 13 <= len(digits) <= 19 or len(set(digits)) == 1:
        return False
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


# name: (pattern, default action, optional validator)
BUILTIN: dict[str, tuple[str, str, object]] = {
    "aws_access_key": (r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b", "block", None),
    "private_key": (r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----", "block", None),
    "github_token": (r"\bgh[pousr]_[A-Za-z0-9]{36,}\b|\bgithub_pat_[A-Za-z0-9_]{22,}\b", "block", None),
    "slack_token": (r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b", "block", None),
    "api_key": (r"\bsk-[A-Za-z0-9_-]{20,}\b", "block", None),
    "jwt": (r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}", "log", None),
    "credit_card": (r"(?<![\d.])\d(?:[ -]?\d){12,18}(?![\d.])", "redact", _luhn),
    "email": (r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", "off", None),
}


@dataclass(frozen=True)
class Detector:
    name: str
    regex: re.Pattern
    action: str
    validate: object = None


@dataclass
class Hit:
    detector: str
    action: str
    count: int


class Dlp:
    def __init__(self, config: DlpConfig | None = None) -> None:
        config = config or DlpConfig()
        unknown = set(config.detectors) - set(BUILTIN)
        if unknown:
            raise ValueError(f"Unknown DLP detectors: {sorted(unknown)} (known: {sorted(BUILTIN)})")
        self.detectors: list[Detector] = []
        for name, (pattern, default, validate) in BUILTIN.items():
            action = config.detectors.get(name, default)
            if action != "off":
                self.detectors.append(Detector(name, re.compile(pattern), action, validate))
        for custom in config.custom:
            self.detectors.append(Detector(custom.name, re.compile(custom.pattern), custom.action))

    def scan(self, text: str, redact_all: bool = False) -> tuple[list[Hit], str]:
        """Return the hits and the text with `redact` detectors (or every detector) masked."""
        hits: list[Hit] = []
        for det in self.detectors:
            count = 0
            mask = redact_all or det.action == "redact"

            def replace(match: re.Match, det=det, mask=mask) -> str:
                nonlocal count
                if det.validate and not det.validate(match):
                    return match.group()
                count += 1
                return f"[REDACTED:{det.name}]" if mask else match.group()

            text = det.regex.sub(replace, text)
            if count:
                hits.append(Hit(det.name, det.action, count))
        return hits, text

    def redact(self, text: str) -> str:
        return self.scan(text, redact_all=True)[1]
