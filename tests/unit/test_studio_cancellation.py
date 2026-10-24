"""Unit tests for Studio cancellation and SubprocessManager (Phase 3)."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.orchestration import manifest as v2manifest
from app.studio.application import StudioApplication
from app.util.process_manager import (
    CancellationToken,
    JobCancelledError,
    SubprocessManager,
    current_cancel_token,
    current_job_id,
)


class TestCancellationToken:
    def test_token_lifecycle(self):
        token = CancellationToken()
        assert not token.is_cancelled()

        # check_cancelled does not raise
        token.check_cancelled()

        token.cancel()
        assert token.is_cancelled()

        with pytest.raises(JobCancelledError):
            token.check_cancelled()


class TestSubprocessManager:
    def test_register_and_unregister(self):
        job_id = "test_subproc_job"
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(5)"],
        )
        try:
            SubprocessManager.register_process(job_id, proc)
            active = SubprocessManager.get_processes(job_id)
            assert len(active) == 1
            assert active[0].pid == proc.pid

            # Terminate via SubprocessManager
            killed = SubprocessManager.terminate_job(job_id)
            assert killed == 1

            # Give OS a moment to kill
            proc.wait(timeout=2.0)
            assert proc.poll() is not None
            assert len(SubprocessManager.get_processes(job_id)) == 0
        finally:
            if proc.poll() is None:
                proc.kill()

    def test_run_tracked_success(self):
        cmd = [sys.executable, "-c", "print('hello_tracked')"]
        res = SubprocessManager.run_tracked(cmd)
        assert res.returncode == 0
        assert "hello_tracked" in res.stdout

    def test_run_tracked_cancelled_before_start(self):
        token = CancellationToken()
        token.cancel()
        cmd = [sys.executable, "-c", "print('should_not_run')"]
        with pytest.raises(JobCancelledError):
            SubprocessManager.run_tracked(cmd, cancel_token=token)

    def test_run_tracked_cancelled_mid_execution(self):
        token = CancellationToken()
        job_id = "mid_exec_job"

        # Background thread cancels the token shortly after start
        def _cancel_after_delay():
            time.sleep(0.3)
            token.cancel()

        import threading

        t = threading.Thread(target=_cancel_after_delay)
        t.start()

        # Command sleeps for 10 seconds unless terminated
        cmd = [sys.executable, "-c", "import time; time.sleep(10)"]
        start_t = time.time()
        with pytest.raises(JobCancelledError):
            SubprocessManager.run_tracked(cmd, job_id=job_id, cancel_token=token)

        duration = time.time() - start_t
        t.join()
        # Should terminate quickly (under 2 seconds) instead of waiting 10 seconds
        assert duration < 3.0
        assert len(SubprocessManager.get_processes(job_id)) == 0

    def test_run_tracked_real_ffmpeg_mid_flight_kill(self):
        """Verify real FFmpeg process tree teardown mid-flight via taskkill /F /T."""
        import shutil
        import threading

        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            pytest.skip("FFmpeg not installed in environment")

        token = CancellationToken()
        job_id = "real_ffmpeg_job"

        def _cancel():
            time.sleep(0.3)
            token.cancel()

        t = threading.Thread(target=_cancel)
        t.start()

        # Real 30-second FFmpeg synthesis stream throttled to real time with -re
        cmd = [
            ffmpeg,
            "-re",
            "-nostdin",
            "-v",
            "quiet",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=30:size=320x240:rate=30",
            "-f",
            "null",
            "-",
        ]
        start_t = time.time()
        with pytest.raises(JobCancelledError):
            SubprocessManager.run_tracked(cmd, job_id=job_id, cancel_token=token)

        duration = time.time() - start_t
        t.join()
        # Ensure real FFmpeg was terminated mid-stream promptly (< 2.5s instead of 30s)
        assert duration < 3.0
        assert len(SubprocessManager.get_processes(job_id)) == 0

    def test_run_tracked_timeout_expired(self):
        cmd = [sys.executable, "-c", "import time; time.sleep(5)"]
        start_t = time.time()
        with pytest.raises(subprocess.TimeoutExpired):
            SubprocessManager.run_tracked(cmd, timeout=0.25)
        duration = time.time() - start_t
        assert duration < 2.0

    def test_run_tracked_timeout_via_env(self, monkeypatch):
        monkeypatch.setenv("DUB_SUBPROCESS_TIMEOUT", "0.25")
        cmd = [sys.executable, "-c", "import time; time.sleep(5)"]
        start_t = time.time()
        with pytest.raises(subprocess.TimeoutExpired):
            SubprocessManager.run_tracked(cmd)
        duration = time.time() - start_t
        assert duration < 2.0

    def test_run_tracked_check_true_raises(self):
        cmd = [sys.executable, "-c", "import sys; sys.exit(42)"]
        with pytest.raises(subprocess.CalledProcessError) as exc_info:
            SubprocessManager.run_tracked(cmd, check=True)
        assert exc_info.value.returncode == 42


class TestStudioApplicationCancellation:
    @pytest.fixture
    def app_with_loop(self, tmp_path):
        loop = asyncio.new_event_loop()
        app = StudioApplication(base_dir=tmp_path)
        app.set_loop(loop)
        try:
            yield app, loop, tmp_path
        finally:
            app.close()
            loop.close()

    def test_cancel_job_cooperative(self, app_with_loop):
        app, loop, tmp_path = app_with_loop
        job_id = "job_to_cancel"
        job_dir = tmp_path / "jobs" / job_id
        job_dir.mkdir(parents=True, exist_ok=True)

        manifest = v2manifest.JobManifest(
            job_id=job_id,
            input_path="dummy.mp4",
            status="TRANSCRIBING",
            completed_stages=["SOURCE_READY"],
        )
        v2manifest.save_manifest(job_dir, manifest)

        # Listen for events
        events = []
        app.add_event_listener(lambda jid, data: events.append(data))

        # Register a mock running task
        async def dummy_coro():
            await asyncio.sleep(10)

        task = loop.create_task(dummy_coro())
        app._active_tasks[job_id] = task

        # Also register a dummy running process
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
        SubprocessManager.register_process(job_id, proc)

        try:
            # Trigger cancellation
            success = app.cancel_job(job_id)
            assert success is True

            # Check process terminated
            proc.wait(timeout=2.0)
            assert proc.poll() is not None

            # Check manifest updated to CANCELLED on disk
            updated_manifest = v2manifest.load_manifest(job_dir)
            assert updated_manifest.status == "CANCELLED"
            assert "Cancelled by user" in (updated_manifest.error or "")

            # Check event was emitted
            cancelled_events = [e for e in events if e.get("type") == "job_cancelled"]
            assert len(cancelled_events) >= 1
            assert cancelled_events[0]["status"] == "CANCELLED"
        finally:
            if proc.poll() is None:
                proc.kill()
            task.cancel()
            try:
                loop.run_until_complete(asyncio.gather(task, return_exceptions=True))
            except Exception:
                pass

    def test_cancellation_during_ffmpeg_stage_terminates_child_process(self, tmp_path: Path):
        """Demonstrate that job cancellation during an FFmpeg stage terminates the child process.

        Resolved in Phase 3, item 3.1:
        FFmpeg/FFprobe call sites in app/media/extract.py (extract_source_audio),
        app/ffmpeg.py (probe_media, mux_video_and_audio), and app/media/probe.py
        use SubprocessManager.run_tracked.
        Because these subprocesses are registered in SubprocessManager._active_procs,
        invoking StudioApplication.cancel_job() terminates the running FFmpeg process promptly.
        """
        import threading
        from unittest.mock import patch

        from app.media.extract import extract_source_audio

        app = StudioApplication(base_dir=tmp_path)
        job_id = "job_ffmpeg_tracked_cancellation"
        job_dir = tmp_path / "jobs" / job_id
        job_dir.mkdir(parents=True, exist_ok=True)

        input_file = tmp_path / "input.mp4"
        input_file.write_bytes(b"dummy-video-data")
        out_audio = job_dir / "source" / "audio.wav"

        manifest = v2manifest.JobManifest(
            job_id=job_id,
            input_path=str(input_file),
            status="SOURCE_READY",
        )
        v2manifest.save_manifest(job_dir, manifest)

        token = CancellationToken()
        app._cancel_tokens[job_id] = token

        proc_started = threading.Event()
        proc_holder: list[subprocess.Popen] = []

        original_popen = subprocess.Popen

        def fake_popen(*args, **kwargs):
            # Spawns a real sleeping child process via SubprocessManager
            p = original_popen(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            proc_holder.append(p)
            proc_started.set()
            return p

        def run_extract_in_thread():
            tok_job = current_job_id.set(job_id)
            tok_cancel = current_cancel_token.set(token)
            try:
                extract_source_audio(input_file, out_audio)
            except Exception:
                pass
            finally:
                current_job_id.reset(tok_job)
                current_cancel_token.reset(tok_cancel)

        with (
            patch("app.media.extract.find_ffmpeg", return_value=Path("ffmpeg")),
            patch("app.util.process_manager.subprocess.Popen", side_effect=fake_popen),
        ):
            t = threading.Thread(target=run_extract_in_thread)
            t.start()

            try:
                # Wait until the child process is actively running inside extract_source_audio
                assert proc_started.wait(timeout=3.0), "Subprocess failed to start in time"
                proc = proc_holder[0]

                # Check SubprocessManager: the process IS registered
                active_procs = SubprocessManager.get_processes(job_id)
                assert len(active_procs) == 1, "Tracked subprocess should be registered in SubprocessManager"

                # Cancel the job through StudioApplication
                cancelled = app.cancel_job(job_id)
                assert cancelled is True

                # Give cancellation and process termination a brief moment
                time.sleep(0.5)

                # Subprocess IS terminated promptly
                assert proc.poll() is not None, "Subprocess should be terminated promptly by SubprocessManager"
                assert len(SubprocessManager.get_processes(job_id)) == 0
            finally:
                app.close()
                if proc_holder and proc_holder[0].poll() is None:
                    proc_holder[0].kill()
                    proc_holder[0].wait(timeout=2.0)
                t.join(timeout=3.0)
