"""LearnWeave identifier rules shared by the learning bridge and integrations."""

from __future__ import annotations

import hashlib
import re

_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")


def is_identifier(value: str) -> bool:
    """Return whether ``value`` is a valid LearnWeave identifier."""
    return _IDENTIFIER.fullmatch(value) is not None


def identifier(value: str) -> str:
    """Return ``value`` if it is a LearnWeave identifier, otherwise a stable digest of it."""
    if is_identifier(value):
        return value
    return "sha256:" + hashlib.sha256(value.encode()).hexdigest()[:40]
