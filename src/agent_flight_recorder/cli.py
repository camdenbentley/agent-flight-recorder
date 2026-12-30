"""Command-line interface for agent-flight-recorder."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, List, Optional

from . import __version__
from .analysis import blame, diagnosis, file_summary, filter_events, replay_state
from .actions import path_matches
from .discovery import load_all, resolve
from .model import RecorderError, Session
from .render import (diagnosis_dict, details, event_line, export_session, full_time, header,
                     redact_session, render_diagnosis, render_files, render_sessions, safe,
                     state_text)


def nonnegative(value: str) -> int:
    try:
        n = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if n < 0:
        raise argparse.ArgumentTypeError("must be zero or greater")
    return n


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="agent-flight-recorder",
        description="Turn Claude Code and Codex CLI session logs into an offline, searchable timeline.",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", action="append", metavar="PATH",
                        help="search this file or directory instead of default locations (repeatable)")
    common.add_argument("--agent", choices=["auto", "claude", "codex"], default="auto",
                        help="select or force the log format (default: auto)")
    common.add_argument("--color", choices=["auto", "always", "never"], default="auto",
                        help="colorize terminal output (default: auto)")
    common.add_argument("--redact", action="store_true", help="mask common secrets in displayed or exported data")
    common.add_argument("--quiet", action="store_true", help="suppress parse warnings")

    filters = argparse.ArgumentParser(add_help=False)
    filters.add_argument("--type", action="append", metavar="TYPE",
                         help="event type; comma-separated or repeated (aliases: changes, messages, reads)")
    filters.add_argument("--path", default="", metavar="PATH", help="filter by file path, suffix, or glob")
    filters.add_argument("--grep", default="", metavar="REGEX", help="search messages, inputs, diffs, and output")
    filters.add_argument("--case-sensitive", action="store_true", help="make --grep case-sensitive")
    filters.add_argument("--errors-only", action="store_true", help="show only failed events")

    def command(name: str, help_text: str, session: bool = True, extra: Optional[List[Any]] = None):
        c = sub.add_parser(name, parents=[common] + (extra or []), help=help_text, description=help_text)
        if session:
            c.add_argument("session", help="session file, session ID, unique ID prefix, or 'latest'")
        return c

    def json_option(c):
        c.add_argument("--json", action="store_true", help="write JSON to stdout")

    c = command("sessions", "Discover and list recorded sessions, newest first.", session=False)
    c.add_argument("--project", default="", help="case-insensitive project path substring")
    c.add_argument("--errors-only", action="store_true", help="list only sessions with errors")
    c.add_argument("--limit", type=nonnegative, default=20, help="maximum sessions; 0 means all (default: 20)")
    c.add_argument("--full", action="store_true", help="show each session's title and source file")
    json_option(c)

    c = command("timeline", "Show a numbered timeline.", extra=[filters])
    c.add_argument("--verbose", "-v", action="store_true", help="show details, diffs, and output")
    c.add_argument("--include-metadata", action="store_true", help="include hidden bookkeeping and context records")
    c.add_argument("--limit", type=nonnegative, default=0, help="maximum events; 0 means all")
    c.add_argument("--width", type=nonnegative, default=None, help="line width; 0 means unlimited")
    json_option(c)

    c = command("files", "List every file touched in a session.")
    c.add_argument("--path", default="", help="filter by file path, suffix, or glob")
    c.add_argument("--changed", action="store_true", help="show only files that were changed")
    json_option(c)

    c = command("blame", "Find which sessions and steps changed a file.", session=False)
    c.add_argument("path", help="file path, path suffix, or glob")
    c.add_argument("--session", help="search only this session")
    c.add_argument("--project", default="", help="case-insensitive project path substring")
    c.add_argument("--include-failed", action="store_true", help="include failed change attempts")
    c.add_argument("--no-diff", action="store_true", help="omit diffs")
    c.add_argument("--limit", type=nonnegative, default=0, help="show only the latest N changes; 0 means all")
    json_option(c)

    c = command("replay", "Diagnose the first failure or replay a range of steps.")
    c.add_argument("--from", dest="start", type=nonnegative, metavar="N", help="first step to replay")
    c.add_argument("--to", dest="end", type=nonnegative, metavar="N", help="last step to replay")
    c.add_argument("--diagnose", action="store_true", help="show a failure and the changes before it")
    c.add_argument("--failure", type=nonnegative, metavar="N", help="diagnose the failure at step N")
    c.add_argument("--context", type=nonnegative, default=3, help="number of preceding edits to show (default: 3)")
    c.add_argument("--interactive", "-i", action="store_true", help="step through the session interactively")
    c.add_argument("--max-lines", type=nonnegative, default=40, help="maximum lines per detail section; 0 means all")
    json_option(c)

    c = command("export", "Export a session as Markdown, HTML, or JSON.", extra=[filters])
    c.add_argument("--format", choices=["md", "html", "json"], default=None,
                   help="export format (default: inferred from --output, otherwise md)")
    c.add_argument("-o", "--output", metavar="FILE", help="write to FILE instead of stdout")
    c.add_argument("--force", action="store_true", help="overwrite an existing output file, never the input")
    c.add_argument("--include-metadata", action="store_true", help="include hidden bookkeeping and context records")
    for name in ("timeline", "files", "replay", "export"):
        target = sub.choices[name]
        target.add_argument("--include-subagents", action="store_true",
                            help="merge Claude Code transcripts from <session>/subagents/ into this timeline")
        target.add_argument("--merge", action="append", default=[], metavar="SESSION",
                            help="merge another session, such as a resumed or forked session (repeatable)")
    return p


def dump(value: Any) -> None:
    print(json.dumps(value, indent=2, ensure_ascii=True))


def same_file(a: Path, b: Path) -> bool:
    try:
        if a.resolve() == b.resolve():
            return True
        return a.exists() and b.exists() and os.path.samefile(str(a), str(b))
    except OSError:
        return False


def save(path_value: str, content: str, source: str, force: bool) -> None:
    path = Path(path_value).expanduser()
    if same_file(path, Path(source)):
        raise RecorderError(f"{path}: refusing to overwrite the input session")
    if path.is_symlink():
        raise RecorderError(f"{path}: refusing to write through a symbolic link")
    if path.exists() and not force:
        raise RecorderError(f"{path}: already exists; use --force to overwrite")
    # Reports can contain private session data; create them readable only by the owner.
    data = content.encode("utf-8")
    if not force:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        return
    fd, temp = tempfile.mkstemp(prefix=".agent-flight-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
        os.replace(temp, str(path))
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def selected_events(s: Session, args: argparse.Namespace, include_metadata: bool = True):
    return filter_events(
        s, types=args.type, path=args.path, grep=args.grep, errors_only=args.errors_only,
        case_sensitive=args.case_sensitive,
        include_metadata=include_metadata and getattr(args, "include_metadata", False),
    )


def run(args: argparse.Namespace) -> int:
    color = args.color == "always" or (
        args.color == "auto" and sys.stdout.isatty() and not os.environ.get("NO_COLOR")
        and os.environ.get("TERM") != "dumb")

    def warn(message: str) -> None:
        if not args.quiet:
            print("warning: " + safe(message), file=sys.stderr)

    def prepare(s: Session) -> Session:
        s2 = redact_session(s) if args.redact else s
        for w in s2.warnings:
            warn(f"{s2.source}: {w}")
        return s2

    if args.command == "sessions":
        warnings: List[str] = []
        sessions = load_all(args.root, args.agent, warnings)
        for w in warnings:
            warn(w)
        if args.project:
            sessions = [s for s in sessions if args.project.lower() in s.project.lower()]
        if args.errors_only:
            sessions = [s for s in sessions if any(e.is_error for e in s.events)]
        if args.limit:
            sessions = sessions[:args.limit]
        sessions = [prepare(s) for s in sessions]
        if args.json:
            dump([s.summary() for s in sessions])
        else:
            print(render_sessions(sessions))
            if args.full:
                for s in sessions:
                    print(safe(f"\n{s.id}: {s.title}\n  {s.source}"))
        return 0

    if args.command == "blame":
        if args.session:
            sessions = [resolve(args.session, args.root, args.agent)]
        else:
            warnings = []
            sessions = load_all(args.root, args.agent, warnings)
            for w in warnings:
                warn(w)
        if args.project:
            sessions = [s for s in sessions if args.project.lower() in s.project.lower()]
        sessions = [prepare(s) for s in sessions]
        entries = blame(sessions, args.path, args.include_failed)
        if args.limit:
            entries = entries[-args.limit:]
        if args.no_diff:
            for entry in entries:
                entry["diff"] = ""
        if args.json:
            dump(entries)
        elif not entries:
            print(safe(f"No recorded changes to {args.path}."))
        else:
            blocks = []
            for entry in entries:
                status = f" [{entry['status']}]" if entry["status"] and entry["status"] != "ok" else ""
                block = safe(f"{full_time(entry['timestamp'])}  {entry['agent']} {entry['session']}  "
                             f"step {entry['step']}  {entry['action']}  {entry['path']}{status}")
                if entry["diff"]:
                    block += "\n" + "\n".join("    " + line for line in safe(entry["diff"]).splitlines())
                blocks.append(block)
            print("\n\n".join(blocks))
        return 0

    original = resolve(args.session, args.root, args.agent)
    merged_inputs: List[str] = []
    if getattr(args, "include_subagents", False) or getattr(args, "merge", []):
        from .merge import merge_sessions
        others = [resolve(x, args.root, args.agent) for x in args.merge]
        original = merge_sessions(original, args.include_subagents, others)
        merged_inputs = [x["source"] for x in original.merged_sources]
    s = prepare(original)

    if args.command == "timeline":
        events = selected_events(s, args)
        if args.limit:
            events = events[:args.limit]
        if args.json:
            dump([e.to_dict() for e in events])
            return 0
        print(header(s))
        print()
        width = args.width
        if width is None:
            width = shutil.get_terminal_size((120, 24)).columns if sys.stdout.isatty() else 120
        if not events:
            print("No matching events.")
        for idx, e in enumerate(events):
            if args.verbose:
                if idx:
                    print()
                print(details(e, color))
            else:
                print(event_line(e, color, width))
        return 0

    if args.command == "files":
        files = file_summary(s)
        if args.path:
            files = [f for f in files if path_matches(f["path"], args.path, s.project)]
        if args.changed:
            files = [f for f in files if f["writes"] or f["edits"] or f["deletes"]]
        if args.json:
            dump(files)
        else:
            print(render_files(files))
        return 0

    if args.command == "replay":
        return replay(s, args, color)

    if args.command == "export":
        fmt = args.format
        if not fmt:
            suffix = Path(args.output).suffix.lower() if args.output else ""
            fmt = {".md": "md", ".markdown": "md", ".html": "html", ".htm": "html", ".json": "json"}.get(suffix, "md")
        filtered = any([args.type, args.path, args.grep, args.errors_only, args.include_metadata])
        events = selected_events(s, args) if filtered else None
        content = export_session(s, fmt, events)
        if args.output:
            for extra_source in merged_inputs:
                if same_file(Path(args.output).expanduser(), Path(extra_source)):
                    raise RecorderError(f"{args.output}: refusing to overwrite the input session")
            save(args.output, content, original.source, args.force)
            print(f"Wrote {fmt} report to {safe(args.output)}", file=sys.stderr)
        else:
            sys.stdout.write(content)
        return 0
    raise RecorderError(f"unknown command: {args.command}")


def replay(s: Session, args: argparse.Namespace, color: bool) -> int:
    ranged = args.start is not None or args.end is not None
    if args.diagnose or args.failure is not None or (not ranged and not args.interactive):
        if ranged or args.interactive:
            raise RecorderError("diagnosis cannot be combined with a replay range or --interactive")
        d = diagnosis(s, failure=args.failure, context=args.context)
        if args.json:
            if d is None:
                dump(None)
            else:
                data = diagnosis_dict(d) or {}
                data["failure"] = d["failure"].to_dict()
                data["edits"] = [e.to_dict() for e in d["edits"]]
                dump(data)
        else:
            print(header(s))
            print()
            print(render_diagnosis(s, d, color, args.failure, args.max_lines))
        return 0

    total = len(s.events)
    start = args.start if args.start is not None else 1
    end = args.end if args.end is not None else total
    if total == 0:
        if args.json:
            dump({"events": [], "state": replay_state(s, 0)})
        else:
            print("This session has no events.")
        return 0
    if start < 1 or end < 1 or start > total or end > total:
        raise RecorderError(f"replay steps must be between 1 and {total}")
    if start > end:
        raise RecorderError("--from cannot be greater than --to")
    events = s.events[start - 1:end]
    if args.json:
        if args.interactive:
            raise RecorderError("--interactive cannot be combined with --json")
        dump({"events": [e.to_dict() for e in events], "state": replay_state(s, end)})
        return 0

    print(header(s))
    print("Replay shows recorded activity; it never executes commands or changes files.\n")
    if not args.interactive:
        for e in events:
            print(details(e, color, args.max_lines))
            print()
        print(state_text(replay_state(s, end)))
        return 0

    index = start - 1
    while 0 <= index < end:
        e = s.events[index]
        print(details(e, color, args.max_lines))
        print(state_text(replay_state(s, e.step)))
        if index + 1 >= end:
            break
        try:
            answer = input(f"[Enter] next  [b] back  [n] next failure  [N] jump to step  [q] quit ({e.step}/{end})> ")
        except EOFError:
            print()
            break
        answer = answer.strip().lower()
        if answer in ("q", "quit", "exit"):
            break
        if answer == "b":
            index = max(start - 1, index - 1)
        elif answer == "n":
            nxt = next((x.step for x in events if x.step > e.step and x.is_error), None)
            if nxt is not None:
                index = nxt - 1
            else:
                print("No later failures in this range.")
        elif answer.isdigit():
            n = int(answer)
            if start <= n <= end:
                index = n - 1
            else:
                print(f"Enter a step between {start} and {end}.")
        elif answer == "":
            index += 1
        else:
            print("Unknown command.")
        print()
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return run(args)
    except (RecorderError, OSError) as exc:
        print(f"agent-flight-recorder: error: {safe(str(exc))}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        try:
            sys.stdout = open(os.devnull, "w")
        except OSError:
            pass
        return 0


if __name__ == "__main__":
    sys.exit(main())
