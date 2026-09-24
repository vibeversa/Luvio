"""Unit tests for Studio cancellation and SubprocessManager (Phase 3)."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.orchestration import manifest as v2manifest
from app.studio.application import StudioApplication, StudioJobRequest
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
            "-v", "quiet",
            "-f", "lavfi",
            "-i", "testsrc=duration=30:size=320x240:rate=30",
            "-f", "null",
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


class TestStudioApplicationCancellation:
    @pytest.fixture
    def app_with_loop(self, tmp_path):
        loop = asyncio.new_event_loop()
        app = StudioApplication(base_dir=tmp_path)
        app.set_loop(loop)
        yield app, loop, tmp_path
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

    def test_cancellation_during_ffmpeg_stage_demonstrates_untracked_gap(self, tmp_path: Path):
        """Demonstrate that job cancellation during an untracked FFmpeg stage does not stop the child process.

        KNOWN GAP (to be resolved in Phase 3, item 3.1):
        FFmpeg/FFprobe call sites in app/media/extract.py (extract_source_audio),
        app/ffmpeg.py (probe_media, mux_video_and_audio), and app/media/probe.py
        use raw subprocess.run(...) rather than SubprocessManager.run_tracked.
        Because these subprocesses are never registered in SubprocessManager._active_procs,
        invoking StudioApplication.cancel_job() terminates 0 subprocesses and has no
        effect on the running FFmpeg process.

        This test reflects current reality: the subprocess continues running despite
        job cancellation. Once Phase 3 item 3.1 routes all FFmpeg subprocesses through
        SubprocessManager.run_tracked, this test will prove that cancellation terminates
        the underlying subprocess promptly.
        """
        import threading
        from unittest.mock import patch
        from app.media.extract import extract_source_audio

        app = StudioApplication(base_dir=tmp_path)
        job_id = "job_ffmpeg_untracked_gap"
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

        def fake_subprocess_run(cmd, *args, **kwargs):
            # Simulates the actual subprocess call site in app/media/extract.py line 44:
            # result = subprocess.run(cmd, capture_output=True, text=True)
            p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
            proc_holder.append(p)
            proc_started.set()
            p.wait()
            out_audio.write_bytes(b"RIFF dummy")
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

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

        with patch("app.media.extract.find_ffmpeg", return_value=Path("ffmpeg")), \
             patch("app.media.extract.subprocess.run", side_effect=fake_subprocess_run):
            t = threading.Thread(target=run_extract_in_thread)
            t.start()

            try:
                # Wait until the child process is actively running inside extract_source_audio
                assert proc_started.wait(timeout=3.0), "Subprocess failed to start in time"
                proc = proc_holder[0]

                # Check SubprocessManager: the process is NOT registered
                active_procs = SubprocessManager.get_processes(job_id)
                assert len(active_procs) == 0, (
                    "Untracked subprocess should not be registered in SubprocessManager"
                )

                # Cancel the job through StudioApplication
                cancelled = app.cancel_job(job_id)
                assert cancelled is True

                # Give cancellation logic a moment
                time.sleep(0.2)

                # DEMONSTRATION OF CURRENT GAP:
                # The subprocess is STILL running because cancel_job had no way to track
                # or terminate it (it was launched via raw subprocess.run).
                assert proc.poll() is None, (
                    "Known gap: subprocess is still alive because it was not tracked "
                    "by SubprocessManager"
                )
            finally:
                if proc_holder and proc_holder[0].poll() is None:
                    proc_holder[0].kill()
                    proc_holder[0].wait(timeout=2.0)
                t.join(timeout=3.0)

