"""Combine a session with its subagent transcripts or other selected sessions."""
from __future__ import annotations

import copy
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Sequence, Tuple

from .actions import normalize_path
from .model import Event, RecorderError, Session, parse_time
from .parser import load_session


def stem(path: Path) -> str:
    name = path.name
    for suffix in (".jsonl.gz", ".jsonl"):
        if name.endswith(suffix):
            return name[:-len(suffix)]
    return name


def is_subagent_file(path: Path) -> bool:
    """Claude Code stores subagents in <session>/subagents/ (sometimes nested further)."""
    for parent in Path(path).parents:
        if parent.name == "subagents":
            owner = parent.parent
            for suffix in (".jsonl", ".jsonl.gz"):
                if owner.parent.joinpath(owner.name + suffix).is_file():
                    return True
    return False


def subagent_files(session: Session) -> List[Path]:
    source = Path(session.source)
    directory = source.parent / stem(source) / "subagents"
    if directory.is_symlink() or not directory.is_dir():
        return []
    found: List[Path] = []
    for base, dirs, files in os.walk(str(directory), followlinks=False):
        dirs.sort()
        for name in sorted(files):
            p = Path(base) / name
            if name.endswith((".jsonl", ".jsonl.gz")) and p.is_file() and not p.is_symlink():
                found.append(p)
    return found


def chronological(groups: Sequence[Sequence[Tuple[int, Event]]]) -> List[Event]:
    """Stable chronological merge; undated events stay next to preceding events."""
    entries = []
    for group_index, group in enumerate(groups):
        current = None
        known = [parse_time(e.timestamp) for _, e in group if e.timestamp]
        known = [t for t in known if t is not None]
        fallback = known[0] if known else None
        for position, (_, event) in enumerate(group):
            t = parse_time(event.timestamp) if event.timestamp else None
            if t is not None:
                current = t if current is None or t >= current else current
            effective = current if current is not None else fallback
            entries.append((effective, group_index, position, event))
    zero = datetime.min.replace(tzinfo=timezone.utc)
    entries.sort(key=lambda x: (x[0] or zero, x[1], x[2]))
    return [x[3] for x in entries]


def _key(e: Event) -> Tuple[str, str]:
    return (e.record_id, e.type) if e.record_id else ("", "")


def merge_sessions(base: Session, include_subagents: bool = False,
                   others: Sequence[Session] = ()) -> Session:
    """Return a new merged session without changing the input sessions."""
    result = copy.deepcopy(base)
    collected: List[Tuple[str, Session, bool]] = []
    seen_files = {str(Path(base.source).resolve())}

    def add_children(parent: Session) -> None:
        if not include_subagents or parent.agent != "claude":
            return
        directory = Path(parent.source).parent / stem(Path(parent.source)) / "subagents"
        for p in subagent_files(parent):
            key = str(p.resolve())
            if key in seen_files:
                continue
            seen_files.add(key)
            try:
                child = load_session(p, agent="claude")
            except RecorderError as exc:
                result.warnings.append(str(exc))
                continue
            rel = p.relative_to(directory)
            label = str(rel)
            for suffix in (".jsonl.gz", ".jsonl"):
                if label.endswith(suffix):
                    label = label[:-len(suffix)]
                    break
            collected.append((label, child, True))

    queue = [base] + list(others)
    for index, item in enumerate(queue):
        if index:
            key = str(Path(item.source).resolve())
            if key in seen_files:
                continue
            seen_files.add(key)
            collected.append((item.id, copy.deepcopy(item), False))
            add_children(item)
        else:
            add_children(item)

    if not collected:
        return result

    # Ensure labels are unique even when two resumed sessions share an ID.
    used = set()
    sources = []
    for label, child, is_child in collected:
        unique = label
        n = 2
        while unique in used:
            unique = f"{label}-{n}"
            n += 1
        used.add(unique)
        sources.append((unique, child, is_child))

    def merge_lists(field_name: str) -> List[Event]:
        seen = {}
        first: List[Event] = []

        def register(e: Event, owner: int, target: List[Event]) -> None:
            k = _key(e)
            if k[0] and k in seen:
                previous_owner, previous_index = seen[k]
                if previous_owner != owner:
                    previous = (first if previous_owner == 0 else groups[previous_owner - 1])[previous_index]
                    # A later copy of a resumed session can contain the completed result.
                    if (e.status in ("ok", "error") and previous.status in ("", "pending", "running")) or (
                            e.is_error and not previous.is_error):
                        previous.output = e.output
                        previous.exit_code = e.exit_code
                        previous.status = e.status
                        previous.is_error = e.is_error
                        previous.result_timestamp = e.result_timestamp
                    return
            if k[0]:
                seen.setdefault(k, (owner, len(target)))
            target.append(e)

        groups: List[List[Event]] = []
        for e in getattr(result, field_name):
            register(e, 0, first)
        return_groups = [first]
        for index, (label, child, is_child) in enumerate(sources, 1):
            group: List[Event] = []
            groups.append(group)
            for e in getattr(child, field_name):
                e.origin = label
                e.origin_source = child.source
                if is_child:
                    e.sidechain = True
                if child.project and result.project and child.project != result.project:
                    for f in e.files:
                        if f.path and not f.path.startswith("/") and not (len(f.path) > 1 and f.path[1] == ":"):
                            absolute = child.project.rstrip("/") + "/" + f.path
                            f.path = normalize_path(absolute, result.project)
                elif result.project:
                    for f in e.files:
                        f.path = normalize_path(f.path, result.project)
                register(e, index, group)
            return_groups.append(group)
        return chronological([[(i, e) for i, e in enumerate(g)] for g in return_groups])

    result.events = merge_lists("events")
    result.metadata = merge_lists("metadata")
    for i, e in enumerate(result.events, 1):
        e.step = i

    timestamps = list(result.timestamps or [e.timestamp for e in base.events if e.timestamp])
    for label, child, is_child in sources:
        timestamps.extend(child.timestamps or [e.timestamp for e in child.events if e.timestamp])
        result.warnings.extend(f"{label}: {w}" for w in child.warnings)
        result.merged_sources.append({
            "label": label,
            "kind": "subagent" if is_child else "session",
            "source": child.source,
            "events": len(child.events),
        })
    result.timestamps = timestamps
    return result
