"""CLI entry point for video dubber."""

from __future__ import annotations

import argparse
import sys
from typing import Sequence


def create_parser() -> argparse.ArgumentParser:
    """Create the argument parser for the CLI."""
    parser = argparse.ArgumentParser(
        prog="dub",
        description="Video Dubber - Translate and dub video audio using Gemini AI",
    )

    parser.add_argument(
        "--input",
        type=str,
        required=False,
        help="Path to input video or audio file",
    )

    parser.add_argument(
        "--output",
        type=str,
        required=False,
        help="Path to output dubbed video file",
    )

    parser.add_argument(
        "--target-language",
        type=str,
        default="fa",
        help="Target language code (default: fa for Persian)",
    )

    parser.add_argument(
        "--model",
        type=str,
        default="gemini-3.5-live-translate-preview",
        help="Gemini model to use for translation",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Main CLI entry point.

    Args:
        argv: Command line arguments. If None, uses sys.argv[1:].

    Returns:
        Exit code (0 for success, non-zero for errors).
    """
    parser = create_parser()
    args = parser.parse_args(argv)

    # For now, just show help if no input/output provided
    # Actual processing will be implemented in later steps
    if args.input is None or args.output is None:
        parser.print_help()
        return 0

    # Placeholder for future implementation
    print(f"Would process: {args.input} -> {args.output}")
    print(f"Target language: {args.target_language}")
    print(f"Model: {args.model}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
