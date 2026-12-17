"""Deprecation paths for APIs that moved to single configuration objects."""

from __future__ import annotations

import warnings
from typing import TYPE_CHECKING, Any

from feedback_manager.errors import FeedbackConfigurationError

if TYPE_CHECKING:
    from collections.abc import Mapping

REMOVAL_VERSION = "0.5.0"


def deprecated(message: str, *, stacklevel: int = 3) -> None:
    """Warn the caller of the public API that called this helper.

    The default ``stacklevel`` points at the caller of the function that calls
    `deprecated` directly.
    """
    warnings.warn(
        f"{message}; the old form will be removed in {REMOVAL_VERSION}",
        DeprecationWarning,
        stacklevel=stacklevel,
    )


def article(name: str) -> str:
    """Return ``name`` with its indefinite article, such as ``"an AgxaiRuntimeConfig"``."""
    return f"{'an' if name[:1].lower() in 'aeiou' else 'a'} {name}"


def resolve_config[C](kind: type[C], config: C | None, legacy: Mapping[str, Any], *, api: str) -> C:
    """Return the configuration for ``api``, built from deprecated keywords if needed.

    Raises:
        FeedbackConfigurationError: If both forms are passed or ``config`` has
            the wrong type.
    """
    if legacy:
        if config is not None:
            raise FeedbackConfigurationError(
                f"pass either {article(kind.__name__)} or keyword arguments to {api}, not both"
            )
        deprecated(
            f"passing keyword arguments to {api} is deprecated; pass {article(kind.__name__)}",
            stacklevel=4,
        )
        return kind(**legacy)
    if config is None:
        return kind()
    if not isinstance(config, kind):
        raise FeedbackConfigurationError(
            f"{api} expects {article(kind.__name__)}, not {type(config).__name__}"
        )
    return config
