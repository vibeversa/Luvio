import pytest
from app.manifest import (
    cache_key, create_manifest, is_stage_complete,
    load_manifest, mark_failed, mark_stage_complete,
)


class TestManifest:
    def test_create_and_load(self, tmp_path):
        src = tmp_path / "in.mp4"
        src.write_bytes(b"fake-media")
        job = tmp_path / "job1"
        m = create_manifest(job, input_path=src)
        assert load_manifest(job).input_sha256 == m.input_sha256
        assert is_stage_complete(job, "TTS_READY") is False

    def test_stage_requires_artifact(self, tmp_path):
        src = tmp_path / "in.mp4"
        src.write_bytes(b"x")
        job = tmp_path / "job1"
        create_manifest(job, input_path=src)
        with pytest.raises(ValueError):
            mark_stage_complete(job, "TTS_READY", {"tts": "missing.wav"})

    def test_stage_complete_and_resume(self, tmp_path):
        src = tmp_path / "in.mp4"
        src.write_bytes(b"x")
        job = tmp_path / "job1"
        create_manifest(job, input_path=src)
        art = job / "tts.wav"
        art.write_bytes(b"RIFF" + b"\x00" * 100)
        mark_stage_complete(job, "TTS_READY", {"tts": "tts.wav"})
        assert is_stage_complete(job, "TTS_READY") is True
        assert load_manifest(job).completed_stages == ["TTS_READY"]

    def test_mark_failed(self, tmp_path):
        src = tmp_path / "in.mp4"
        src.write_bytes(b"x")
        job = tmp_path / "job1"
        create_manifest(job, input_path=src)
        mark_failed(job, "TTS", "boom")
        assert load_manifest(job).failed_stage == "TTS"

    def test_cache_key_stable_and_sensitive(self):
        assert cache_key("a", "b") == cache_key("a", "b")
        assert cache_key("a", "b") != cache_key("a", "c")

    @pytest.mark.parametrize("bad_id", ["..", "../evil", "foo/bar", "foo\\bar", "", None])
    def test_job_dir_for_sanitization(self, tmp_path, bad_id):
        from app.orchestration.manifest import job_dir_for as v2_job_dir_for
        from app.manifest import job_dir_for as v1_job_dir_for

        with pytest.raises(ValueError):
            v2_job_dir_for(tmp_path, bad_id)
        with pytest.raises(ValueError):
            v1_job_dir_for(tmp_path, bad_id)

