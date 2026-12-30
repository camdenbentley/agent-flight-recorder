"""Locate and select locally stored agent sessions."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from .model import RecorderError, Session
from .parser import load_session


def default_roots() -> List[Path]:
    home = Path.home()
    claude = os.environ.get("CLAUDE_CONFIG_DIR")
    codex = os.environ.get("CODEX_HOME")
    claude_dirs = [Path(x).expanduser() for x in claude.split(os.pathsep) if x] if claude else [home / ".claude"]
    codex_dir = Path(codex).expanduser() if codex else home / ".codex"
    roots = [d / "projects" for d in claude_dirs]
    roots.extend([codex_dir / "sessions", codex_dir / "archived_sessions"])
    return roots


def is_log(path: Path) -> bool:
    return path.name.endswith((".jsonl", ".jsonl.gz"))


def discover(roots: Optional[Sequence[str]] = None) -> List[Path]:
    """Find session files. Explicit roots must exist; missing default roots are ignored."""
    explicit = bool(roots)
    chosen = [Path(r).expanduser() for r in roots] if roots else default_roots()
    found: Dict[str, Path] = {}

    def add(path: Path) -> None:
        try:
            key = str(path.resolve())
        except OSError:
            key = str(path.absolute())
        found.setdefault(key, path)

    for root in chosen:
        if root.is_file():
            add(root)
        elif root.is_dir():
            for directory, dirs, files in os.walk(str(root), followlinks=False):
                dirs.sort()
                dirs[:] = [d for d in dirs if d not in (".git", "__pycache__", "node_modules")]
                for name in sorted(files):
                    p = Path(directory) / name
                    if is_log(p) and p.is_file():
                        add(p)
        elif explicit:
            raise RecorderError(f"{root}: no such file or directory")
    return list(found.values())


def load_all(roots: Optional[Sequence[str]] = None, agent: str = "auto",
             warnings: Optional[List[str]] = None) -> List[Session]:
    sessions: List[Session] = []
    for path in discover(roots):
        try:
            s = load_session(path)
        except RecorderError as exc:
            if warnings is not None:
                warnings.append(str(exc))
            continue
        if s.agent == "unknown" and not s.events:
            continue
        if roots is None or not roots:
            if s.agent == "unknown":
                continue
        if agent != "auto" and s.agent != agent:
            continue
        sessions.append(s)
    sessions.sort(key=lambda s: (s.time_bounds()[0] or "", s.source), reverse=True)
    return sessions


def is_explicit_path(selector: str) -> bool:
    return (selector.endswith((".jsonl", ".jsonl.gz")) or selector.startswith(("/", "./", "../", "~", ".\\"))
            or os.sep in selector)


def resolve(selector: str, roots: Optional[Sequence[str]] = None, agent: str = "auto") -> Session:
    """Resolve a file path, 'latest', a session ID, or a unique ID prefix."""
    p = Path(selector).expanduser()
    try:
        exists = p.is_file()
    except OSError:
        exists = False
    if exists:
        return load_session(p, agent=agent)
    if is_explicit_path(selector):
        raise RecorderError(f"{selector}: no such session file")

    candidates: List[Tuple[Path, Session]] = []
    # Parse discovered files because Claude IDs and Codex IDs live inside the logs.
    for path in discover(roots):
        try:
            s = load_session(path, agent=agent if agent != "auto" else "auto")
        except RecorderError:
            continue
        if s.agent != "unknown" or s.events:
            candidates.append((path, s))
    sessions = [s for _, s in candidates]
    if agent != "auto":
        sessions = [s for s in sessions if s.agent == agent]
    if selector == "latest":
        from .merge import is_subagent_file
        known = [s for s in sessions if s.agent != "unknown"]
        if not known:
            raise RecorderError("no sessions found; pass a session file or --root DIR")
        main_sessions = [s for s in known if not (s.agent == "claude" and is_subagent_file(Path(s.source)))]
        known = main_sessions or known
        return max(known, key=lambda s: (s.time_bounds()[1] or s.time_bounds()[0] or "", s.source))

    from .merge import is_subagent_file, stem
    exact = [s for s in sessions if s.id == selector or Path(s.source).name in
             (selector, selector + ".jsonl", selector + ".jsonl.gz")]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        # The parent and its subagents share a sessionId; prefer the transcript
        # whose own filename identifies the requested session.
        own = [s for s in exact if stem(Path(s.source)) == selector or
               (not is_subagent_file(Path(s.source)) and s.id == selector)]
        named = [s for s in exact if Path(s.source).name in
                 (selector, selector + ".jsonl", selector + ".jsonl.gz")]
        if len(named) == 1:
            return named[0]
        if len(own) == 1:
            return own[0]
    matches = exact or [s for s in sessions if s.id.startswith(selector)]
    if not exact and len(matches) > 1:
        main_matches = [s for s in matches if not (s.agent == "claude" and is_subagent_file(Path(s.source)))]
        if len(main_matches) == 1 and all(
                s.id == main_matches[0].id for s in matches):
            matches = main_matches
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        listing = "\n".join(f"  {s.id}  {s.source}" for s in matches[:10])
        raise RecorderError(f"ambiguous session {selector!r}; use one of these file paths:\n{listing}")
    raise RecorderError(f"session {selector!r} not found; run 'agent-flight-recorder sessions' or pass a file path")
