"""Runtime checks shared by request and configuration objects.

Annotations are not enforced at runtime, so every public request and
configuration object validates its fields when it is built. Invalid input
never reaches a store, router, policy, or the LearnWeave bridge.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from feedback_manager.errors import FeedbackConfigurationError, FeedbackValidationError

if TYPE_CHECKING:
    from feedback_manager.core._types import OpenStringValue


def coerce_uuid(value: object, *, name: str) -> UUID:
    """Return ``value`` as a `UUID`; a canonical UUID string is accepted.

    Raises:
        FeedbackValidationError: If ``value`` is neither a `UUID` nor a valid
            UUID string.
    """
    if isinstance(value, UUID):
        return value
    if not isinstance(value, str):
        raise FeedbackValidationError(
            f"{name} must be a UUID or a UUID string, not {type(value).__name__}"
        )
    try:
        return UUID(value)
    except ValueError:
        raise FeedbackValidationError(f"{name} is not a valid UUID") from None


def check_identifier(
    value: object,
    *,
    name: str,
    error: type[FeedbackValidationError | FeedbackConfigurationError] = FeedbackValidationError,
) -> str | None:
    """Return ``value`` if it is ``None`` or a non-empty string without padding.

    Raises:
        FeedbackValidationError: Or ``error``, otherwise.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise error(f"{name} must be a string, not {type(value).__name__}")
    if not value or value.isspace() or value != value.strip():
        raise error(f"{name} must be a non-empty string without surrounding whitespace")
    return value


def check_text(value: object, *, name: str) -> str | None:
    """Return ``value`` if it is ``None`` or a string.

    Raises:
        FeedbackValidationError: Otherwise.
    """
    if value is not None and not isinstance(value, str):
        raise FeedbackValidationError(f"{name} must be a string, not {type(value).__name__}")
    return value


def check_mapping(value: object, *, name: str) -> Mapping[str, Any] | None:
    """Return ``value`` if it is ``None`` or a mapping.

    Raises:
        FeedbackValidationError: Otherwise.
    """
    if value is not None and not isinstance(value, Mapping):
        raise FeedbackValidationError(f"{name} must be a mapping, not {type(value).__name__}")
    return value


def check_aware(value: object, *, name: str) -> datetime | None:
    """Return ``value`` if it is ``None`` or a timezone-aware datetime.

    Raises:
        FeedbackValidationError: Otherwise.
    """
    if value is None:
        return None
    if not isinstance(value, datetime):
        raise FeedbackValidationError(f"{name} must be a datetime, not {type(value).__name__}")
    if value.utcoffset() is None:
        raise FeedbackValidationError(f"{name} must be timezone-aware")
    return value


def check_bool(
    value: object,
    *,
    name: str,
    optional: bool = False,
    error: type[FeedbackValidationError | FeedbackConfigurationError] = FeedbackValidationError,
) -> bool | None:
    """Return ``value`` if it is a bool, or ``None`` when ``optional``.

    Raises:
        FeedbackValidationError: Otherwise.
    """
    if (value is None and optional) or isinstance(value, bool):
        return value
    raise error(f"{name} must be a bool, not {type(value).__name__}")


def coerce_open[V: OpenStringValue](value: object, kind: type[V]) -> V:
    """Return ``value`` as the open string value ``kind``.

    Raises:
        FeedbackValidationError: If ``value`` is not a non-empty, unpadded string.
    """
    return kind(value)  # pyrefly: ignore[bad-argument-type]


def check_instance[T](
    value: object,
    expected: type[T],
    *,
    name: str,
    optional: bool = False,
    error: type[FeedbackValidationError | FeedbackConfigurationError] = FeedbackValidationError,
) -> T | None:
    """Return ``value`` if it is an instance of ``expected`` (or ``None`` when ``optional``).

    Raises:
        FeedbackValidationError: Or ``error``, otherwise.
    """
    if value is None and optional:
        return None
    if not isinstance(value, expected):
        article = "an" if expected.__name__[0] in "AEIOU" else "a"
        raise error(f"{name} must be {article} {expected.__name__}, not {type(value).__name__}")
    return value


def check_collaborator[T](value: object, expected: type[T], *, name: str) -> T | None:
    """Return ``value`` if it is ``None`` or an ``expected``; for configuration objects.

    Raises:
        FeedbackConfigurationError: Otherwise.
    """
    return check_instance(
        value, expected, name=name, optional=True, error=FeedbackConfigurationError
    )


def check_sequence[T](values: Sequence[T], expected: type[T], *, name: str) -> tuple[T, ...]:
    """Snapshot a configuration sequence and validate each member."""
    if isinstance(values, str | bytes | bytearray) or not isinstance(values, Sequence):
        raise FeedbackConfigurationError(f"{name} must be a sequence")
    snapshot = tuple(values)
    for value in snapshot:
        if not isinstance(value, expected):
            raise FeedbackConfigurationError(
                f"{name} must contain {expected.__name__} objects, not {type(value).__name__}"
            )
    return snapshot
