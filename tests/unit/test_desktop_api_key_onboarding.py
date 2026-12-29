"""Unit tests for Desktop first-launch onboarding and Google API key settings."""

from __future__ import annotations

import json
import os
import stat
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app import config as app_config
from app import desktop as app_desktop
from app.errors import ConfigurationError
from app.studio.application import StudioApplication, StudioJobRequest
from app.studio.server import create_server
from app.util import paths as runtime_paths


class TestDeferredApiKeyConfig:
    def test_load_config_default_still_requires_api_key(self) -> None:
        with pytest.raises(ConfigurationError, match="GOOGLE_API_KEY is required"):
            app_config.load_config({})

    def test_load_config_deferred_allows_missing_key_without_placeholder(self) -> None:
        cfg = app_config.load_config({}, require_api_key=False)
        assert cfg.google_api_key == ""
        assert cfg.google_api_keys == ()

    @pytest.mark.parametrize("bad_key", ["", "   ", "has space", "line\nbreak", "bad=key", 'bad"key', "bad'key"])
    def test_validate_google_api_key_rejects_invalid_and_redacts(self, bad_key: str) -> None:
        with pytest.raises(ConfigurationError) as exc_info:
            app_config.validate_google_api_key(bad_key)
        if bad_key.strip():
            assert bad_key not in str(exc_info.value)

    def test_validate_google_api_key_strips_outer_whitespace(self) -> None:
        assert app_config.validate_google_api_key("  synthetic-test-key-123  ") == "synthetic-test-key-123"

    def test_validate_google_api_key_length_bounds_and_redaction(self) -> None:
        max_len = app_config.MAX_GOOGLE_API_KEY_LENGTH
        at_limit = "A" * max_len
        assert app_config.validate_google_api_key(at_limit) == at_limit

        over_limit = "B" * (max_len + 1)
        with pytest.raises(ConfigurationError, match=str(max_len)) as exc_info:
            app_config.validate_google_api_key(over_limit)
        assert over_limit not in str(exc_info.value)

    def test_validate_google_api_key_rejects_control_characters_and_redacts(self) -> None:
        bad = "synthetic\x00secret\x7fkey"
        with pytest.raises(ConfigurationError, match="whitespace or control") as exc_info:
            app_config.validate_google_api_key(bad)
        assert bad not in str(exc_info.value)

    def test_load_dotenv_reads_frozen_path_and_preserves_env_precedence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        frozen_env = tmp_path / "cfg" / ".env"
        frozen_env.parent.mkdir(parents=True)
        frozen_env.write_text("GOOGLE_API_KEY=from-frozen-file\nDUB_LOG_LEVEL=DEBUG\n", encoding="utf-8")

        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
        monkeypatch.setenv("DUB_LOG_LEVEL", "ERROR")
        with (
            patch.object(runtime_paths, "is_frozen", return_value=True),
            patch.object(runtime_paths, "get_default_env_path", return_value=frozen_env),
        ):
            app_config._load_dotenv()

        assert os.environ["GOOGLE_API_KEY"] == "from-frozen-file"
        assert os.environ["DUB_LOG_LEVEL"] == "ERROR"  # OS env wins

    def test_update_env_file_creates_dir_preserves_entries_and_sets_posix_mode(self, tmp_path: Path) -> None:
        env_path = tmp_path / "new-dir" / ".env"
        written = app_config.update_env_file({"GOOGLE_API_KEY": "synthetic-first"}, path=env_path)
        assert written == env_path
        assert env_path.exists()
        if os.name != "nt":
            mode = stat.S_IMODE(env_path.stat().st_mode)
            assert mode == 0o600

        # Add an unrelated comment & key, then replace GOOGLE_API_KEY
        env_path.write_text(
            "# keep me\nUNRELATED_KEY=hello\nGOOGLE_API_KEY=synthetic-first\n",
            encoding="utf-8",
        )
        app_config.update_env_file({"GOOGLE_API_KEY": "synthetic-second"}, path=env_path)
        text = env_path.read_text(encoding="utf-8")
        assert "# keep me" in text
        assert "UNRELATED_KEY=hello" in text
        assert "GOOGLE_API_KEY=synthetic-second" in text
        assert "synthetic-first" not in text

    def test_failed_atomic_write_preserves_existing_env_file(self, tmp_path: Path) -> None:
        env_path = tmp_path / ".env"
        env_path.write_text("GOOGLE_API_KEY=original-key\n", encoding="utf-8")
        with patch("os.replace", side_effect=OSError("disk full")):
            with pytest.raises(OSError, match="disk full"):
                app_config.update_env_file({"GOOGLE_API_KEY": "new-key"}, path=env_path)
        assert env_path.read_text(encoding="utf-8") == "GOOGLE_API_KEY=original-key\n"


class TestStudioApiKeyLifecycle:
    def test_application_starts_without_key_blocks_jobs_and_activates_after_save(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        frozen_env = tmp_path / "user-config" / ".env"
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
        monkeypatch.delenv("GOOGLE_API_KEYS", raising=False)

        with (
            patch.object(runtime_paths, "is_frozen", return_value=True),
            patch.object(runtime_paths, "get_default_env_path", return_value=frozen_env),
        ):
            app = StudioApplication(base_dir=tmp_path / "jobs", require_api_key=False)
            try:
                status = app.get_api_key_status()
                assert status["configured"] is False
                assert status["key_count"] == 0
                assert "synthetic" not in json.dumps(app.get_settings())

                # Updating unrelated settings still works without an API key
                app.update_settings({"log_level": "WARNING"})
                assert app.config.log_level == "WARNING"

                # Creating a job without a key fails with actionable guidance
                dummy_video = tmp_path / "in.mp4"
                dummy_video.write_bytes(b"mp4")
                with patch("app.studio.application.find_ffmpeg", return_value=Path("/usr/bin/ffmpeg")):
                    with pytest.raises(ConfigurationError, match="Open Settings"):
                        app.start_job(StudioJobRequest(input_path=dummy_video))

                # Save a synthetic key -> immediately active, never echoed
                saved = app.set_google_api_key("synthetic-live-key-999")
                assert saved["saved"] is True
                assert saved["requires_restart"] is False
                assert saved["api_key"]["configured"] is True
                assert app.config.google_api_keys == ("synthetic-live-key-999",)
                assert "synthetic-live-key-999" not in json.dumps(saved)
                assert "synthetic-live-key-999" not in json.dumps(app.get_settings())
                assert "GOOGLE_API_KEY=synthetic-live-key-999" in frozen_env.read_text(encoding="utf-8")
            finally:
                app.close()

    def test_set_google_api_key_validates_before_writing_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        frozen_env = tmp_path / "cfg" / ".env"
        frozen_env.parent.mkdir(parents=True)
        frozen_env.write_text("DUB_LOG_LEVEL=INFO\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
        monkeypatch.delenv("GOOGLE_API_KEYS", raising=False)
        monkeypatch.delenv("DUB_MAX_DURATION", raising=False)

        with (
            patch.object(runtime_paths, "is_frozen", return_value=True),
            patch.object(runtime_paths, "get_default_env_path", return_value=frozen_env),
        ):
            app = StudioApplication(base_dir=tmp_path / "jobs", require_api_key=False)
            try:
                monkeypatch.setenv("DUB_MAX_DURATION", "not-an-integer")
                with pytest.raises(ConfigurationError, match="DUB_MAX_DURATION"):
                    app.set_google_api_key("synthetic-should-not-persist")
                assert "synthetic-should-not-persist" not in frozen_env.read_text(encoding="utf-8")
                assert app.config.google_api_keys == ()
                assert "GOOGLE_API_KEY" not in os.environ
            finally:
                app.close()

    def test_set_google_api_key_persistence_failure_leaves_memory_and_env_unchanged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        frozen_env = tmp_path / "cfg" / ".env"
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("GOOGLE_API_KEY", "synthetic-old-key")
        monkeypatch.delenv("GOOGLE_API_KEYS", raising=False)

        with (
            patch.object(runtime_paths, "is_frozen", return_value=True),
            patch.object(runtime_paths, "get_default_env_path", return_value=frozen_env),
        ):
            app = StudioApplication(base_dir=tmp_path / "jobs", require_api_key=False)
            try:
                with patch("app.config.update_env_file", side_effect=OSError("disk full")):
                    with pytest.raises(OSError, match="disk full"):
                        app.set_google_api_key("synthetic-new-key")
                assert app.config.google_api_key == "synthetic-old-key"
                assert app.config.google_api_keys == ("synthetic-old-key",)
                assert os.environ["GOOGLE_API_KEY"] == "synthetic-old-key"
            finally:
                app.close()

    def test_multikey_pool_precedence_and_status_without_leaking_secrets(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        frozen_env = tmp_path / "cfg" / ".env"
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("GOOGLE_API_KEYS", "synthetic-pool-1,synthetic-pool-2")
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

        with (
            patch.object(runtime_paths, "is_frozen", return_value=True),
            patch.object(runtime_paths, "get_default_env_path", return_value=frozen_env),
        ):
            app = StudioApplication(base_dir=tmp_path / "jobs", require_api_key=False)
            try:
                before = app.get_api_key_status()
                assert before["configured"] is True
                assert before["pool_active"] is True
                assert before["key_count"] == 2

                saved = app.set_google_api_key("synthetic-single-3")
                # Existing GOOGLE_API_KEYS precedence is preserved.
                assert app.config.google_api_key == "synthetic-pool-1"
                assert app.config.google_api_keys == (
                    "synthetic-pool-1",
                    "synthetic-pool-2",
                    "synthetic-single-3",
                )
                assert saved["api_key"]["pool_active"] is True
                assert saved["api_key"]["key_count"] == 3
                serialized = json.dumps(saved)
                for secret in ("synthetic-pool-1", "synthetic-pool-2", "synthetic-single-3"):
                    assert secret not in serialized
            finally:
                app.close()

    def test_concurrent_config_and_api_key_updates_stay_consistent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import threading

        frozen_env = tmp_path / "cfg" / ".env"
        frozen_env.parent.mkdir(parents=True)
        frozen_env.write_text("# keep comment\nUNRELATED_FLAG=yes\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
        monkeypatch.delenv("GOOGLE_API_KEYS", raising=False)
        monkeypatch.delenv("DUB_LOG_LEVEL", raising=False)

        with (
            patch.object(runtime_paths, "is_frozen", return_value=True),
            patch.object(runtime_paths, "get_default_env_path", return_value=frozen_env),
        ):
            app = StudioApplication(base_dir=tmp_path / "jobs", require_api_key=False)
            errors: list[Exception] = []
            try:

                def _update_key(i: int) -> None:
                    try:
                        app.set_google_api_key(f"synthetic-concurrent-key-{i}")
                    except Exception as exc:  # pragma: no cover
                        errors.append(exc)

                def _update_level(i: int) -> None:
                    level = "DEBUG" if i % 2 == 0 else "INFO"
                    try:
                        app.update_settings({"log_level": level})
                    except Exception as exc:  # pragma: no cover
                        errors.append(exc)

                threads = [
                    threading.Thread(target=_update_key if i % 2 == 0 else _update_level, args=(i,))
                    for i in range(12)
                ]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=10)

                assert not errors
                assert app.config.google_api_key == os.environ["GOOGLE_API_KEY"]
                assert app.config.log_level == os.environ["DUB_LOG_LEVEL"]
                env_text = frozen_env.read_text(encoding="utf-8")
                assert "# keep comment" in env_text
                assert "UNRELATED_FLAG=yes" in env_text
                assert f"GOOGLE_API_KEY={app.config.google_api_key}" in env_text
                assert f"DUB_LOG_LEVEL={app.config.log_level}" in env_text
            finally:
                app.close()

    def test_existing_job_key_pool_snapshot_isolated_from_key_update(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.keys import ApiKeyPool

        frozen_env = tmp_path / "cfg" / ".env"
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("GOOGLE_API_KEY", "synthetic-initial-job-key")
        monkeypatch.delenv("GOOGLE_API_KEYS", raising=False)

        with (
            patch.object(runtime_paths, "is_frozen", return_value=True),
            patch.object(runtime_paths, "get_default_env_path", return_value=frozen_env),
        ):
            app = StudioApplication(base_dir=tmp_path / "jobs", require_api_key=False)
            try:
                job_pool = ApiKeyPool(app.config.google_api_keys)
                app.set_google_api_key("synthetic-updated-job-key")
                assert job_pool.keys == ("synthetic-initial-job-key",)
                assert app.config.google_api_keys == ("synthetic-updated-job-key",)
            finally:
                app.close()

    def test_http_api_key_endpoints_security_and_validation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        frozen_env = tmp_path / "cfg" / ".env"
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
        monkeypatch.delenv("GOOGLE_API_KEYS", raising=False)

        with (
            patch.object(runtime_paths, "is_frozen", return_value=True),
            patch.object(runtime_paths, "get_default_env_path", return_value=frozen_env),
        ):
            app = StudioApplication(base_dir=tmp_path / "jobs", require_api_key=False)
            server = create_server(app, host="127.0.0.1", port=0)
            port = server.server_address[1]
            import threading

            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                # GET status never includes secret
                with urllib.request.urlopen(f"{base}/api/config/api-key", timeout=5) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                assert resp.status == 200
                assert body["api_key"]["configured"] is False

                # Reject unsupported field names
                req = urllib.request.Request(
                    f"{base}/api/config/api-key",
                    data=json.dumps({"api_key": "synthetic-key", "extra": "nope"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with pytest.raises(urllib.error.HTTPError) as exc_info:
                    urllib.request.urlopen(req, timeout=5)
                assert exc_info.value.code == 400

                # Reject invalid key without echoing it
                bad_secret = "bad=synthetic-secret-value"
                req_bad = urllib.request.Request(
                    f"{base}/api/config/api-key",
                    data=json.dumps({"api_key": bad_secret}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with pytest.raises(urllib.error.HTTPError) as exc_info:
                    urllib.request.urlopen(req_bad, timeout=5)
                err_body = exc_info.value.read().decode("utf-8")
                assert exc_info.value.code == 400
                assert bad_secret not in err_body

                # Valid save returns configured=true and redacts key
                good_secret = "synthetic-good-key-777"
                req_ok = urllib.request.Request(
                    f"{base}/api/config/api-key",
                    data=json.dumps({"api_key": good_secret}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_ok, timeout=5) as resp:
                    ok_text = resp.read().decode("utf-8")
                assert good_secret not in ok_text
                ok_data = json.loads(ok_text)
                assert ok_data["api_key"]["configured"] is True

                with urllib.request.urlopen(f"{base}/api/config", timeout=5) as resp:
                    cfg_text = resp.read().decode("utf-8")
                assert good_secret not in cfg_text
                assert json.loads(cfg_text)["settings"]["api_key"]["configured"] is True
            finally:
                server.shutdown()
                server.server_close()
                t.join(timeout=3)
                app.close()


class TestDesktopStartupConfigErrorAndUI:
    def test_run_desktop_cleans_up_loop_and_shows_error_on_config_error(self) -> None:
        fake_webview = MagicMock()
        with (
            patch.dict("sys.modules", {"webview": fake_webview}),
            patch.object(app_desktop, "StudioApplication", side_effect=ConfigurationError("bad DUB_LOG_LEVEL")),
            patch.object(app_desktop, "_show_startup_error") as mock_err,
        ):
            rc = app_desktop.run_desktop()
        assert rc == 1
        mock_err.assert_called_once()
        assert "bad DUB_LOG_LEVEL" in mock_err.call_args.args[1]
        fake_webview.create_window.assert_not_called()

    def test_settings_ui_masks_key_and_avoids_browser_storage(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent.parent
        html = (repo_root / "app" / "studio" / "static" / "index.html").read_text(encoding="utf-8")
        js = (repo_root / "app" / "studio" / "static" / "studio.js").read_text(encoding="utf-8")

        assert 'id="cfg-google-api-key"' in html
        assert 'type="password" id="cfg-google-api-key"' in html
        assert 'autocomplete="off"' in html
        assert 'id="btn-toggle-api-key"' in html
        assert 'id="btn-save-api-key"' in html
        assert 'id="api-key-banner"' in html
        assert "Google API Configuration" in html

        # Ensure API key handler never stores anything in localStorage/sessionStorage
        # and communicates multi-key precedence and masks on failure.
        fn_start = js.index("async function saveGoogleApiKey()")
        fn_block = js[fn_start : fn_start + 1500]
        assert "localStorage" not in fn_block
        assert "sessionStorage" not in fn_block
        assert "resetApiKeyMask()" in fn_block
        assert "GOOGLE_API_KEYS" in js
        assert "pool_active" in js
