import pytest
import asyncio
from unittest.mock import AsyncMock, Mock, patch
from pathlib import Path
from app.audio import calculate_chunk_bytes, build_pcm_extraction_command, rechunk_bytes


class TestCalculateChunkBytes:
    def test_default_chunk_calculation(self):
        result = calculate_chunk_bytes(16000, 1, 2, 100)
        assert result == 3200

    def test_invalid_chunk_calculation(self):
        with pytest.raises(ValueError):
            calculate_chunk_bytes(-1, 1, 2, 100)


class TestBuildPCMExtractionCommand:
    def test_command_arguments(self):
        cmd = build_pcm_extraction_command(Path('/usr/bin/ffmpeg'), Path('/input.mp4'))
        assert '-vn' in cmd
        assert '-ac' in cmd
        assert '1' in cmd
        assert '-ar' in cmd
        assert '16000' in cmd
        assert '-f' in cmd
        assert 's16le' in cmd


class TestRechunkBytes:
    @pytest.mark.asyncio
    async def test_exact_division(self):
        async def source():
            yield b'abcdefghij'
        chunks = [c async for c in rechunk_bytes(source(), 5)]
        assert chunks == [b'abcde', b'fghij']

    @pytest.mark.asyncio
    async def test_final_partial_chunk(self):
        async def source():
            yield b'abcdefg'
        chunks = [c async for c in rechunk_bytes(source(), 3)]
        assert chunks == [b'abc', b'def', b'g']

    @pytest.mark.asyncio
    async def test_empty_input(self):
        async def source():
            return
            yield
        chunks = [c async for c in rechunk_bytes(source(), 100)]
        assert chunks == []
