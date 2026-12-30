"""Normalized session and event data model."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

EVENT_TYPES = (
    "user_prompt", "assistant_message", "file_read", "file_write", "file_edit",
    "command", "tool_call", "error", "generic", "metadata",
)
CHANGE_TYPES = ("file_write", "file_edit")
CHANGE_ACTIONS = ("write", "edit", "delete")
MAX_OUTPUT = 4000
MAX_DETAIL = 20000


class RecorderError(Exception):
    """A user-facing error."""


def obj(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def arr(value: Any) -> List[Any]:
    return value if isinstance(value, list) else []


def string(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError, RecursionError):
        return "<unreadable value>"


def clip(value: str, limit: int = MAX_OUTPUT) -> str:
    if len(value) <= limit:
        return value
    marker = f"\n... [{len(value) - limit} characters truncated] ...\n"
    head = limit * 2 // 3
    tail = limit - head
    return value[:head] + marker + value[-tail:]


def text_of(value: Any, depth: int = 0) -> str:
    """Extract readable text from strings, content blocks and output objects."""
    if value is None or depth > 8:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(t for t in (text_of(v, depth + 1) for v in value) if t)
    if isinstance(value, dict):
        kind = value.get("type")
        if kind in ("image", "input_image", "image_url", "local_image"):
            return "[image]"
        for key in ("text", "output", "content", "message", "aggregated_output"):
            if key in value and value[key] is not None:
                return text_of(value[key], depth + 1)
        if "stdout" in value or "stderr" in value:
            return "\n".join(t for t in (text_of(value.get("stdout"), depth + 1),
                                         text_of(value.get("stderr"), depth + 1)) if t)
        return string(value)
    return string(value)


def integer(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"-?\d{1,9}", value.strip()):
        return int(value)
    return None


_TS = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[Tt ](\d{2}:\d{2}:\d{2})(?:[.,](\d+))?"
    r"(Z|z|[+-]\d{2}:?\d{2})?$"
)


def parse_time(value: Any) -> Optional[datetime]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            seconds = value / 1000 if abs(value) > 100_000_000_000 else value
            return datetime.fromtimestamp(seconds, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str):
        return None
    m = _TS.match(value.strip())
    if not m:
        return None
    date, clock, fraction, zone = m.groups()
    try:
        dt = datetime.strptime(date + " " + clock, "%Y-%m-%d %H:%M:%S")
        if fraction:
            dt = dt.replace(microsecond=int((fraction + "000000")[:6]))
        tz = timezone.utc
        if zone and zone not in ("Z", "z"):
            digits = zone[1:].replace(":", "")
            delta = timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
            tz = timezone(-delta if zone[0] == "-" else delta)
        return dt.replace(tzinfo=tz).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def timestamp(value: Any) -> Optional[str]:
    dt = parse_time(value)
    if dt is None:
        return None
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass
class FileAccess:
    path: str
    action: str  # read, write, edit, delete
    diff: str = ""


@dataclass
class Event:
    type: str
    summary: str = ""
    timestamp: Optional[str] = None
    step: int = 0
    line: int = 0
    tool: str = ""
    call_id: str = ""
    text: str = ""
    input: Any = None
    files: List[FileAccess] = field(default_factory=list)
    command: str = ""
    exit_code: Optional[int] = None
    output: str = ""
    status: str = ""  # "", pending, running, ok, error
    is_error: bool = False
    result_timestamp: Optional[str] = None
    sidechain: bool = False
    origin: str = ""
    origin_source: str = ""
    record_id: str = field(default="", repr=False)

    @property
    def paths(self) -> List[str]:
        return [f.path for f in self.files]

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data.pop("record_id", None)
        for name in ("origin", "origin_source"):
            if not data[name]:
                data.pop(name)
        return data


@dataclass
class Session:
    id: str
    agent: str
    source: str
    project: str = ""
    title: str = ""
    branch: str = ""
    version: str = ""
    events: List[Event] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    timestamps: List[str] = field(default_factory=list, repr=False)
    metadata: List[Event] = field(default_factory=list)
    merged_sources: List[Dict[str, Any]] = field(default_factory=list)

    def time_bounds(self):
        values = self.timestamps or [e.timestamp for e in self.events if e.timestamp]
        return (min(values), max(values)) if values else (None, None)

    def summary(self, upto: Optional[int] = None) -> Dict[str, Any]:
        events = self.events if upto is None else [e for e in self.events if e.step <= upto]
        start, end = self.time_bounds()
        if upto is not None:
            times = [e.timestamp for e in events if e.timestamp]
            if times:
                end = max(times)
            else:
                end = start
        a, b = parse_time(start), parse_time(end)
        duration = max(0.0, (b - a).total_seconds()) if a and b else 0.0
        counts: Dict[str, int] = {}
        for e in events:
            counts[e.type] = counts.get(e.type, 0) + 1
        data = {
            "id": self.id,
            "agent": self.agent,
            "source": self.source,
            "project": self.project,
            "title": self.title,
            "branch": self.branch,
            "version": self.version,
            "start": start,
            "end": end,
            "duration_seconds": round(duration, 3),
            "event_count": sum(1 for e in events if e.type != "metadata"),
            "record_count": len(events) + (len(self.metadata) if upto is None else 0),
            "errors": sum(1 for e in events if e.is_error),
            "counts": counts,
            "warnings": len(self.warnings),
        }
        if self.merged_sources:
            data["merged_sources"] = [dict(x) for x in self.merged_sources]
        return data

    def to_dict(self) -> Dict[str, Any]:
        return {"session": self.summary(), "events": [e.to_dict() for e in self.events],
                "metadata": [e.to_dict() for e in self.metadata],
                "warnings": list(self.warnings)}
