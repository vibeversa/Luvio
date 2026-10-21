"""Unit tests for structured failure metadata on AppError subclasses."""

from __future__ import annotations

import re

import app.errors as errors_module
from app.errors import (
    AppError,
    ApplicationError,
    UrlValidationError,
    to_failure_dict,
)

SNAKE_CASE_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")


def test_every_concrete_app_error_subclass_has_structured_metadata() -> None:
    """Assert every concrete AppError subclass defines consistent machine-readable failure metadata."""
    discovered: list[type[ApplicationError]] = []

    for name, obj in errors_module.__dict__.items():
        if isinstance(obj, type) and issubclass(obj, ApplicationError):
            if obj not in (ApplicationError, AppError):
                discovered.append(obj)

    assert len(discovered) >= 20, f"Expected at least 20 error subclasses, found {len(discovered)}"

    for cls in discovered:
        # 1. code must be non-empty string and snake_case
        assert isinstance(cls.code, str) and len(cls.code) > 0, f"{cls.__name__}.code is not a non-empty string"
        assert SNAKE_CASE_PATTERN.match(cls.code), f"{cls.__name__}.code {cls.code!r} does not match snake_case"

        # 2. retryable must be a bool
        assert isinstance(cls.retryable, bool), f"{cls.__name__}.retryable is not a bool"

        # 3. suggested_actions must be a tuple with snake_case strings
        assert isinstance(cls.suggested_actions, tuple), f"{cls.__name__}.suggested_actions is not a tuple"
        for action in cls.suggested_actions:
            assert isinstance(action, str) and len(action) > 0, f"{cls.__name__} has non-string or empty action"
            assert SNAKE_CASE_PATTERN.match(action), f"{cls.__name__} action {action!r} does not match snake_case"


def test_to_failure_dict_with_app_error() -> None:
    """to_failure_dict returns all four keys with correct types for an AppError."""
    exc = UrlValidationError("Invalid URL format")
    failure = to_failure_dict(exc)

    assert isinstance(failure, dict)
    assert set(failure.keys()) == {"code", "retryable", "suggested_actions", "message"}
    assert failure["code"] == "url_validation_failed"
    assert failure["retryable"] is False
    assert isinstance(failure["suggested_actions"], tuple)
    assert failure["suggested_actions"] == ("verify_url", "check_url_format")
    assert failure["message"] == str(exc)


def test_to_failure_dict_with_generic_exception() -> None:
    """to_failure_dict returns unknown_* defaults for non-AppError exceptions."""
    exc = RuntimeError("boom")
    failure = to_failure_dict(exc)

    assert isinstance(failure, dict)
    assert set(failure.keys()) == {"code", "retryable", "suggested_actions", "message"}
    assert failure["code"] == "unknown_error"
    assert failure["retryable"] is False
    assert failure["suggested_actions"] == ()
    assert failure["message"] == "boom"
