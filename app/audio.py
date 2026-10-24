import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

from app.errors import AudioExtractionError


def calculate_chunk_bytes(sample_rate: int, channels: int, sample_width: int, chunk_ms: int) -> int:
    """
    Calculate the number of bytes per chunk based on audio parameters.

    Args:
        sample_rate: Samples per second (e.g., 16000)
        channels: Number of audio channels (e.g., 1 for mono)
        sample_width: Bytes per sample (e.g., 2 for 16-bit)
        chunk_ms: Duration of chunk in milliseconds

    Returns:
        Number of bytes per chunk
    """
    if sample_rate <= 0 or channels <= 0 or sample_width <= 0 or chunk_ms <= 0:
        raise ValueError("All parameters must be positive")

    samples_per_second = sample_rate * channels
    samples_per_chunk = samples_per_second * chunk_ms // 1000
    bytes_per_chunk = samples_per_chunk * sample_width

    return bytes_per_chunk


def build_pcm_extraction_command(ffmpeg_path: Path, input_path: Path) -> list[str]:
    """
    Build the FFmpeg command to extract PCM audio.

    Args:
        ffmpeg_path: Path to FFmpeg executable
        input_path: Path to input media file

    Returns:
        List of command arguments
    """
    return [
        str(ffmpeg_path),
        "-nostdin",  # Never read from terminal in batch jobs
        "-loglevel",
        "error",  # Only real errors on stderr (avoids pipe spam)
        "-i",
        str(input_path),
        "-map",
        "0:a:0",  # Explicit first audio stream (no silent FFmpeg fallback)
        "-vn",  # Disable video recording
        "-ac",
        "1",  # Set number of audio channels to 1 (mono)
        "-ar",
        "16000",  # Set audio sample rate to 16000 Hz
        "-f",
        "s16le",  # Set output format to raw 16-bit little-endian PCM
        "pipe:1",  # Output to stdout
    ]


async def rechunk_bytes(source: AsyncIterator[bytes], chunk_bytes: int) -> AsyncIterator[bytes]:
    """
    Rechunk incoming bytes into specified chunk sizes.

    Args:
        source: Async iterator of bytes
        chunk_bytes: Desired chunk size in bytes

    Yields:
        Bytes chunks of specified size (except possibly the last one)
    """
    if chunk_bytes <= 0:
        raise ValueError("Chunk size must be positive")

    buffer = b""

    async for chunk in source:
        buffer += chunk

        while len(buffer) >= chunk_bytes:
            yield buffer[:chunk_bytes]
            buffer = buffer[chunk_bytes:]

    # Yield remaining bytes as the final chunk (may be smaller than chunk_bytes)
    if buffer:
        yield buffer


async def iter_pcm_chunks(ffmpeg_path: Path, input_path: Path, chunk_bytes: int) -> AsyncIterator[bytes]:
    """
    Asynchronously iterate over PCM chunks extracted from input media.

    Args:
        ffmpeg_path: Path to FFmpeg executable
        input_path: Path to input media file
        chunk_bytes: Size of each PCM chunk in bytes

    Yields:
        PCM chunks of specified size
    """
    cmd = build_pcm_extraction_command(ffmpeg_path, input_path)

    # stderr is routed to DEVNULL: FFmpeg is chatty and _read_stdout() only
    # consumes stdout. A PIPE for stderr that nobody drains risks
    # pipe-backpressure deadlock on long files (FFmpeg blocks writing
    # stderr -> stdout stalls -> we wait forever). '-loglevel error' above
    # keeps real failures visible via the return code.
    process = await asyncio.create_subprocess_exec(
        *cmd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )

    try:
        async for chunk in rechunk_bytes(_read_stdout(process), chunk_bytes):
            yield chunk
    finally:
        # Always reap the child and close its transport while the loop is
        # still running. Otherwise the transport's __del__ fires after
        # asyncio.run() closes the loop:
        #   RuntimeError: Event loop is closed
        # Terminating only when returncode is None is not enough — an
        # already-exited process still holds an open transport.
        try:
            if process.returncode is None:
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(process.wait(), timeout=5.0)
                except TimeoutError:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                    await process.wait()
            else:
                try:
                    await process.wait()
                except Exception:
                    pass
        finally:
            transport = getattr(process, "_transport", None)
            if transport is not None:
                try:
                    transport.close()
                except Exception:
                    pass


async def _read_stdout(process) -> AsyncIterator[bytes]:
    """Helper function to read stdout from process."""
    while True:
        chunk = await process.stdout.read(8192)  # Read in 8KB chunks
        if not chunk:
            break
        yield chunk

    # Wait for process to finish and check return code
    # (stderr is DEVNULL by design — see iter_pcm_chunks — so the
    # return code is the failure signal, not captured text).
    await process.wait()
    if process.returncode != 0:
        raise AudioExtractionError(f"FFmpeg failed with return code {process.returncode}")
