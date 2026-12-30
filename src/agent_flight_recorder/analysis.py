"""Filtering, file histories, replay state, and failure diagnosis."""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Sequence

from .actions import path_matches
from .model import CHANGE_ACTIONS, EVENT_TYPES, Event, RecorderError, Session, obj, string

ALIASES = {
    "changes": ["file_write", "file_edit"],
    "messages": ["user_prompt", "assistant_message"],
    "reads": ["file_read"],
}
STATE_TODO_TOOLS = ("todowrite", "update_plan")


def parse_types(values: Optional[Sequence[str]]) -> List[str]:
    result: List[str] = []
    for value in values or []:
        for part in value.split(","):
            part = part.strip()
            if not part:
                continue
            if part in ALIASES:
                result.extend(ALIASES[part])
            elif part in EVENT_TYPES:
                result.append(part)
            else:
                raise RecorderError(f"unknown event type {part!r}; choose from: "
                                    + ", ".join(list(EVENT_TYPES) + list(ALIASES)))
    return result


def haystack(e: Event) -> str:
    parts = [e.type, e.summary, e.tool, e.text, e.command, e.output, string(e.input)]
    for f in e.files:
        parts.extend([f.path, f.diff])
    return "\n".join(parts)


def filter_events(s: Session, types: Optional[Sequence[str]] = None, path: str = "",
                  grep: str = "", errors_only: bool = False, case_sensitive: bool = False,
                  include_metadata: bool = False, start: Optional[int] = None,
                  end: Optional[int] = None) -> List[Event]:
    wanted = parse_types(types)
    pattern = None
    if grep:
        try:
            pattern = re.compile(grep, 0 if case_sensitive else re.IGNORECASE)
        except re.error as exc:
            raise RecorderError(f"invalid --grep regular expression: {exc}") from exc
    source = list(s.events)
    if (include_metadata or "metadata" in wanted) and s.merged_sources:
        from .merge import chronological
        combined = chronological([list(enumerate(s.events)), list(enumerate(s.metadata))])
        source = combined
    elif (include_metadata or "metadata" in wanted):
        # Insert metadata by source line while preserving the order of visible events.
        merged: List[Event] = []
        meta = sorted(s.metadata, key=lambda e: e.line)
        i = 0
        for e in source:
            while i < len(meta) and meta[i].line < e.line:
                merged.append(meta[i])
                i += 1
            merged.append(e)
        merged.extend(meta[i:])
        source = merged
    result = []
    for e in source:
        if e.type == "metadata":
            if wanted and "metadata" not in wanted:
                continue
            if start is not None or end is not None:
                continue
        if wanted and e.type not in wanted:
            continue
        if errors_only and not e.is_error:
            continue
        if path:
            matched = any(path_matches(f.path, path, s.project) for f in e.files)
            if not matched and e.type == "tool_call":
                scope = obj(e.input).get("path") or obj(e.input).get("file_path")
                if isinstance(scope, str):
                    matched = path_matches(scope, path, s.project) or (
                        bool(s.project) and path_matches(scope.replace(s.project.rstrip("/") + "/", "", 1), path))
            if not matched:
                continue
        if pattern and not pattern.search(haystack(e)):
            continue
        if start is not None and e.step < start:
            continue
        if end is not None and e.step > end:
            continue
        result.append(e)
    return result


def file_summary(s: Session, upto: Optional[int] = None) -> List[Dict[str, Any]]:
    files: Dict[str, Dict[str, Any]] = {}
    for e in s.events:
        if upto is not None and e.step > upto:
            break
        seen = set()
        for f in e.files:
            entry = files.setdefault(f.path, {
                "path": f.path, "reads": 0, "writes": 0, "edits": 0, "deletes": 0,
                "failed": 0, "first_step": e.step, "last_step": e.step,
            })
            entry["last_step"] = e.step
            key = (f.path, f.action)
            if key in seen:
                continue
            seen.add(key)
            if e.is_error:
                entry["failed"] += 1
            elif f.action == "read":
                entry["reads"] += 1
            elif f.action == "write":
                entry["writes"] += 1
            elif f.action == "delete":
                entry["deletes"] += 1
            else:
                entry["edits"] += 1
    return sorted(files.values(), key=lambda x: (x["first_step"], x["path"]))


def blame(sessions: Iterable[Session], path: str, include_failed: bool = False) -> List[Dict[str, Any]]:
    result = []
    for s in sessions:
        for e in s.events:
            if e.is_error and not include_failed:
                continue
            for f in e.files:
                if f.action in CHANGE_ACTIONS and path_matches(f.path, path, s.project):
                    result.append({
                        "session": s.id, "agent": s.agent, "source": s.source, "project": s.project,
                        "step": e.step, "timestamp": e.timestamp, "path": f.path, "action": f.action,
                        "tool": e.tool, "status": e.status, "diff": f.diff,
                    })
    result.sort(key=lambda x: x["timestamp"] or "")
    return result


def diagnosis(s: Session, failure: Optional[int] = None, context: int = 3,
              before_step: Optional[int] = None) -> Optional[Dict[str, Any]]:
    failures = [e for e in s.events if e.is_error and (before_step is None or e.step <= before_step)]
    if failure is not None:
        chosen = next((e for e in s.events if e.step == failure), None)
        if chosen is None or not chosen.is_error:
            raise RecorderError(f"step {failure} is not a recorded failure")
    else:
        chosen = failures[0] if failures else None
    if chosen is None:
        return None
    previous = [e for e in s.events if e.step < chosen.step]
    changes = [e for e in previous if any(f.action in CHANGE_ACTIONS for f in e.files)]
    # Prefer the most recent edits since the latest user prompt, but fall back to earlier edits.
    prompt = next((e for e in reversed(previous) if e.type == "user_prompt"), None)
    recent = [e for e in changes if prompt is None or e.step > prompt.step]
    if not recent:
        recent = changes
    suspects = recent[-context:] if context > 0 else []
    preceding = previous[-context:] if context > 0 else []
    later = [e for e in failures if e.step > chosen.step]
    recovery = None
    for e in s.events:
        if e.step <= chosen.step or e.status != "ok":
            continue
        if chosen.type == "command" and e.type == "command" and e.command == chosen.command:
            recovery = e.step
            break
        if chosen.type in ("file_write", "file_edit") and e.type == chosen.type and e.paths == chosen.paths:
            recovery = e.step
            break
        if chosen.type in ("tool_call", "file_read") and e.type == chosen.type and e.tool == chosen.tool \
                and e.summary == chosen.summary:
            recovery = e.step
            break
    return {
        "failure": chosen,
        "prompt": prompt,
        "edits": suspects,
        "preceding": preceding,
        "later_failures": later,
        "recovered_at": recovery,
    }


def replay_state(s: Session, upto: int) -> Dict[str, Any]:
    events = [e for e in s.events if e.step <= upto]
    files = file_summary(s, upto)
    commands = [e for e in events if e.type == "command"]
    prompt = next((e for e in reversed(events) if e.type == "user_prompt"), None)
    todos = next((e for e in reversed(events) if e.tool.lower() in STATE_TODO_TOOLS and not e.is_error), None)
    return {
        "step": upto,
        "files_read": sum(1 for f in files if f["reads"]),
        "files_changed": [f["path"] for f in files if f["writes"] or f["edits"] or f["deletes"]],
        "commands": len(commands),
        "failed_steps": [e.step for e in events if e.is_error],
        "pending_steps": [e.step for e in events if e.status in ("pending", "running")],
        "last_prompt": prompt.text if prompt else "",
        "todos": todos.text if todos else "",
    }
