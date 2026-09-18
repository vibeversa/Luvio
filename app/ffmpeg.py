from pathlib import Path
import subprocess
from typing import Optional
import json
import shutil
from app.models import MediaInfo
from app.errors import FFmpegNotFoundError, InputMediaError, ProbeError, FFmpegError, MuxError


def find_ffmpeg() -> Path:
    """Find ffmpeg executable in PATH."""
    result = subprocess.run(['which', 'ffmpeg'], capture_output=True, text=True)
    if result.returncode != 0:
        raise FFmpegNotFoundError("FFmpeg not found in PATH")
    return Path(result.stdout.strip())


def find_ffprobe() -> Path:
    """Find ffprobe executable in PATH."""
    result = subprocess.run(['which', 'ffprobe'], capture_output=True, text=True)
    if result.returncode != 0:
        raise FFmpegNotFoundError("FFprobe not found in PATH")
    return Path(result.stdout.strip())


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


def mux_video_and_audio(
    ffmpeg_path: Path, 
    input_video_path: Path, 
    dubbed_audio_path: Path, 
    output_path: Path,
    audio_bitrate: str = "128k"
) -> None:
    """Mux original video with dubbed audio into final MP4."""
    if input_video_path == output_path:
        raise InputMediaError("Input and output paths cannot be the same")
    
    if not input_video_path.exists():
        raise InputMediaError(f"Input video file does not exist: {input_video_path}")
    
    if not dubbed_audio_path.exists():
        raise InputMediaError(f"Dubbed audio file does not exist: {dubbed_audio_path}")
    
    # Create temporary output file
    temp_output = output_path.with_suffix(output_path.suffix + '.tmp')
    
    try:
        # Build mux command
        cmd = [
            str(ffmpeg_path),
            '-i', str(input_video_path),      # Input video
            '-i', str(dubbed_audio_path),     # Input dubbed audio
            '-c:v', 'copy',                   # Copy video stream (don't re-encode)
            '-c:a', 'aac',                    # Encode audio as AAC
            '-b:a', audio_bitrate,            # Set audio bitrate
            '-map', '0:v:0',                  # Map first video stream from first input
            '-map', '1:a:0',                  # Map first audio stream from second input
            '-y',                             # Overwrite output file without asking
            str(temp_output)                  # Temporary output path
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
    # Use shutil.move for atomic replacement on most systems
    shutil.move(str(src), str(dst))
