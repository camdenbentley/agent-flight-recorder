"""Offline flight recorder for Claude Code and Codex session logs."""

__version__ = "0.2.0"

from .model import Event, FileAccess, RecorderError, Session
from .parser import load_session

__all__ = ["Event", "FileAccess", "RecorderError", "Session", "load_session", "__version__"]
