#!/usr/bin/env python3
"""Generate test media fixtures for spike testing.

Creates a simple 16 kHz mono 16-bit WAV file with a sine wave tone.
This is useful for testing the spike script without requiring real audio.
"""
import argparse
import math
import wave
from pathlib import Path


def generate_sine_wave(
    duration_sec: float = 1.0,
    sample_rate: int = 16000,
    frequency_hz: float = 440.0,
    amplitude: float = 0.5
) -> bytes:
    """Generate a sine wave as raw PCM data.
    
    Args:
        duration_sec: Duration in seconds
        sample_rate: Sample rate in Hz
        frequency_hz: Frequency of sine wave in Hz
        amplitude: Amplitude (0.0 to 1.0)
    
    Returns:
        Raw PCM bytes (signed 16-bit little-endian)
    """
    num_samples = int(duration_sec * sample_rate)
    pcm_data = bytearray()
    
    for i in range(num_samples):
        t = i / sample_rate
        value = amplitude * math.sin(2 * math.pi * frequency_hz * t)
        # Convert to signed 16-bit integer
        sample = int(value * 32767)
        # Clamp to valid range
        sample = max(-32768, min(32767, sample))
        # Pack as little-endian signed 16-bit
        pcm_data.extend(sample.to_bytes(2, byteorder='little', signed=True))
    
    return bytes(pcm_data)


def create_test_wav(
    output_path: str,
    duration_sec: float = 1.0,
    sample_rate: int = 16000,
    frequency_hz: float = 440.0
) -> None:
    """Create a test WAV file with a sine wave.
    
    Args:
        output_path: Path to output WAV file
        duration_sec: Duration in seconds
        sample_rate: Sample rate in Hz
        frequency_hz: Frequency of sine wave in Hz
    """
    pcm_data = generate_sine_wave(duration_sec, sample_rate, frequency_hz)
    
    with wave.open(output_path, 'wb') as wf:
        wf.setframerate(sample_rate)
        wf.setnchannels(1)  # Mono
        wf.setsampwidth(2)  # 16-bit
        wf.writeframes(pcm_data)
    
    print(f"[INFO] Created test WAV: {output_path}")
    print(f"[INFO] Duration: {duration_sec}s, Sample rate: {sample_rate}Hz, Frequency: {frequency_hz}Hz")


def main():
    parser = argparse.ArgumentParser(
        description="Generate test media fixtures for spike testing"
    )
    parser.add_argument(
        "--output",
        default="fixtures/test_input.wav",
        help="Output path for test WAV file"
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=1.0,
        help="Duration in seconds (default: 1.0)"
    )
    parser.add_argument(
        "--frequency",
        type=float,
        default=440.0,
        help="Sine wave frequency in Hz (default: 440)"
    )
    parser.add_argument(
        "--sample-rate",
        type=int,
        default=16000,
        help="Sample rate in Hz (default: 16000)"
    )
    
    args = parser.parse_args()
    
    # Ensure output directory exists
    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    
    create_test_wav(
        str(output_path),
        duration_sec=args.duration,
        sample_rate=args.sample_rate,
        frequency_hz=args.frequency
    )


if __name__ == "__main__":
    main()
