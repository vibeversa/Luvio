"""Minimal structured logging setup."""

from __future__ import annotations

import logging
import sys


def setup_logging(level: str = "INFO") -> logging.Logger:
    """Set up and return a configured logger.

    Args:
        level: Log level string (DEBUG, INFO, WARNING, ERROR, CRITICAL).

    Returns:
        Configured logger instance.

    Note:
        This function does not log any secrets.
    """
    # Map string level to logging constant
    level_num = getattr(logging, level.upper(), logging.INFO)

    # Create or get the root logger for the app
    logger = logging.getLogger("app")
    logger.setLevel(level_num)

    # Clear existing handlers to avoid duplicates
    logger.handlers.clear()

    # Create console handler
    handler = logging.StreamHandler(sys.stdout)
    handler.setLevel(level_num)

    # Create formatter with timestamp, level, and message
    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    handler.setFormatter(formatter)

    # Add handler to logger
    logger.addHandler(handler)

    return logger
