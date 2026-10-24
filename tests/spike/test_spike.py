"""Unit tests for spike helper functions.

These tests must NOT require network access or API keys.
"""

import io
import wave

import pytest

from scripts.spike_live_translate import calculate_chunk_bytes, validate_wav_header_metadata


class TestCalculateChunkBytes:
    """Tests for calculate_chunk_bytes function."""

    def test_calculate_chunk_bytes_standard(self):
        """calculate_chunk_bytes(16000, 1, 2, 100) returns 3200."""
        result = calculate_chunk_bytes(16000, 1, 2, 100)
        assert result == 3200

    def test_calculate_chunk_bytes_zero_chunk_ms_raises(self):
        """calculate_chunk_bytes(16000, 1, 2, 0) raises ValueError."""
        with pytest.raises(ValueError, match="chunk_ms must be positive"):
            calculate_chunk_bytes(16000, 1, 2, 0)

    def test_calculate_chunk_bytes_zero_sample_rate_raises(self):
        """calculate_chunk_bytes(0, 1, 2, 100) raises ValueError."""
        with pytest.raises(ValueError, match="sample_rate must be positive"):
            calculate_chunk_bytes(0, 1, 2, 100)

    def test_calculate_chunk_bytes_negative_chunk_ms_raises(self):
        """calculate_chunk_bytes with negative chunk_ms raises ValueError."""
        with pytest.raises(ValueError, match="chunk_ms must be positive"):
            calculate_chunk_bytes(16000, 1, 2, -50)

    def test_calculate_chunk_bytes_different_params(self):
        """Test with different valid parameters."""
        # 24kHz, mono, 16-bit, 50ms = 24000 * 1 * 2 * 50 / 1000 = 2400
        result = calculate_chunk_bytes(24000, 1, 2, 50)
        assert result == 2400


class TestValidateWavHeaderMetadata:
    """Tests for validate_wav_header_metadata function."""

    def test_validate_wav_header_24khz_mono_16bit(self):
        """A helper for WAV header metadata validates 24000 Hz mono 16-bit output."""
        # Create a temporary WAV file in memory for testing
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as wf:
            wf.setframerate(24000)
            wf.setnchannels(1)
            wf.setsampwidth(2)
            # Write some dummy audio data
            wf.writeframes(b"\x00\x00" * 100)

        buffer.seek(0)
        temp_path = "/tmp/test_wav_validation.wav"
        with open(temp_path, "wb") as f:
            f.write(buffer.getvalue())

        assert validate_wav_header_metadata(temp_path, 24000, 1, 2) is True

    def test_validate_wav_header_wrong_sample_rate(self):
        """Validation fails for wrong sample rate."""
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as wf:
            wf.setframerate(16000)  # Wrong rate
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.writeframes(b"\x00\x00" * 100)

        buffer.seek(0)
        temp_path = "/tmp/test_wav_wrong_rate.wav"
        with open(temp_path, "wb") as f:
            f.write(buffer.getvalue())

        assert validate_wav_header_metadata(temp_path, 24000, 1, 2) is False

    def test_validate_wav_header_wrong_channels(self):
        """Validation fails for wrong channel count."""
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as wf:
            wf.setframerate(24000)
            wf.setnchannels(2)  # Wrong channels
            wf.setsampwidth(2)
            wf.writeframes(b"\x00\x00\x00\x00" * 100)

        buffer.seek(0)
        temp_path = "/tmp/test_wav_wrong_channels.wav"
        with open(temp_path, "wb") as f:
            f.write(buffer.getvalue())

        assert validate_wav_header_metadata(temp_path, 24000, 1, 2) is False
