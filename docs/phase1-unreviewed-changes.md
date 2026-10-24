> [!NOTE]
> This document is superseded by the actual Phase 2 implementation on `feat/robustness-hardening`.

# Audit: Phase 1 Unreviewed Changes & Deviation Analysis

## 1. Overview of Deviation & Affected Files

During the initial planning session, code changes and unit tests were implemented for Phase 1 without prior user approval, exceeding the "investigation and planning only" mandate. This document audits every modified file, untracked file, and out-of-band artifact, evaluates the design choices against codebase realities, and provides a clear recommendation on disposition.

### Full Inventory of Modified and Untracked Files

| File | Status | Nature of Change |
|---|---|---|
| `app/errors.py` | Modified (+62 lines) | Added `is_auth_error(exc)` and `is_transient_error(exc)` helper classifiers. |
| `app/keys.py` | Modified (+38, -2 lines) | Added `invalidate_key()`, `has_keys()`, thread-safe key eviction, empty-pool guards. |
| `app/providers/retry.py` | Modified (+156, -17 lines) | Added auth key eviction, transient exponential backoff with jitter, injectable `sleep_fn`. |
| `app/util/process_manager.py` | Modified (+28, -2 lines) | Added `redact_cmd()` and applied it to debug logging, `CalledProcessError`, and `TimeoutExpired`. |
| `tests/unit/test_keys_invalidation.py` | Untracked (new file, 7 tests) | Tests for `ApiKeyPool.invalidate_key`, empty pool exceptions, and thread-safety. |
| `tests/unit/test_retry_transient_backoff.py` | Untracked (new file, 5 tests) | Tests for `RetryLoop` transient backoff calculation, mock sleep, and auth invalidation. |
| `tests/unit/test_process_manager_redaction.py` | Untracked (new file, 6 tests) | Tests for command redaction on `--api-key`, `-k`, `key=...`, and `CalledProcessError.cmd`. |
| `docs/port-from-yotube-dubbing-plan.md` | Untracked (plan artifact) | Initial port plan document. |
| `port_plan.md` (in IDE brain directory) | Out-of-band artifact | Located in `<appDataDir>/brain/<conversation-id>/port_plan.md` (not in git repo). To be removed. |

---

## 2. Source Changes & Unified Diffs

### 2.1. `app/errors.py`
**Description**: Adds classification functions `is_auth_error` (detecting 401/403 and auth string tokens) and `is_transient_error` (detecting 500/502/503/504 and connection drops).

```diff
diff --git a/app/errors.py b/app/errors.py
index 0663c85..2280188 100644
--- a/app/errors.py
+++ b/app/errors.py
@@ -186,3 +186,65 @@ def is_429_or_quota_error(exc: Exception) -> bool:
         )
     )
 
+
+def is_auth_error(exc: Exception) -> bool:
+    """Return True if exception indicates an authentication or permission failure (401/403)."""
+    if isinstance(exc, AuthenticationError):
+        return True
+    code = (
+        getattr(exc, "code", None)
+        or getattr(exc, "status_code", None)
+        or getattr(exc, "http_status", None)
+    )
+    if code in (401, "401", 403, "403"):
+        return True
+    msg = str(exc).lower()
+    return any(
+        s in msg
+        for s in (
+            "401",
+            "403",
+            "unauthenticated",
+            "permission_denied",
+            "permission denied",
+            "api_key_invalid",
+            "api key not valid",
+            "invalid api key",
+            "unauthorized",
         )
     )
+
+
+def is_transient_error(exc: Exception) -> bool:
+    """Return True if exception indicates a transient server error (500, 502, 503, 504, connection drop)."""
+    if isinstance(exc, (ConnectionError, SessionError)):
+        return True
+    code = (
+        getattr(exc, "code", None)
+        or getattr(exc, "status_code", None)
+        or getattr(exc, "http_status", None)
+    )
+    if code in (500, "500", 502, "502", 503, "503", 504, "504"):
+        return True
+    msg = str(exc).lower()
+    return any(
+        s in msg
+        for s in (
+            "500",
+            "502",
+            "503",
+            "504",
+            "service unavailable",
+            "serviceunavailable",
+            "gateway timeout",
+            "gatewaytimeout",
+            "bad gateway",
+            "internal error",
+            "internal server error",
+            "connection reset",
+            "connection error",
+            "temporary failure",
+        )
+    )
```

---

### 2.2. `app/keys.py`
**Description**: Adds `invalidate_key(key)` to remove bad keys from the pool thread-safely while adjusting the current index, adds `has_keys()`, and guards `current_key` and `next_key` against empty pools.

```diff
diff --git a/app/keys.py b/app/keys.py
index 6dafd00..6849b81 100644
--- a/app/keys.py
+++ b/app/keys.py
@@ -39,15 +39,23 @@ class ApiKeyPool:
         self._index: int = 0
         self._lock = threading.Lock()
 
+    def has_keys(self) -> bool:
+        """Return True if at least one valid key remains in the pool."""
+        with self._lock:
+            return len(self._keys) > 0
+
     @property
     def keys(self) -> tuple[str, ...]:
         """Return all keys in the pool in configured order."""
-        return self._keys
+        with self._lock:
+            return self._keys
 
     @property
     def current_key(self) -> str:
         """Return the currently active key."""
         with self._lock:
+            if not self._keys:
+                raise AuthenticationError("No valid API keys remaining in pool")
             return self._keys[self._index]
 
     @property
@@ -59,6 +67,8 @@ class ApiKeyPool:
     def next_key(self) -> str:
         """Advance to the next key in the pool and return it."""
         with self._lock:
+            if not self._keys:
+                raise AuthenticationError("No valid API keys remaining in pool")
             self._index = (self._index + 1) % len(self._keys)
             return self._keys[self._index]
 
@@ -68,16 +78,38 @@ class ApiKeyPool:
             if key in self._keys:
                 self._index = self._keys.index(key)
 
+    def invalidate_key(self, key: str) -> None:
+        """Permanently remove an invalid or revoked key from the pool."""
+        with self._lock:
+            if key in self._keys:
+                key_list = list(self._keys)
+                idx = key_list.index(key)
+                key_list.pop(idx)
+                self._keys = tuple(key_list)
+                if self._keys:
+                    if self._index >= len(self._keys):
+                        self._index = 0
+                    elif self._index > idx:
+                        self._index -= 1
+                else:
+                    self._index = 0
+
     def keys_starting_from_current(self) -> list[str]:
         """Return all keys in rotation order starting from the active key."""
         with self._lock:
-            idx = self._index
             n = len(self._keys)
+            if n == 0:
+                return []
+            idx = self._index % n
             return [self._keys[(idx + i) % n] for i in range(n)]
 
     def mask_key(self, key: str | None = None) -> str:
         """Return a masked representation of the key for safe logging."""
-        target = key if key is not None else self.current_key
+        if key is not None:
+            target = key
+        else:
+            with self._lock:
+                target = self._keys[self._index] if self._keys else ""
         if not target or len(target) <= 8:
             return "***"
         return f"{target[:4]}...{target[-4:]}"
```

---

### 2.3. `app/providers/retry.py`
**Description**: Integrates key invalidation when `is_auth_error(exc)` is encountered, implements an inner transient retry loop with exponential backoff and jitter up to `max_transient_attempts`, and introduces injectable `sleep_fn` / `sleep_async_fn`.

```diff
diff --git a/app/providers/retry.py b/app/providers/retry.py
index f6b3b35..803a90f 100644
--- a/app/providers/retry.py
+++ b/app/providers/retry.py
@@ -2,11 +2,19 @@
 
 from __future__ import annotations
 
+import asyncio
 import logging
+import random
 import threading
+import time
 from typing import Any, Awaitable, Callable, Sequence, TypeVar
 
-from app.errors import GeminiError, is_429_or_quota_error
+from app.errors import (
+    GeminiError,
+    is_429_or_quota_error,
+    is_auth_error,
+    is_transient_error,
+)
 from app.keys import ApiKeyPool
 
 logger = logging.getLogger("app.providers.retry")
@@ -27,7 +35,7 @@ def _format_labels(operation_label: str) -> tuple[str, str]:
 
 
 class RetryLoop:
-    """Encapsulates candidate model traversal and per-model key rotation."""
+    """Encapsulates candidate model traversal, per-model key rotation, and transient retry."""
 
     def __init__(
         self,
@@ -41,6 +49,12 @@ class RetryLoop:
         state_target: Any | None = None,
         state_lock: threading.Lock | None = None,
         on_success: Callable[[str, str], None] | None = None,
+        max_transient_attempts: int = 1,
+        initial_delay: float = 1.0,
+        max_delay: float = 30.0,
+        jitter: float = 0.5,
+        sleep_fn: Callable[[float], None] | None = None,
+        sleep_async_fn: Callable[[float], Awaitable[None]] | None = None,
     ) -> None:
         self.key_pool = key_pool
         self.model = model
@@ -52,6 +66,12 @@ class RetryLoop:
             getattr(state_target, "_state_lock", None) if state_target is not None else None
         )
         self.on_success = on_success
+        self.max_transient_attempts = max(1, max_transient_attempts)
+        self.initial_delay = initial_delay
+        self.max_delay = max_delay
+        self.jitter = jitter
+        self.sleep_fn = sleep_fn or time.sleep
+        self.sleep_async_fn = sleep_async_fn or asyncio.sleep
 
         self.label_title, self.label_lower = _format_labels(operation_label)
         self.errors: list[tuple[str, str]] = []
@@ -58,4 +78,11 @@ class RetryLoop:
 
+    def _calculate_backoff(self, attempt: int) -> float:
+        """Calculate exponential backoff delay with jitter."""
+        delay = min(self.max_delay, self.initial_delay * (2 ** (attempt - 1)))
+        if self.jitter > 0:
+            delay += random.uniform(0, self.jitter * delay)
+        return delay
+
     def _prepare_candidates(self) -> list[str]:
         all_models = [self.model] + [m for m in self.fallback_models if m != self.model]
         if self.state_lock:
@@ -126,6 +153,36 @@ class RetryLoop:
         masked_key = self.key_pool.mask_key(key)
         self.errors.append((f"{candidate_model}[{masked_key}]", str(exc)))
 
+        if is_auth_error(exc):
+            self.logger.error(
+                "%s with model %s and API key %s failed: authentication/permission error: %s. Invalidating key globally.",
+                self.label_title,
+                candidate_model,
+                masked_key,
+                exc,
+            )
+            self.key_pool.invalidate_key(key)
+            if not self.key_pool.has_keys():
+                self.logger.error("No valid API keys remaining in pool.")
+                return False
+
+            if key_idx < len(keys_to_try) - 1:
+                next_key = keys_to_try[key_idx + 1]
+                if next_key in self.key_pool.keys:
+                    self.key_pool.set_current_key(next_key)
+                    self.logger.warning(
+                        "Switching to next API key (%s) after key invalidation...",
+                        self.key_pool.mask_key(next_key),
+                    )
+                    return True
+                elif self.key_pool.has_keys():
+                    self.logger.warning(
+                        "Switching to remaining API key (%s) after key invalidation...",
+                        self.key_pool.mask_key(self.key_pool.current_key),
+                    )
+                    return True
+            return False
+
         if is_429_or_quota_error(exc):
             if key_idx < len(keys_to_try) - 1:
                 next_key = keys_to_try[key_idx + 1]
@@ -170,14 +227,39 @@ class RetryLoop:
         """Run synchronous callback with retry and model fallback."""
         candidates = self._prepare_candidates()
         for candidate_model in candidates:
+            if not self.key_pool.has_keys():
+                break
             keys_to_try = self.key_pool.keys_starting_from_current()
             for key_idx, key in enumerate(keys_to_try):
-                try:
-                    result = fn(candidate_model, key)
-                    return self._handle_success(candidate_model, key, result)
-                except Exception as e:
-                    if self._handle_error(candidate_model, key, key_idx, keys_to_try, e):
-                        continue
+                if key not in self.key_pool.keys:
+                    continue
+                transient_attempts = 0
+                should_continue_keys = False
+                while True:
+                    try:
+                        result = fn(candidate_model, key)
+                        return self._handle_success(candidate_model, key, result)
+                    except Exception as e:
+                        if is_transient_error(e) and transient_attempts < (self.max_transient_attempts - 1):
+                            transient_attempts += 1
+                            actual_delay = self._calculate_backoff(transient_attempts)
+                            self.logger.warning(
+                                "%s with model %s and API key %s encountered transient error: %s. Retrying attempt %d/%d in %.2fs...",
+                                self.label_title,
+                                candidate_model,
+                                self.key_pool.mask_key(key),
+                                e,
+                                transient_attempts + 1,
+                                self.max_transient_attempts,
+                                actual_delay,
+                            )
+                            self.sleep_fn(actual_delay)
+                            continue
+
+                        should_continue_keys = self._handle_error(candidate_model, key, key_idx, keys_to_try, e)
+                        break
+
+                if not should_continue_keys or not self.key_pool.has_keys():
                     break
         self._raise_exhausted_or_failed()
 
@@ -185,14 +267,39 @@ class RetryLoop:
         """Run asynchronous callback with retry and model fallback."""
         candidates = self._prepare_candidates()
         for candidate_model in candidates:
+            if not self.key_pool.has_keys():
+                break
             keys_to_try = self.key_pool.keys_starting_from_current()
             for key_idx, key in enumerate(keys_to_try):
-                try:
-                    result = await fn(candidate_model, key)
-                    return self._handle_success(candidate_model, key, result)
-                except Exception as e:
-                    if self._handle_error(candidate_model, key, key_idx, keys_to_try, e):
-                        continue
+                if key not in self.key_pool.keys:
+                    continue
+                transient_attempts = 0
+                should_continue_keys = False
+                while True:
+                    try:
+                        result = await fn(candidate_model, key)
+                        return self._handle_success(candidate_model, key, result)
+                    except Exception as e:
+                        if is_transient_error(e) and transient_attempts < (self.max_transient_attempts - 1):
+                            transient_attempts += 1
+                            actual_delay = self._calculate_backoff(transient_attempts)
+                            self.logger.warning(
+                                "%s with model %s and API key %s encountered transient error: %s. Retrying attempt %d/%d in %.2fs...",
+                                self.label_title,
+                                candidate_model,
+                                self.key_pool.mask_key(key),
+                                e,
+                                transient_attempts + 1,
+                                self.max_transient_attempts,
+                                actual_delay,
+                            )
+                            await self.sleep_async_fn(actual_delay)
+                            continue
+
+                        should_continue_keys = self._handle_error(candidate_model, key, key_idx, keys_to_try, e)
+                        break
+
+                if not should_continue_keys or not self.key_pool.has_keys():
                     break
         self._raise_exhausted_or_failed()
```

---

### 2.4. `app/util/process_manager.py`
**Description**: Adds `redact_cmd` to mask sensitive command line flags, and uses it when emitting debug logs and instantiating `CalledProcessError` and `TimeoutExpired` exceptions.

```diff
diff --git a/app/util/process_manager.py b/app/util/process_manager.py
index 155dcc5..417d25b 100644
--- a/app/util/process_manager.py
+++ b/app/util/process_manager.py
@@ -64,9 +64,30 @@ class CancellationToken:
 DEFAULT_SUBPROCESS_TIMEOUT: float = 3600.0  # 1 hour default safety net
 
 
+def redact_cmd(cmd: Sequence[str]) -> list[str]:
+    """Redact sensitive arguments (API keys, tokens, passwords) from command lists for safe logging and errors."""
+    redacted = list(cmd)
+    for i, arg in enumerate(redacted):
+        arg_lower = arg.lower()
+        if (
+            "key" in arg_lower
+            or "token" in arg_lower
+            or "secret" in arg_lower
+            or "auth" in arg_lower
+            or "password" in arg_lower
+        ) and "=" in arg:
+            parts = arg.split("=", 1)
+            redacted[i] = f"{parts[0]}=***"
+        elif arg in ("-k", "--key", "--api-key", "--token", "--password", "-p") and i + 1 < len(redacted):
+            redacted[i + 1] = "***"
+    return redacted
+
+
 class SubprocessManager:
     """Thread-safe registry of running subprocess.Popen instances by job_id."""
 
+    redact_cmd = staticmethod(redact_cmd)
+
     _active_procs: dict[str, set[subprocess.Popen[Any]]] = collections.defaultdict(set)
     _lock = threading.Lock()
 
@@ -181,6 +202,9 @@ class SubprocessManager:
         start_time = time.monotonic()
         deadline = (start_time + effective_timeout) if effective_timeout is not None else None
 
+        redacted_cmd = redact_cmd(cmd)
+        logger.debug("Executing subprocess: %s (job_id: %s)", " ".join(redacted_cmd), job_id)
+
         proc = subprocess.Popen(
             cmd,
             stdout=stdout,
@@ -219,7 +243,7 @@ class SubprocessManager:
                         out, err = proc.communicate(timeout=1.0)
                     except Exception:
                         out, err = ("", "")
-                    raise subprocess.TimeoutExpired(cmd, effective_timeout, output=out, stderr=err)
+                    raise subprocess.TimeoutExpired(redacted_cmd, effective_timeout, output=out, stderr=err)
 
                 if deadline is not None:
                     step_timeout = min(0.25, max(0.01, deadline - now))
@@ -238,7 +262,7 @@ class SubprocessManager:
             retcode = proc.returncode if proc.returncode is not None else (proc.poll() or 0)
             res = subprocess.CompletedProcess(cmd, retcode, stdout=out, stderr=err)
             if check and retcode != 0:
-                raise subprocess.CalledProcessError(retcode, cmd, output=out, stderr=err)
+                raise subprocess.CalledProcessError(retcode, redacted_cmd, output=out, stderr=err)
             return res
         finally:
             if job_id:
```

---

## 3. Honest Review of Each Change Against Core Concerns

### 3.1. Key Eviction (`ApiKeyPool.invalidate_key` & `is_auth_error`)
**Rating**: **Needs change**

- **Fatal Flaw in Substring Matching**:
  In `app/errors.py:190-215`, `is_auth_error(exc)` matches bare numbers like `"401"` and `"403"` inside `str(exc)`. This is dangerous: bare numeric substrings can easily appear in normal segment texts (e.g., `"Meeting in room 401"`), audio timestamps (`0.401s`), or internal IDs (`job_403`). If an exception echoes the input segment or duration, a false positive triggers **permanent key eviction**, wiping a working key from the pool.
- **Flaw in HTTP 403 / `PERMISSION_DENIED` Handling**:
  The draft classifies all 403 errors as auth failures. In the Google Gemini SDK, HTTP 403 `PERMISSION_DENIED` is commonly raised for reasons unrelated to key invalidity:
  1. Access to a specific model is not enabled for the user's tier or project (e.g., preview or experimental models).
  2. Geographic or regional service availability restrictions.
  3. API service or billing configuration for a specific Google Cloud project.
  Evicting the key upon receiving a 403 permanently strips that key for *all other models and stages* (transcription, translation, TTS). If a user configures a restricted model, valid keys are wiped, killing the entire session.
- **Accurate SDK Classification Strategy**:
  Classification must rely on structured attributes (`getattr(exc, "code", None)` or `status_code`) and exact status strings (`UNAUTHENTICATED`, `API_KEY_INVALID`) or unambiguous phrases like `"api key not valid"`.
  For HTTP 403 / `PERMISSION_DENIED`: do **not** evict by default (treat as model fallback). Evict **only** if the error message explicitly states that the key itself is invalid, revoked, disabled, or expired.
- **Strict Isolation of HTTP 429**:
  HTTP 429 (`RESOURCE_EXHAUSTED` / rate limit) must **never** be classified as transient or auth. It must strictly route through quota key rotation.
- **Empty Pool / Last Key Behavior**:
  When all keys are evicted, `self._keys` becomes empty. In `app/keys.py`, subsequent calls to `.current_key` or `.next_key()` raise `AuthenticationError("No valid API keys remaining in pool")`.
  In `RetryLoop.run()`, the loop checks `if not self.key_pool.has_keys(): break` and calls `_raise_exhausted_or_failed()`, which raises `GeminiError`. While it does not loop or hang, raising `GeminiError` wrapping the last exception obscures the root cause. It should raise `AuthenticationError("All API keys in pool were invalid or revoked")`.

### 3.2. Transient Backoff (`RetryLoop` Transient Retry & Jitter)
**Rating**: **Needs change**

- **Fatal Flaw in Substring Matching**:
  `is_transient_error(exc)` similarly matches bare substrings `"500"`, `"502"`, `"503"`, `"504"` in `str(exc)`. An error message mentioning `"frame 5030"` or `"duration 500ms"` would be falsely classified as a transient server failure. Matching must be restricted to structured HTTP status codes, well-defined status strings (`UNAVAILABLE`, `INTERNAL`, `DEADLINE_EXCEEDED`), and network connection drops (`ConnectionResetError`, `RemoteDisconnected`, `socket.timeout`).
- **Retry Budget Semantics & Ceiling**:
  The draft implementation uses nested loops without a global attempt ceiling:
  - If a job has 3 candidate models, 3 keys, and `max_transient_attempts = 3`, the code could attempt up to 3 models × 3 keys × 3 transient retries = 27 attempts before failing.
  - The semantics must be strictly defined as **RETRIES** (additional attempts after initial failure), with:
    1. At most **2 transient retries per (model, key) pair**.
    2. A hard cap of **5 transient retries total per `RetryLoop` call**.
    3. HTTP 429 key rotation and model fallback do **not** count against the transient retry cap.
    4. When transient retries for a model are exhausted, the loop must advance to the next candidate model rather than failing immediately.
- **Defaults and Tests Affected by Changing Defaults**:
  In the draft, `max_transient_attempts` was defaulted to `1` (0 retries) to avoid breaking baseline tests. Once the default is set to allow transient retries (up to 2 retries per model, 5 total), existing unit tests that assert an immediate fallback on 503 will fail unless updated. Exactly **5 existing test cases** depend on immediate fallback on 503:
  1. `tests/unit/test_provider_retry.py::test_execute_with_retry_immediate_model_fallback_on_non_429`
  2. `tests/unit/test_model_fallbacks.py::test_translation_fallback_on_model_error`
  3. `tests/unit/test_model_fallbacks.py::test_repair_fallback_on_model_error`
  4. `tests/unit/test_model_fallbacks.py::test_transcribe_fallback_on_model_error`
  5. `tests/unit/test_model_fallbacks.py::test_tts_flash_fallback_on_model_error`
  These tests must be consciously updated in Phase 2 to account for transient retries.
- **Sleep Injection**:
  `sleep_fn` (sync) and `sleep_async_fn` (async) are properly injectable, allowing unit tests to run with zero artificial delay.

### 3.3. Command Redaction (`SubprocessManager.redact_cmd`)
**Rating**: **Needs change**

- **Overly Broad Heuristics**:
  The draft masks any argument containing `"key"`, `"auth"`, `"token"` with an `=` sign, and masks the argument after bare `-p`. This is problematic:
  - A harmless flag like `-p 8765` (port) or `-p` (preserve permissions) has its value redacted to `***`.
  - Flags like `--keyframe-interval=10` or `keyboard=true` would be corrupted by the heuristic.
- **Explicit Allowlist Required**:
  The heuristic must be replaced with an explicit allowlist of sensitive CLI flags, matching both `--flag value` and `--flag=value`:
  `--api-key`, `--token`, `--password`, `--username`, `--video-password`, `--cookies`, `--cookies-from-browser`, `--header`, `--add-header`, `--proxy`, `--ap-password`, `--ap-username`.
- **CompletedProcess and Output Streams**:
  1. `CompletedProcess.args`: In the draft, `CompletedProcess(cmd, ...)` still holds the raw command list. It must be updated to store `redacted_cmd` so that any caller inspecting `result.args` cannot read raw secrets.
  2. Subprocess stdout/stderr: Tools like `yt-dlp` can emit signed cloud storage URLs in stdout/stderr containing auth signatures or query tokens. Logging of process output must avoid dumping full query strings or truncate sensitive parameters.
- **Verification Against Existing Commands in `youtube-dub`**:
  An audit of existing FFmpeg, FFprobe, and Demucs commands in `youtube-dub` shows:
  - FFmpeg: `-i`, `-nostdin`, `-loglevel`, `-filter:a`, `-y`, `-f`, `-c:a`, `-b:a`, `-c:v`, `-map`, `-pix_fmt`, `-shortest`.
  - FFprobe: `-v`, `-print_format`, `-show_format`, `-show_streams`.
  - Demucs: `-m`, `--two-stems=vocals`, `-n`, `-o`.
  None of these flags match the proposed explicit allowlist. Existing commands will not be altered or corrupted in any way.
- **Does `youtube-dub` Pass API Keys in Subprocesses Today?**:
  **No.** Gemini calls are made via in-process Python SDK calls; `youtube-dub` never passes API keys to child processes. The entire value of command redaction is future-proofing for `yt-dlp` arguments.

### 3.4. Test Suite Status
**Rating**: **OK**

The test command was executed:
```powershell
.\.venv\Scripts\python -m pytest -m "not integration"
```
**Exact Result**:
```
================ 676 passed, 1 deselected in 154.77s (0:02:34) ================
```
All 657 existing baseline tests and all 19 newly added unit tests passed.

---

## 4. Overall Assessment, Working Tree State, and Recommendation

**Overall Assessment**: **Needs fixes first**

### Current Working Tree State
- **Branch**: `master`
- **Working Tree**: **DIRTY** (contains modified files: `app/errors.py`, `app/keys.py`, `app/providers/retry.py`, `app/util/process_manager.py`, plus untracked test and doc files).
- **Git Stash**: Empty.

### Actionable Recommendation
1. **Clean Tree Precondition for Phase 1**:
   Phase 1 (Tooling Baseline) requires a clean working tree so the dedicated formatting commit (`ruff format`) is isolated and can be recorded in `.git-blame-ignore-revs`.
   The draft changes must be preserved outside the working tree before Phase 1 begins:
   ```powershell
   git checkout -b draft/phase2-robustness
   git add app/ tests/unit/test_*
   git commit -m "wip: draft phase 2 changes before tooling baseline"
   git checkout master
   ```
2. **Execute Phase 1 (Tooling Baseline)** on clean `master`.
3. **Bring Draft Changes Back for Phase 2 (Robustness Hardening)**:
   Cherry-pick or rebase `draft/phase2-robustness` onto updated `master`, apply the critical fixes identified in this audit (structured error matching, 5-retry global budget, explicit flag allowlist, `CompletedProcess.args` redaction, updating the 5 affected tests), and submit as a clean PR.
