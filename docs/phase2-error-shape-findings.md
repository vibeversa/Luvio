# Phase 2 Investigation: Google GenAI SDK Error Shapes & Exception Hierarchy

## 1. Google GenAI SDK Error Structure (`google/genai/errors.py`)

In the installed `google-genai` SDK (`.venv/Lib/site-packages/google/genai/errors.py`), HTTP error handling is implemented in `APIError.raise_for_response()` and `APIError.raise_error()`:
- 4xx status codes raise `ClientError(APIError)`.
- 5xx status codes raise `ServerError(APIError)`.
- Other status codes raise `APIError(Exception)`.

Every `APIError` instance exposes the following attributes extracted from the HTTP response JSON:
- `code: int` – The HTTP status code (`exc.code`), e.g., `400`, `401`, `403`, `429`, `500`, `503`.
- `status: Optional[str]` – The status string extracted from `response_json.get('status')` or `response_json.get('error', {}).get('status')`, e.g., `"INVALID_ARGUMENT"`, `"UNAUTHENTICATED"`, `"PERMISSION_DENIED"`, `"RESOURCE_EXHAUSTED"`, `"UNAVAILABLE"`, `"INTERNAL"`.
- `message: Optional[str]` – The human-readable message from `response_json['message']` or `response_json['error']['message']`.
- `details: Any` – The raw parsed JSON body (or `response_json['error']`). When Google returns structured errors, `details` contains an array under `details['error']['details']` or `details['details']` containing `ErrorInfo` objects such as:
  ```json
  {
    "@type": "type.googleapis.com/google.rpc.ErrorInfo",
    "reason": "API_KEY_INVALID",
    "domain": "googleapis.com"
  }
  ```
- `str(exc)` formats as: `f"{self.code} {self.status}. {self.details}"`.

## 2. How Errors Reach `RetryLoop`

All provider API callers in `youtube-dub` route through `execute_with_retry` / `execute_with_retry_async`:
1. `app/translation/providers/gemini_flash.py`: `_call()` calls `execute_with_retry()` wrapping `client.models.generate_content(...)`.
2. `app/translation/providers/gemini_flash_lite.py`: `_call()` calls `execute_with_retry()` wrapping `client.models.generate_content(...)`.
3. `app/tts/providers/gemini_flash_tts.py`: `_call()` calls `execute_with_retry()` wrapping `client.models.generate_content(...)`.
4. `app/tts/providers/gemini_live.py`: `_call()` calls `execute_with_retry_async()` wrapping `client.aio.live.connect(...)`.
5. `app/transcription/providers/gemini_transcribe.py`: `_call_api()` calls `execute_with_retry()` wrapping `client.files.upload(...)` and `client.models.generate_content(...)`.

**Critical Finding**: In all 5 providers, the SDK calls are executed directly inside the closure without an inner `try/except` block. Thus, **raw SDK exceptions (`ClientError`, `ServerError`, `APIError`, and transport errors)** reach `RetryLoop` directly. The only `GeminiError` raised inside the closures is when an HTTP 200 response contains an empty payload (e.g. `GeminiError("Translation returned empty response")`).

## 3. Application Exception Hierarchy (`app/errors.py`)

- `ApplicationError(Exception)`: Root of the application error tree with `self.code` (e.g. `"APPLICATION_ERROR"`).
- `GeminiError(ApplicationError)`: Base class for Gemini-related errors (code `"GEMINI_ERROR"`).
- `AuthenticationError(GeminiError)`: Subclass of `GeminiError`. Currently only instantiated when explicitly created; raising it for empty key pool directly communicates permanent authentication exhaustion.
- `SessionError(GeminiError)`: Subclass of `GeminiError` raised in live streaming sessions on unexpected disconnects.
- `InvalidAudioError(ApplicationError)`: Subclass of `ApplicationError` directly (NOT a `GeminiError`).
- **Grep Audit for Catches**: There are no `except GeminiError:` catches in the pipeline or runner. Errors bubble up to `app/cli.py` and `app/studio/server.py` where `except ApplicationError as err` handles them and produces clean CLI error exit codes or HTTP 4xx/5xx responses.

## 4. Confirmed Transport Exception Types

From `google/genai/_api_client.py:BaseApiClient._request_once` and `_async_request_once`:
- When using API keys (`vertexai=False`), the SDK uses `httpx.Client.send()` (sync) and `httpx.AsyncClient.request()` (async).
- Direct transport exceptions raised by `httpx` during network drops, DNS failures, or timeouts include:
  - `httpx.TransportError` (base class for network errors)
  - `httpx.ConnectError`, `httpx.ConnectTimeout`
  - `httpx.ReadTimeout`, `httpx.WriteTimeout`, `httpx.PoolTimeout`
  - `httpx.NetworkError`
  - Python built-in `ConnectionError` (`ConnectionResetError`, `ConnectionRefusedError`), `TimeoutError`
- For Gemini Live websockets (`app/tts/providers/gemini_live.py`), `SessionError` represents abrupt websocket transport drops and should be treated as transient.

## 5. Invalid Key vs Permission Denied Status Codes

- **Confirmed Offline**:
  - `google.genai.errors.APIError` preserves status codes and server-provided detail dictionaries.
  - HTTP 401 with status `UNAUTHENTICATED` is a standard auth failure (unauthenticated caller, expired token, or invalid credential).
  - HTTP 400 with status `INVALID_ARGUMENT` occurs for invalid query params as well as `API_KEY_INVALID` ("API key not valid. Please pass a valid API key.").
  - HTTP 403 with status `PERMISSION_DENIED` is returned for model access tier restrictions, region blocking, or leaked API keys ("Your API key was reported as leaked").
- **Classification Rules Derived**:
  - `400` alone must never evict. It evicts ONLY if the structured reason is `API_KEY_INVALID` or message contains explicit invalid key phrases.
  - `401` / `UNAUTHENTICATED` always evicts.
  - `403` / `PERMISSION_DENIED` must NOT evict by default. It evicts only if the message explicitly indicates the key is revoked, disabled, or leaked.
  - `429` / `RESOURCE_EXHAUSTED` must NEVER evict.

## 6. Overlap with `is_429_or_quota_error`

Existing `is_429_or_quota_error(exc)` in `app/errors.py` identifies 429 via `RateLimitError`, `QuotaExceededError`, `code in (429, "429")`, or strings `"429"`, `"resource_exhausted"`, `"quota exceeded"`.
To guarantee mutual exclusivity:
- `is_invalid_key_error(exc)` and `is_transient_error(exc)` will explicitly check `if is_429_or_quota_error(exc): return False` as their very first guard.
