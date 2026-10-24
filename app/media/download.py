"""Media ingestion and download via yt-dlp with URL validation and output scrubbing.

Contains pure command building, robust URL validation rejecting SSRF targets,
atomic download into an isolated temporary directory verified via probe_media,
and URL/stderr scrubbing helpers preventing credential and signed token leakage.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.errors import MediaDownloadError, UrlValidationError, YtDlpNotFoundError
from app.media.probe import probe_media
from app.util.process_manager import CancellationToken, JobCancelledError, SubprocessManager

logger = logging.getLogger("app.media.download")

DEFAULT_DOWNLOAD_TIMEOUT: float = 600.0  # 10 minutes timeout for yt-dlp download
MAX_URL_LENGTH: int = 2048

_URL_REGEX = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)


def find_ytdlp() -> Path:
    """Locate yt-dlp binary on system PATH or active environment.

    Raises YtDlpNotFoundError if yt-dlp is not found.
    """
    search_dirs: list[str] = []
    if sys.executable:
        search_dirs.append(str(Path(sys.executable).parent))
    venv_bin = Path(__file__).resolve().parent.parent.parent / ".venv" / "bin"
    if venv_bin.is_dir():
        search_dirs.append(str(venv_bin))

    env_path = os.environ.get("PATH", "")
    full_path = os.pathsep.join(search_dirs + ([env_path] if env_path else []))

    found = shutil.which("yt-dlp", path=full_path)
    if not found:
        raise YtDlpNotFoundError(
            "yt-dlp not found on PATH. Please install yt-dlp and ensure it is in your system PATH."
        )
    return Path(found)


def validate_source_url(url: str) -> str:
    """Validate and normalize a source media URL.

    Accepts only http and https schemes.
    Requires a non-empty host.
    Rejects:
      - Whitespace and control characters
      - Leading dash (-)
      - Embedded credentials (user:pass@)
      - localhost and .localhost domains
      - Loopback, private (RFC 1918), link-local, unspecified, multicast, and reserved IP literals
      - URLs exceeding MAX_URL_LENGTH (2048 chars)

    Strips the fragment and returns the normalized URL.
    """
    if not isinstance(url, str) or not url.strip():
        raise UrlValidationError("URL cannot be empty")

    if len(url) > MAX_URL_LENGTH:
        raise UrlValidationError(f"URL length exceeds maximum of {MAX_URL_LENGTH} characters")

    if re.search(r"[\s\x00-\x1f\x7f-\x9f]", url):
        raise UrlValidationError("URL contains whitespace or control characters")

    if url.startswith("-"):
        raise UrlValidationError("URL cannot start with a dash")

    parsed = urllib.parse.urlsplit(url)

    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise UrlValidationError(f"Invalid URL scheme '{parsed.scheme}'; only http and https are allowed")

    if parsed.username or parsed.password or ("@" in parsed.netloc):
        raise UrlValidationError("URL must not contain embedded credentials")

    hostname = parsed.hostname
    if not hostname:
        raise UrlValidationError("URL must include a valid host")

    host_clean = hostname.lower().strip(".")
    if not host_clean:
        raise UrlValidationError("URL must include a valid host")

    if host_clean == "localhost" or host_clean.endswith(".localhost"):
        raise UrlValidationError("Requests to localhost are forbidden")

    ip_str = host_clean.strip("[]")
    try:
        ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address | None = ipaddress.ip_address(ip_str)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if (
            ip_obj.is_loopback
            or ip_obj.is_private
            or ip_obj.is_link_local
            or ip_obj.is_unspecified
            or ip_obj.is_reserved
            or ip_obj.is_multicast
        ):
            raise UrlValidationError(
                f"Requests to private, loopback, or reserved IP addresses ({ip_str}) are forbidden"
            )
    else:
        # Reject integer or dotted-numeric host strings that failed ip_address parsing (e.g. invalid octals or ints)
        if re.match(r"^\d+(\.\d+)*$", host_clean):
            raise UrlValidationError(f"Numeric or malformed IP host '{host_clean}' is forbidden")

    # Normalize by stripping fragment and lowercasing scheme
    normalized = urllib.parse.urlunsplit((scheme, parsed.netloc, parsed.path, parsed.query, ""))
    return normalized


def redact_url(url: str) -> str:
    """Redact sensitive query parameters from a URL while preserving the YouTube 'v' id.

    Keeps scheme, netloc, path. Preserves the 'v' query parameter, masking all other
    query parameter values with '***'.
    """
    try:
        parsed = urllib.parse.urlsplit(url)
    except Exception:
        return url

    if not parsed.scheme or not parsed.netloc:
        return url

    pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    new_pairs: list[tuple[str, str]] = []
    for k, v in pairs:
        if k == "v":
            new_pairs.append((k, v))
        else:
            new_pairs.append((k, "***"))

    new_query = urllib.parse.urlencode(new_pairs, safe="*") if new_pairs else ""
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, new_query, ""))


def scrub_text(text: str) -> str:
    """Scrub URLs inside text (such as stderr or log lines), redacting query values except 'v'."""
    if not text:
        return text

    def _replace_match(m: re.Match[str]) -> str:
        raw = m.group(0)
        trailing = ""
        while raw and raw[-1] in ".,;:!?)'\"]":
            trailing = raw[-1] + trailing
            raw = raw[:-1]
        try:
            return redact_url(raw) + trailing
        except Exception:
            return raw + trailing

    return _URL_REGEX.sub(_replace_match, text)


def find_cookies_file() -> Path | None:
    """Find cookies file if specified in environment or present in standard locations."""
    env_path = os.environ.get("DUB_COOKIES_PATH") or os.environ.get("DUB_COOKIES_FILE")
    if env_path:
        p = Path(env_path).expanduser()
        if p.is_file():
            return p.resolve()
    for candidate in (
        Path(".dub/cookies.txt"),
        Path("cookies.txt"),
        Path.home() / ".dub" / "cookies.txt",
    ):
        if candidate.is_file():
            return candidate.resolve()
    return None


def find_cookies_browser() -> str | None:
    """Find browser name or profile for yt-dlp cookies extraction if configured."""
    browser = os.environ.get("DUB_COOKIES_FROM_BROWSER") or os.environ.get("DUB_COOKIES_BROWSER")
    if browser and browser.strip():
        return browser.strip()
    return None


def _format_download_error(scrubbed_err: str, returncode: int) -> str:
    base = f"yt-dlp download failed with exit code {returncode}: {scrubbed_err}"
    if any(
        token in scrubbed_err
        for token in (
            "confirm you’re not a bot",
            "confirm you're not a bot",
            "Use --cookies-from-browser",
            "Use --cookies",
            "Sign in to confirm",
        )
    ):
        base += (
            "\n\n[Action Required: YouTube Bot Verification]\n"
            "YouTube detected automated requests and requires authentication for this video.\n"
            "To fix this, provide cookies:\n"
            "1. Export your YouTube cookies (e.g. using the 'Get cookies.txt LOCALLY' browser extension) into 'cookies.txt' or '.dub/cookies.txt' in the project folder.\n"
            "2. Or set DUB_COOKIES_PATH=/path/to/cookies.txt in Web Studio Settings (.env).\n"
            "3. Or set DUB_COOKIES_FROM_BROWSER=chrome (or firefox, edge, brave) in Web Studio Settings (.env)."
        )
    return base


def build_ytdlp_command(
    binary: str | Path,
    url: str,
    work_dir: str | Path,
    *,
    cookies_path: str | Path | None = None,
    cookies_from_browser: str | None = None,
) -> list[str]:
    """Pure function returning argv list for yt-dlp execution."""
    out_template = str(Path(work_dir) / "%(title).100s.%(ext)s")
    cmd = [
        str(binary),
        "--ignore-config",
        "--no-playlist",
        "--merge-output-format",
        "mp4",
        "-f",
        "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b",
        "--restrict-filenames",
        "--no-warnings",
        "-o",
        out_template,
    ]

    if cookies_path:
        target_cookies = Path(cookies_path).resolve()
        if target_cookies.is_file():
            cmd.extend(["--cookies", str(target_cookies)])
    elif cookies_from_browser and cookies_from_browser.strip():
        cmd.extend(["--cookies-from-browser", cookies_from_browser.strip()])
    else:
        ambient_cookies = find_cookies_file()
        if ambient_cookies and ambient_cookies.is_file():
            cmd.extend(["--cookies", str(ambient_cookies)])
        else:
            browser = find_cookies_browser()
            if browser:
                cmd.extend(["--cookies-from-browser", browser])

    node_bin = shutil.which("node")
    if node_bin:
        cmd.extend(["--js-runtimes", f"node:{node_bin}", "--remote-components", "ejs:github"])
    else:
        deno_bin = shutil.which("deno")
        if deno_bin:
            cmd.extend(["--js-runtimes", f"deno:{deno_bin}", "--remote-components", "ejs:github"])

    cmd.extend(["--", url])
    return cmd


def download_media_url(
    url: str,
    target_dir_or_path: str | Path,
    *,
    job_id: str | None = None,
    cancel_token: CancellationToken | None = None,
    timeout: float = DEFAULT_DOWNLOAD_TIMEOUT,
    runner: Callable[..., Any] | None = None,
    cookies_path: str | Path | None = None,
    cookies_from_browser: str | None = None,
) -> Path:
    """Download media from a URL via yt-dlp into a private temp directory and atomically move to target.

    Validates URL before executing yt-dlp.
    Requires exactly one media output file, which is validated by probe_media before placement.
    On any failure or cancellation, cleans up temporary work directory and leaves no partial target.
    """
    valid_url = validate_source_url(url)
    binary = find_ytdlp()

    dest = Path(target_dir_or_path).resolve()
    if dest.suffix:
        target_file: Path | None = dest
        parent_dir = dest.parent
    else:
        target_file = None
        parent_dir = dest

    parent_dir.mkdir(parents=True, exist_ok=True)
    work_dir = parent_dir / f".tmp_dl_{uuid.uuid4().hex}"
    work_dir.mkdir(parents=True, exist_ok=True)

    cmd = build_ytdlp_command(
        binary,
        valid_url,
        work_dir,
        cookies_path=cookies_path,
        cookies_from_browser=cookies_from_browser,
    )
    effective_runner = runner or SubprocessManager.run_tracked

    logger.info("Executing yt-dlp download for %s into %s", redact_url(valid_url), work_dir)

    try:
        try:
            res = effective_runner(
                cmd,
                job_id=job_id,
                cancel_token=cancel_token,
                timeout=timeout,
            )
        except JobCancelledError:
            raise
        except subprocess.TimeoutExpired as exc:
            output_text = getattr(exc, "stderr", None) or getattr(exc, "output", None) or ""
            detail = f": {scrub_text(str(output_text))}" if output_text else ""
            raise MediaDownloadError(f"yt-dlp download timed out after {timeout}s{detail}") from exc
        except subprocess.CalledProcessError as exc:
            stderr_text = getattr(exc, "stderr", None) or getattr(exc, "output", None) or f"exit code {exc.returncode}"
            scrubbed_err = scrub_text(str(stderr_text))
            raise MediaDownloadError(_format_download_error(scrubbed_err, exc.returncode)) from exc
        except Exception as exc:
            if isinstance(exc, (MediaDownloadError, JobCancelledError)):
                raise
            raise MediaDownloadError(f"yt-dlp execution failed: {scrub_text(str(exc))}") from exc

        retcode = getattr(res, "returncode", 0)
        if retcode != 0:
            stderr_text = getattr(res, "stderr", None) or getattr(res, "stdout", None) or f"exit code {retcode}"
            scrubbed_err = scrub_text(str(stderr_text))
            raise MediaDownloadError(_format_download_error(scrubbed_err, retcode))

        # Check produced files in work directory
        produced = [p for p in work_dir.iterdir() if p.is_file()]
        if not produced:
            raise MediaDownloadError("yt-dlp completed successfully but produced no media file")
        if len(produced) > 1:
            names = ", ".join(p.name for p in produced)
            raise MediaDownloadError(f"yt-dlp produced multiple files ({names}); expected exactly one")

        downloaded_file = produced[0]

        # Verify media file with probe_media
        try:
            probe_media(downloaded_file)
        except Exception as probe_exc:
            raise MediaDownloadError(
                f"Downloaded media file failed probe validation: {scrub_text(str(probe_exc))}"
            ) from probe_exc

        # Atomically move into place
        if target_file is None:
            target_file = parent_dir / downloaded_file.name

        target_file.parent.mkdir(parents=True, exist_ok=True)
        os.replace(downloaded_file, target_file)
        return target_file

    finally:
        if work_dir.exists():
            shutil.rmtree(work_dir, ignore_errors=True)
