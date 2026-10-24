import tempfile
import wave
from pathlib import Path

import pytest

from app.errors import OutputError
from app.wav import WavWriter


class TestWavWriter:
    def test_default_parameters(self):
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            temp_path = Path(f.name)
        try:
            writer = WavWriter(temp_path)
            writer.close()
            with wave.open(str(temp_path), "rb") as wav:
                assert wav.getframerate() == 24000
                assert wav.getnchannels() == 1
                assert wav.getsampwidth() == 2
        finally:
            if temp_path.exists():
                temp_path.unlink()

    def test_invalid_parameters(self):
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            temp_path = Path(f.name)
        try:
            with pytest.raises(OutputError):
                WavWriter(temp_path, sample_rate=-1)
        finally:
            if temp_path.exists():
                temp_path.unlink()

    def test_zero_byte_output(self):
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            temp_path = Path(f.name)
        try:
            writer = WavWriter(temp_path)
            writer.close()
            with wave.open(str(temp_path), "rb") as wav:
                assert wav.getnframes() == 0
        finally:
            if temp_path.exists():
                temp_path.unlink()

    def test_one_chunk(self):
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            temp_path = Path(f.name)
        try:
            writer = WavWriter(temp_path)
            writer.write(b"\x00\x01\x02\x03")
            writer.close()
            with wave.open(str(temp_path), "rb") as wav:
                assert wav.getnframes() == 2
        finally:
            if temp_path.exists():
                temp_path.unlink()

    def test_write_after_finalize(self):
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            temp_path = Path(f.name)
        writer = None
        try:
            writer = WavWriter(temp_path)
            writer.finalize()
            with pytest.raises(OutputError):
                writer.write(b"test")
        finally:
            if writer is not None:
                try:
                    writer.close()
                except Exception:
                    pass
            if temp_path.exists():
                temp_path.unlink()

    def test_idempotent_close(self):
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            temp_path = Path(f.name)
        try:
            writer = WavWriter(temp_path)
            writer.close()
            writer.close()
            writer.close()
        finally:
            if temp_path.exists():
                temp_path.unlink()
