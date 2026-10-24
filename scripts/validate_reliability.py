#!/usr/bin/env python3
import argparse
import json
import subprocess
import sys
import time
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description="Validate dubbing reliability")
    parser.add_argument("--input", type=Path, required=True, help="Input MP4 file")
    parser.add_argument("--output", type=Path, required=True, help="Output MP4 file")
    parser.add_argument("--label", type=str, required=True, help="Label for the validation report")

    args = parser.parse_args()

    if not args.input.exists():
        print(f"Error: Input file does not exist: {args.input}", file=sys.stderr)
        sys.exit(1)

    start_time = time.time()

    try:
        cmd = [sys.executable, "dub.py", "--input", str(args.input), "--output", str(args.output)]
        result = subprocess.run(cmd, capture_output=True, text=True)
        end_time = time.time()
        wall_clock_time = end_time - start_time

        report = {
            "label": args.label,
            "input_file": str(args.input),
            "output_file": str(args.output),
            "wall_clock_seconds": wall_clock_time,
            "success": result.returncode == 0,
            "exit_code": result.returncode,
            "timestamp": time.time(),
        }

        output_dir = Path("docs/validation")
        output_dir.mkdir(parents=True, exist_ok=True)
        report_path = output_dir / f"{args.label}.json"
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)

        print(f"Validation report written to: {report_path}")
        sys.exit(result.returncode)

    except Exception as e:
        print(f"Error during validation: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
