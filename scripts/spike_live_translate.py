#!/usr/bin/env python3
"""Spike script for Gemini Live Translation.

This script proves whether a Gemini Live Translation session can receive
16 kHz mono signed 16-bit little-endian PCM chunks and return Persian audio PCM.

Exit codes:
    0  - Success
    10 - Configuration error (missing API key)
    20 - Input fixture error
    40 - Gemini/API error
    60 - Internal error
"""
import argparse
import asyncio
import os
import sys
import wave
from pathlib import Path

# Record SDK version at module level
try:
    from google import genai
    from google.genai.types import (
        LiveConnectConfig, MediaResolution, PrebuiltVoiceConfig, TranslationConfig,
        LiveClientContent, Content, Part, Blob
    )
    SDK_VERSION = genai.__version__ if hasattr(genai, '__version__') else 'unknown'
except ImportError as e:
    SDK_VERSION = 'not_installed'
    genai = None
    LiveConnectConfig = None
    MediaResolution = None
    PrebuiltVoiceConfig = None
    TranslationConfig = None
    LiveClientContent = None
    Content = None
    Part = None
    Blob = None


def calculate_chunk_bytes(sample_rate: int, channels: int, sample_width: int, chunk_ms: int) -> int:
    """Calculate chunk byte size dynamically.
    
    chunk_bytes = sample_rate * channels * sample_width * chunk_ms // 1000
    
    Raises ValueError if chunk_ms <= 0 or sample_rate <= 0.
    """
    if chunk_ms <= 0:
        raise ValueError("chunk_ms must be positive")
    if sample_rate <= 0:
        raise ValueError("sample_rate must be positive")
    return sample_rate * channels * sample_width * chunk_ms // 1000


def validate_wav_header_metadata(wav_path: str, expected_sample_rate: int = 24000, 
                                  expected_channels: int = 1, expected_sample_width: int = 2) -> bool:
    """Validate WAV header metadata.
    
    Returns True if the WAV file matches expected parameters.
    """
    with wave.open(wav_path, 'rb') as wf:
        return (wf.getframerate() == expected_sample_rate and
                wf.getnchannels() == expected_channels and
                wf.getsampwidth() == expected_sample_width)


def read_wav_as_pcm(input_path: str) -> bytes:
    """Read WAV file and return raw PCM data (without headers)."""
    with wave.open(input_path, 'rb') as wf:
        return wf.readframes(wf.getnframes())


def write_wav_from_pcm(output_path: str, pcm_data: bytes, sample_rate: int = 24000,
                       channels: int = 1, sample_width: int = 2) -> None:
    """Write PCM data to a WAV file with specified parameters."""
    with wave.open(output_path, 'wb') as wf:
        wf.setframerate(sample_rate)
        wf.setnchannels(channels)
        wf.setsampwidth(sample_width)
        wf.writeframes(pcm_data)


def validate_input_wav(input_path: str) -> tuple[bool, str]:
    """Validate input WAV file format.
    
    Returns (is_valid, error_message).
    Expected: 16 kHz, mono, 16-bit signed little-endian.
    """
    if not os.path.exists(input_path):
        return False, f"Input file does not exist: {input_path}"
    
    try:
        with wave.open(input_path, 'rb') as wf:
            framerate = wf.getframerate()
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            
            if framerate != 16000:
                return False, f"Expected sample rate 16000 Hz, got {framerate} Hz"
            if channels != 1:
                return False, f"Expected 1 channel (mono), got {channels}"
            if sampwidth != 2:
                return False, f"Expected sample width 2 bytes (16-bit), got {sampwidth}"
    except wave.Error as e:
        return False, f"Invalid WAV file: {e}"
    except Exception as e:
        return False, f"Error reading WAV file: {e}"
    
    return True, ""


async def run_gemini_live_translation(
    api_key: str,
    input_pcm: bytes,
    output_pcm_path: str,
    chunk_ms: int = 100,
    target_language: str = "fa"
) -> tuple[int, int, str]:
    """Run Gemini Live Translation session.
    
    Returns (bytes_sent, bytes_received, error_message).
    """
    if genai is None:
        return 0, 0, "google-genai SDK not installed"
    
    bytes_sent = 0
    bytes_received = 0
    error_msg = ""
    
    try:
        # Initialize client with v1alpha API for Live Translate support
        client = genai.Client(api_key=api_key, http_options={"api_version": "v1alpha"})
        
        # Calculate chunk size for 16kHz mono 16-bit
        chunk_bytes = calculate_chunk_bytes(16000, 1, 2, chunk_ms)
        
        # Configure live session for translation - minimal config with only translation_config
        config = LiveConnectConfig(
            response_modalities=["AUDIO"],
            translation_config=TranslationConfig(target_language_code=target_language)
        )
        
        print(f"[INFO] SDK version: {SDK_VERSION}")
        print(f"[INFO] Model: gemini-3.5-live-translate-preview")
        print(f"[INFO] Session opened")
        
        # Start live session with the correct model name (preview)
        async with client.aio.live.connect(
            model="gemini-3.5-live-translate-preview",
            config=config
        ) as session:
            
            # Send audio chunks using send_realtime_input with audio Blob
            for i in range(0, len(input_pcm), chunk_bytes):
                chunk = input_pcm[i:i + chunk_bytes]
                bytes_sent += len(chunk)
                # Use send_realtime_input with audio parameter for PCM data (include mime_type)
                await session.send_realtime_input(audio=Blob(data=chunk, mime_type="audio/pcm"))
            
            print(f"[INFO] Bytes sent: {bytes_sent}")
            
            # Signal end of turn using send_client_content with turn_complete=True
            await session.send_client_content(turn_complete=True)
            print("[INFO] Turn complete signaled")
            
            # Collect audio response with timeout
            received_pcm = bytearray()
            timeout_seconds = 30
            start_time = asyncio.get_event_loop().time()
            
            try:
                async for response in session.receive():
                    # Check timeout
                    elapsed = asyncio.get_event_loop().time() - start_time
                    if elapsed > timeout_seconds:
                        print(f"[WARN] Response timeout after {elapsed:.1f}s")
                        break
                    
                    # Check for audio data in response
                    if hasattr(response, 'audio') and response.audio:
                        audio_data = response.audio
                        if isinstance(audio_data, bytes):
                            received_pcm.extend(audio_data)
                            bytes_received += len(audio_data)
                    # Also check server_content for audio parts
                    if hasattr(response, 'server_content') and response.server_content:
                        content = response.server_content
                        if hasattr(content, 'parts'):
                            for part in content.parts or []:
                                if hasattr(part, 'inline_data') and part.inline_data:
                                    received_pcm.extend(part.inline_data.data)
                                    bytes_received += len(part.inline_data.data)
            except asyncio.TimeoutError:
                print("[WARN] Receive timeout")
            
            # Write received PCM to disk
            with open(output_pcm_path, 'wb') as f:
                f.write(received_pcm)
            
            print(f"[INFO] Bytes received: {bytes_received}")
            print(f"[INFO] Session closed")
            
    except Exception as e:
        error_msg = str(e)
        print(f"[ERROR] API error: {error_msg}")
    
    return bytes_sent, bytes_received, error_msg


def main():
    parser = argparse.ArgumentParser(
        description="Gemini Live Translation Spike - Translate English audio to Persian"
    )
    parser.add_argument(
        "--input",
        required=True,
        help="Path to 16 kHz mono 16-bit WAV English audio fixture"
    )
    parser.add_argument(
        "--output-pcm",
        required=True,
        help="Path for raw Persian PCM output"
    )
    parser.add_argument(
        "--output-wav",
        required=True,
        help="Path for playable Persian WAV output"
    )
    parser.add_argument(
        "--chunk-ms",
        type=int,
        default=100,
        help="Chunk duration in milliseconds (default: 100)"
    )
    
    args = parser.parse_args()
    
    # Check for API key
    api_key = os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        print("[ERROR] GOOGLE_API_KEY environment variable is not set")
        print("[ERROR] Configuration error: API key required")
        return 10
    
    # Validate input file
    is_valid, error_msg = validate_input_wav(args.input)
    if not is_valid:
        print(f"[ERROR] Input validation failed: {error_msg}")
        return 20
    
    # Read input WAV as PCM
    try:
        input_pcm = read_wav_as_pcm(args.input)
        print(f"[INFO] Read {len(input_pcm)} bytes from input WAV")
    except Exception as e:
        print(f"[ERROR] Failed to read input WAV: {e}")
        return 20
    
    # Run translation
    print(f"[INFO] Starting Gemini Live Translation...")
    bytes_sent, bytes_received, error_msg = asyncio.run(
        run_gemini_live_translation(
            api_key=api_key,
            input_pcm=input_pcm,
            output_pcm_path=args.output_pcm,
            chunk_ms=args.chunk_ms
        )
    )
    
    if error_msg:
        print(f"[ERROR] Translation failed: {error_msg}")
        return 40
    
    # Write output WAV
    try:
        with open(args.output_pcm, 'rb') as f:
            output_pcm = f.read()
        write_wav_from_pcm(args.output_wav, output_pcm, sample_rate=24000, channels=1, sample_width=2)
        print(f"[INFO] Wrote {len(output_pcm)} bytes to output WAV")
        
        # Validate output
        if validate_wav_header_metadata(args.output_wav, 24000, 1, 2):
            print("[INFO] Output WAV validated: 24kHz mono 16-bit")
        else:
            print("[WARN] Output WAV validation failed")
    except Exception as e:
        print(f"[ERROR] Failed to write output WAV: {e}")
        return 60
    
    print("[INFO] Translation complete")
    return 0


if __name__ == "__main__":
    sys.exit(main())
