import httpx
from google.genai.errors import ClientError, ServerError

from app.errors import (
    AuthenticationError,
    SessionError,
    is_invalid_key_error,
    is_transient_error,
)


class DummyError(Exception):
    def __init__(self, message: str, code: int | None = None, status: str | None = None, details: dict | None = None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status
        self.details = details or {}


def test_invalid_key_400_with_reason():
    details = {
        "error": {
            "code": 400,
            "message": "API key not valid. Please pass a valid API key.",
            "status": "INVALID_ARGUMENT",
            "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "API_KEY_INVALID"}],
        }
    }
    err = ClientError(400, details)
    assert is_invalid_key_error(err) is True
    assert is_transient_error(err) is False


def test_plain_400_not_invalid_key():
    details = {
        "error": {
            "code": 400,
            "message": "Invalid argument: temperature must be between 0.0 and 2.0",
            "status": "INVALID_ARGUMENT",
        }
    }
    err = ClientError(400, details)
    assert is_invalid_key_error(err) is False
    assert is_transient_error(err) is False


def test_401_unauthenticated_evicts():
    details = {
        "error": {
            "code": 401,
            "message": "Request had invalid authentication credentials.",
            "status": "UNAUTHENTICATED",
        }
    }
    err = ClientError(401, details)
    assert is_invalid_key_error(err) is True
    assert is_transient_error(err) is False

    auth_err = AuthenticationError("Invalid API key")
    assert is_invalid_key_error(auth_err) is True
    assert is_transient_error(auth_err) is False


def test_403_permission_denied_default_no_eviction():
    details = {
        "error": {
            "code": 403,
            "message": "User location is not supported for the requested model tier.",
            "status": "PERMISSION_DENIED",
        }
    }
    err = ClientError(403, details)
    assert is_invalid_key_error(err) is False
    assert is_transient_error(err) is False


def test_403_permission_denied_leaked_key_evicts():
    details = {
        "error": {
            "code": 403,
            "message": "Your API key was reported as leaked. Please use another API key.",
            "status": "PERMISSION_DENIED",
        }
    }
    err = ClientError(403, details)
    assert is_invalid_key_error(err) is True
    assert is_transient_error(err) is False


def test_429_never_invalid_key_nor_transient():
    details = {"error": {"code": 429, "message": "Resource exhausted", "status": "RESOURCE_EXHAUSTED"}}
    err = ClientError(429, details)
    assert is_invalid_key_error(err) is False
    assert is_transient_error(err) is False


def test_false_positive_messages_not_classified():
    # Errors that merely contain substrings like "401", "403", "500", "503" in unrelated text
    err1 = ValueError("Segment 401 processing failed with timeout 500ms")
    err2 = RuntimeError("Audio frame 5030 failed validation; buffer contains 403 bytes")
    err3 = Exception("Processing job 500 failed at timestamp 0.401s")

    for err in (err1, err2, err3):
        assert is_invalid_key_error(err) is False
        assert is_transient_error(err) is False


def test_transient_http_server_errors():
    for code, status in [(500, "INTERNAL"), (502, "BAD_GATEWAY"), (503, "UNAVAILABLE"), (504, "DEADLINE_EXCEEDED")]:
        details = {"error": {"code": code, "message": f"Server error {code}", "status": status}}
        err = ServerError(code, details)
        assert is_transient_error(err) is True
        assert is_invalid_key_error(err) is False


def test_transient_transport_and_network_errors():
    req = httpx.Request("POST", "https://example.com")
    assert is_transient_error(httpx.ConnectError("Connection failed", request=req)) is True
    assert is_transient_error(httpx.ReadTimeout("Read timed out", request=req)) is True
    assert is_transient_error(ConnectionResetError("Connection reset by peer")) is True
    assert is_transient_error(TimeoutError("Operation timed out")) is True
    assert is_transient_error(SessionError("Live session aborted")) is True
