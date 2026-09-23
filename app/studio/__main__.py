"""Main entry point for running the Web Studio UI server directly: python -m app.studio"""

import argparse
import sys
from pathlib import Path

from app.studio.server import run_studio_server


def main() -> None:
    parser = argparse.ArgumentParser(description="youtube-dub Local Web Studio Server")
    parser.add_argument("--port", "-p", type=int, default=8765, help="Port to bind (default: 8765)")
    parser.add_argument("--job-dir", type=Path, default=None, help="Base job directory (default: .dub)")
    parser.add_argument("--no-browser", action="store_true", help="Do not open browser automatically")
    args = parser.parse_args()

    run_studio_server(port=args.port, base_dir=args.job_dir, open_browser=not args.no_browser)


if __name__ == "__main__":
    main()
