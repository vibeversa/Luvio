from pathlib import Path
import subprocess
from typing import Optional
import json
import shutil
from app.models import MediaInfo
from app.errors import FFmpegNotFoundError, InputMediaError, ProbeError, FFmpegError, MuxError


def find_ffmpeg() -> Path:
    """Find ffmpeg executable in PATH."""
    result = shutil.which('ffmpeg')
    if result is None:
        raise FFmpegNotFoundError("FFmpeg not found in PATH")
    return Path(result)


def find_ffprobe() -> Path:
    """Find ffprobe executable in PATH."""
    result = shutil.which('ffprobe')
    if result is None:
        raise FFmpegNotFoundError("FFprobe not found in PATH")
    return Path(result)


def probe_media(path: Path) -> MediaInfo:
    """Probe media file and return MediaInfo object."""
    if not path.exists():
        raise InputMediaError(f"Input file does not exist: {path}")
    
    ffprobe_path = find_ffprobe()
    
    cmd = [
        str(ffprobe_path),
        '-v', 'quiet',
        '-print_format', 'json',
        '-show_format',
        '-show_streams',
        str(path)
    ]
    
    result = subprocess.run(cmd, capture_output=True, text=True)
    
    if result.returncode != 0:
        raise ProbeError(f"FFprobe failed: {result.stderr}")
    
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        raise ProbeError(f"Failed to parse FFprobe output: {e}")
    
    # Parse format info
    duration_seconds = 0.0
    if 'format' in data and 'duration' in data['format']:
        try:
            duration_seconds = float(data['format']['duration'])
        except ValueError:
            pass
    
    # Find audio/video streams
    has_video = False
    has_audio = False
    video_codec = None
    audio_codec = None
    audio_sample_rate = None
    audio_channels = None
    
    if 'streams' in data:
        for stream in data['streams']:
            codec_type = stream.get('codec_type')
            if codec_type == 'video':
                has_video = True
                video_codec = stream.get('codec_name')
            elif codec_type == 'audio':
                has_audio = True
                audio_codec = stream.get('codec_name')
                if 'sample_rate' in stream:
                    try:
                        audio_sample_rate = int(stream['sample_rate'])
                    except ValueError:
                        pass
                if 'channels' in stream:
                    try:
                        audio_channels = int(stream['channels'])
                    except ValueError:
                        pass
    
    return MediaInfo(
        duration_seconds=duration_seconds,
        has_video=has_video,
        has_audio=has_audio,
        video_codec=video_codec,
        audio_codec=audio_codec,
        audio_sample_rate=audio_sample_rate,
        audio_channels=audio_channels
    )


def require_audio(media: MediaInfo) -> None:
    """Raise InputMediaError if media has no audio."""
    if not media.has_audio:
        raise InputMediaError("Input media has no audio stream")


def _build_atempo_chain(tempo: float) -> str:
    """Build an ffmpeg 'atempo' filter chain for an arbitrary speed ratio.

    ffmpeg's atempo filter only accepts values in [0.5, 2.0] per instance,
    so ratios outside that range need to be split across multiple chained
    atempo filters (e.g. 3.0x -> atempo=2.0,atempo=1.5).
    """
    if tempo <= 0:
        raise ValueError("tempo must be positive")

    factors = []
    remaining = tempo
    # Chain down towards 1.0 using steps within [0.5, 2.0].
    while remaining > 2.0:
        factors.append(2.0)
        remaining /= 2.0
    while remaining < 0.5:
        factors.append(0.5)
        remaining /= 0.5
    factors.append(remaining)

    return ",".join(f"atempo={f:.6f}" for f in factors)


def stretch_audio_to_duration(
    ffmpeg_path: Path,
    input_audio_path: Path,
    target_duration_seconds: float,
    output_audio_path: Path,
) -> None:
    """Time-stretch an audio file to match a target duration.

    Uses ffmpeg's atempo filter (pitch-preserving tempo change) so the
    dubbed audio track's total length matches the original video's
    duration. This is a global stretch only — it corrects the overall
    end-to-end length but does not correct mid-track drift between
    individual sentences/segments (that would require segment-level
    alignment, a separate, larger change).
    """
    if not input_audio_path.exists():
        raise InputMediaError(f"Input audio file does not exist: {input_audio_path}")

    if target_duration_seconds <= 0:
        raise MuxError(f"Invalid target duration for audio stretch: {target_duration_seconds}")

    source_info = probe_media(input_audio_path)
    source_duration = source_info.duration_seconds
    if source_duration <= 0:
        raise MuxError(f"Could not determine duration of {input_audio_path} for stretching")

    # tempo > 1.0 speeds up (shortens) audio; tempo < 1.0 slows down
    # (lengthens) audio. We want source_duration / tempo == target_duration.
    tempo = source_duration / target_duration_seconds

    # Guard against degenerate ratios that would need an excessive filter
    # chain or produce unusable audio (e.g. near-silent/zero-length input).
    if tempo <= 0 or tempo > 20.0 or tempo < 0.05:
        raise MuxError(
            f"Refusing to stretch audio by an extreme ratio ({tempo:.3f}x) — "
            f"source={source_duration:.2f}s, target={target_duration_seconds:.2f}s. "
            f"This usually means the translated audio is far shorter/longer than "
            f"expected; check the translation step rather than forcing a stretch."
        )

    atempo_chain = _build_atempo_chain(tempo)

    cmd = [
        str(ffmpeg_path),
        '-nostdin',
        '-loglevel', 'error',
        '-i', str(input_audio_path),
        '-filter:a', atempo_chain,
        '-y',
        '-f', 'wav',
        str(output_audio_path),
    ]

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise MuxError(f"FFmpeg audio stretch failed: {result.stderr}")


def mux_video_and_audio(
    ffmpeg_path: Path, 
    input_video_path: Path, 
    dubbed_audio_path: Path, 
    output_path: Path,
    audio_bitrate: str = "128k",
    extra_args: list[str] | None = None,
) -> None:
    """Mux original video with dubbed audio into final MP4.

    The dubbed audio (after stretch_audio_to_duration) is expected to be
    close to the original video's duration but may be very slightly
    longer due to atempo rounding. With '-c:v copy' the video stream has
    a fixed frame count and cannot be extended, so if audio ends up even
    slightly longer than video, playback truncates the audio at the
    video's last frame. To guarantee the full dubbed audio is always
    audible, the video is padded (by freezing its last frame) to at
    least the audio's duration using the 'tpad' filter. This requires
    re-encoding the video (a filter can't be combined with '-c:v copy'),
    which is a deliberate trade-off: slightly larger output / longer
    encode time, in exchange for never truncating dubbed speech.
    """
    if input_video_path == output_path:
        raise InputMediaError("Input and output paths cannot be the same")
    
    if not input_video_path.exists():
        raise InputMediaError(f"Input video file does not exist: {input_video_path}")
    
    if not dubbed_audio_path.exists():
        raise InputMediaError(f"Dubbed audio file does not exist: {dubbed_audio_path}")

    video_info = probe_media(input_video_path)
    audio_info = probe_media(dubbed_audio_path)

    # How much longer the audio is than the video (0 or negative if the
    # video is already long enough — no padding needed in that case).
    pad_seconds = max(0.0, audio_info.duration_seconds - video_info.duration_seconds)
    # Small safety margin so rounding at the container/encoder level can
    # never shave the last fraction of a second of audio off.
    pad_seconds += 0.25
    
    # Create temporary output file
    temp_output = output_path.with_suffix(output_path.suffix + '.tmp')
    
    try:
        if pad_seconds > 0.25:
            # Video needs padding: re-encode with the last frame frozen
            # for `pad_seconds` extra, so the video is at least as long
            # as the audio.
            cmd = [
                str(ffmpeg_path),
                '-nostdin',
                '-loglevel', 'error',
                '-i', str(input_video_path),      # Input video
                '-i', str(dubbed_audio_path),     # Input dubbed audio
                '-filter:v', f'tpad=stop_mode=clone:stop_duration={pad_seconds:.3f}',
                '-c:v', 'libx264',                # Must re-encode to apply a video filter
                '-preset', 'medium',
                '-crf', '18',                     # Visually near-lossless
                '-c:a', 'aac',                    # Encode audio as AAC
                '-b:a', audio_bitrate,            # Set audio bitrate
                '-map', '0:v:0',                  # Map first video stream from first input
                '-map', '1:a:0',                  # Map first audio stream from second input
                '-y',                             # Overwrite output file without asking
                '-f', 'mp4',                      # Force MP4 container explicitly — the
                                                   # temp path ends in '.tmp' (not '.mp4'),
                                                   # so ffmpeg can't infer the format from
                                                   # the filename extension alone.
                *(extra_args or []),              # Optional output options (e.g. metadata)
                str(temp_output)                  # Temporary output path
            ]
        else:
            # Video is already at least as long as audio — stream-copy is
            # safe and avoids an unnecessary re-encode.
            cmd = [
                str(ffmpeg_path),
                '-nostdin',
                '-loglevel', 'error',
                '-i', str(input_video_path),      # Input video
                '-i', str(dubbed_audio_path),     # Input dubbed audio
                '-c:v', 'copy',                   # Copy video stream (don't re-encode)
                '-c:a', 'aac',                    # Encode audio as AAC
                '-b:a', audio_bitrate,            # Set audio bitrate
                '-map', '0:v:0',                  # Map first video stream from first input
                '-map', '1:a:0',                  # Map first audio stream from second input
                '-y',                             # Overwrite output file without asking
                '-f', 'mp4',
                *(extra_args or []),
                str(temp_output)
            ]
        
        # Execute FFmpeg command
        result = subprocess.run(cmd, capture_output=True, text=True)
        
        if result.returncode != 0:
            raise MuxError(f"FFmpeg mux failed: {result.stderr}")
        
        # Verify output has both video and audio
        output_info = probe_media(temp_output)
        if not output_info.has_video:
            raise MuxError("Output video is missing video stream")
        if not output_info.has_audio:
            raise MuxError("Output video is missing audio stream")
        
        # Atomically replace final output
        atomic_replace(temp_output, output_path)
        
    except Exception as e:
        # Clean up temp file on failure
        if temp_output.exists():
            temp_output.unlink()
        raise e


def verify_output_media(path: Path) -> MediaInfo:
    """Verify output media has both video and audio streams."""
    media_info = probe_media(path)
    
    if not media_info.has_video:
        raise MuxError("Output media is missing video stream")
    
    if not media_info.has_audio:
        raise MuxError("Output media is missing audio stream")
    
    return media_info


def atomic_replace(src: Path, dst: Path) -> None:
    """Atomically replace destination file with source file."""
    # os.replace is atomic on the same filesystem (POSIX + Windows).
    import os
    try:
        os.replace(src, dst)
    except OSError:
        # Cross-filesystem fallback (e.g. temp dir on another drive).
        shutil.move(str(src), str(dst))