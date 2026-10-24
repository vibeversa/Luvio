import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app.audio import build_pcm_extraction_command, calculate_chunk_bytes, rechunk_bytes


class TestCalculateChunkBytes:
    def test_default_chunk_calculation(self):
        result = calculate_chunk_bytes(16000, 1, 2, 100)
        assert result == 3200

    def test_invalid_chunk_calculation(self):
        with pytest.raises(ValueError):
            calculate_chunk_bytes(-1, 1, 2, 100)


class TestBuildPCMExtractionCommand:
    def test_command_arguments(self):
        cmd = build_pcm_extraction_command(Path("/usr/bin/ffmpeg"), Path("/input.mp4"))
        assert "-vn" in cmd
        assert "-ac" in cmd
        assert "1" in cmd
        assert "-ar" in cmd
        assert "16000" in cmd
        assert "-f" in cmd
        assert "s16le" in cmd


class TestRechunkBytes:
    @pytest.mark.asyncio
    async def test_exact_division(self):
        async def source():
            yield b"abcdefghij"

        chunks = [c async for c in rechunk_bytes(source(), 5)]
        assert chunks == [b"abcde", b"fghij"]

    @pytest.mark.asyncio
    async def test_final_partial_chunk(self):
        async def source():
            yield b"abcdefg"

        chunks = [c async for c in rechunk_bytes(source(), 3)]
        assert chunks == [b"abc", b"def", b"g"]

    @pytest.mark.asyncio
    async def test_empty_input(self):
        async def source():
            return
            yield

        chunks = [c async for c in rechunk_bytes(source(), 100)]
        assert chunks == []


class TestIterPcmChunksCleanup:
    """Regression: subprocess transport must be closed while the loop runs.

    Otherwise CPython logs after asyncio.run() closes the loop:
      Exception ignored in BaseSubprocessTransport.__del__ ...
      RuntimeError: Event loop is closed
    """

    @pytest.mark.asyncio
    async def test_transport_closed_when_process_already_exited(self):
        from app.audio import iter_pcm_chunks

        transport = Mock()
        stdout = AsyncMock()
        stdout.read = AsyncMock(side_effect=[b"ab", b""])
        process = Mock()
        process.stdout = stdout
        process.returncode = 0  # already exited — old code skipped cleanup here
        process.wait = AsyncMock(return_value=0)
        process._transport = transport

        with patch("app.audio.asyncio.create_subprocess_exec", AsyncMock(return_value=process)):
            chunks = [c async for c in iter_pcm_chunks(Path("/fake/ffmpeg"), Path("/in.mp4"), 2)]

        assert chunks == [b"ab"]
        process.wait.assert_awaited()
        transport.close.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_running_process_terminated_and_transport_closed(self):
        # Early consumer exit (break / cancel): the generator is aclosed
        # while FFmpeg is still running — must terminate + close transport.
        from app.audio import iter_pcm_chunks

        transport = Mock()
        stdout = AsyncMock()
        read_started = asyncio.Event()

        async def _read(n):
            read_started.set()
            await asyncio.sleep(30)  # FFmpeg still producing; consumer leaves first
            return b""  # pragma: no cover

        stdout.read = AsyncMock(side_effect=_read)

        process = Mock()
        process.stdout = stdout
        process.returncode = None
        process.wait = AsyncMock(return_value=0)
        process.terminate = Mock()
        process._transport = transport

        with patch("app.audio.asyncio.create_subprocess_exec", AsyncMock(return_value=process)):
            gen = iter_pcm_chunks(Path("/fake/ffmpeg"), Path("/in.mp4"), 2)
            first = asyncio.create_task(gen.__anext__())  # start generator body
            await read_started.wait()  # parked inside _read_stdout
            first.cancel()  # consumer goes away (sender cancelled path)
            with pytest.raises((asyncio.CancelledError, StopAsyncIteration)):
                await first
            await gen.aclose()

        process.terminate.assert_called_once_with()
        transport.close.assert_called_once_with()
