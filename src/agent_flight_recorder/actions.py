"""Extract file changes and shell actions from recorded tool inputs."""

from __future__ import annotations

import difflib
import fnmatch
import json
import posixpath
import re
import shlex
from typing import Any, List, Optional, Tuple
from urllib.parse import unquote, urlparse

from .model import FileAccess, MAX_DETAIL, arr, clip, obj, string

BS = chr(92)
BT = chr(96)


def _is_windows(path: str) -> bool:
    return bool(re.match(r"^[A-Za-z]:[/\\]", path)) or path.startswith(BS + BS)


def normalize_path(path: Any, project: str = "") -> str:
    if not isinstance(path, str) or not path:
        return ""
    if path.startswith("file://"):
        path = unquote(urlparse(path).path)
    project_win = bool(project) and _is_windows(project)
    if project_win:
        project = project.replace(BS, "/")
    if _is_windows(path) or (project_win and BS in path):
        path = path.replace(BS, "/")
    path = posixpath.normpath(path)
    if project:
        root = posixpath.normpath(project)
        if path == root:
            return "."
        prefix = root.rstrip("/") + "/"
        if path.startswith(prefix):
            return path[len(prefix):]
    return path


def path_matches(candidate: str, query: str, project: str = "") -> bool:
    """Match an exact path, a path-component suffix, or a glob."""
    if not query:
        return True
    c = candidate.replace(BS, "/")
    q = normalize_path(query, project) or query.replace(BS, "/")
    absolute = c if c.startswith("/") or not project else posixpath.join(project, c)
    if any(ch in q for ch in "*?["):
        return fnmatch.fnmatchcase(c, q) or fnmatch.fnmatchcase(absolute, q)
    if c == q or absolute == q:
        return True
    if q.startswith("/"):
        return False
    return c.endswith("/" + q) or absolute.endswith("/" + q)


def unified(path: str, old: str, new: str, partial: bool = False) -> str:
    if old == new:
        return ""
    a = old.splitlines()
    b = new.splitlines()
    # Bound the comparison for very large generated files.
    if len(a) + len(b) > 6000:
        return clip("\n".join(["--- a/" + path, "+++ b/" + path, "@@ large change @@"]
                              + ["-" + x for x in a[:200]] + ["+" + x for x in b[:200]]), MAX_DETAIL)
    lines = list(difflib.unified_diff(a, b, fromfile="a/" + path, tofile="b/" + path, lineterm="", n=3))
    if partial:
        compact: List[str] = []
        for x in lines:
            if x.startswith("@@"):
                x = "@@ recorded fragment @@"
            if compact and x == "@@ recorded fragment @@" and compact[-1] == x:
                continue
            compact.append(x)
        lines = compact
    return clip("\n".join(lines), MAX_DETAIL)


def added(path: str, content: str) -> str:
    return clip("\n".join(["--- /dev/null", "+++ b/" + path] + ["+" + x for x in content.splitlines()]), MAX_DETAIL)


def deleted(path: str, content: str = "") -> str:
    return clip("\n".join(["--- a/" + path, "+++ /dev/null"] + ["-" + x for x in content.splitlines()]), MAX_DETAIL)


def structured_diff(path: str, hunks: Any) -> str:
    out: List[str] = []
    for raw in arr(hunks):
        h = obj(raw)
        if not isinstance(h.get("lines"), list):
            continue
        out.append("@@ -{},{} +{},{} @@".format(
            string(h.get("oldStart", "?")), string(h.get("oldLines", "?")),
            string(h.get("newStart", "?")), string(h.get("newLines", "?"))))
        out.extend(string(x) for x in h["lines"])
    if not out:
        return ""
    return clip("\n".join(["--- a/" + path, "+++ b/" + path] + out), MAX_DETAIL)


_PATCH_HEAD = re.compile(r"^\*\*\* (Add File|Update File|Delete File): (.+)$")


def parse_patch(patch: str) -> List[FileAccess]:
    result: List[FileAccess] = []
    path: Optional[str] = None
    action = ""
    body: List[str] = []
    move = ""

    def flush() -> None:
        nonlocal path, body, move
        if path is not None:
            target = move or path
            if action == "write":
                diff = "\n".join(["--- /dev/null", "+++ b/" + path] + [x for x in body if x.startswith("+")])
            elif action == "delete":
                diff = deleted(path, "\n".join(x[1:] for x in body if x.startswith("-")))
            else:
                header = ["--- a/" + path, "+++ b/" + target]
                if move:
                    header.insert(0, "rename " + path + " -> " + move)
                diff = "\n".join(header + body)
            result.append(FileAccess(target, action, clip(diff, MAX_DETAIL)))
            if move and move != path:
                result.append(FileAccess(path, "delete", "rename " + path + " -> " + move))
        path, body, move = None, [], ""

    for line in patch.replace("\r\n", "\n").split("\n"):
        m = _PATCH_HEAD.match(line)
        if m:
            flush()
            action = {"Add File": "write", "Update File": "edit", "Delete File": "delete"}[m.group(1)]
            path = m.group(2).strip()
        elif line.strip() in ("*** End Patch", "*** Begin Patch"):
            flush()
        elif path is not None:
            if line.startswith("*** Move to: "):
                move = line[len("*** Move to: "):].strip()
            else:
                body.append(line)
    flush()
    while len(result) and result[-1].diff.endswith("\n"):
        break
    for f in result:
        f.diff = f.diff.rstrip("\n")
    return result


def recorded_changes(changes: Any) -> List[FileAccess]:
    items: List[Tuple[Any, Any]] = []
    if isinstance(changes, dict):
        items = list(changes.items())
    elif isinstance(changes, list):
        for c in changes:
            c = obj(c)
            items.append((c.get("path"), c))
    result: List[FileAccess] = []
    for p, raw in items:
        c = obj(raw)
        if not isinstance(p, str) or not p:
            continue
        kind = string(c.get("type") or c.get("kind"))
        if kind == "add":
            result.append(FileAccess(p, "write", added(p, string(c.get("content")))))
        elif kind == "delete":
            result.append(FileAccess(p, "delete", deleted(p, string(c.get("content")))))
        else:
            move = c.get("move_path") or c.get("movePath")
            target = move if isinstance(move, str) and move else p
            diff = string(c.get("unified_diff") or c.get("unifiedDiff") or c.get("diff"))
            if diff and not diff.startswith("--- "):
                diff = "--- a/" + p + "\n+++ b/" + target + "\n" + diff.rstrip("\n")
            if target != p:
                diff = "rename " + p + " -> " + target + ("\n" + diff if diff else "")
            result.append(FileAccess(target, "edit", clip(diff, MAX_DETAIL)))
            if target != p:
                result.append(FileAccess(p, "delete", "rename " + p + " -> " + target))
    return result


def command_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = [string(x) for x in value]
        if len(parts) == 3 and posixpath.basename(parts[0]) in ("sh", "bash", "zsh", "dash", "fish") \
                and parts[1] in ("-c", "-lc", "-ic", "-ilc"):
            return parts[2]
        return shlex.join(parts) if hasattr(shlex, "join") else " ".join(shlex.quote(p) for p in parts)
    return ""


def shell_reads(command: str) -> List[str]:
    """Conservatively infer files read by simple shell commands."""
    result: List[str] = []
    if not command or "<<" in command:
        return result
    for segment in re.split(r"\s*(?:&&|\|\||;|\n)\s*", command):
        try:
            lexer = shlex.shlex(segment, posix=True, punctuation_chars="|<>&")
            lexer.whitespace_split = True
            tokens = list(lexer)
        except ValueError:
            continue
        if "|" in tokens:
            tokens = tokens[:tokens.index("|")]
        if not tokens or any(t and set(t) <= set("|<>&") for t in tokens):
            continue
        name = posixpath.basename(tokens[0])
        args = tokens[1:]
        files: List[str] = []
        if name in ("cat", "less", "more", "nl", "bat"):
            files = [a for a in args if not a.startswith("-")]
        elif name in ("head", "tail"):
            skip = False
            for a in args:
                if skip:
                    skip = False
                elif a in ("-n", "-c", "--lines", "--bytes"):
                    skip = True
                elif not a.startswith("-"):
                    files.append(a)
        elif name == "sed" and len(args) >= 2:
            if any(a.startswith("-i") or a == "--in-place" for a in args):
                continue
            has_script = False
            i = 0
            while i < len(args):
                a = args[i]
                if a in ("-e", "-f", "--expression", "--file"):
                    i += 1
                    has_script = True
                elif not a.startswith("-"):
                    files.append(a)
                i += 1
            if not has_script and files:
                files = files[1:]
        for f in files:
            if f and not any(ch in f for ch in ("$", BT, "*", "?", "<", ">")) and f not in result:
                result.append(f)
    return result


def shell_patch(command: str) -> str:
    """Return a patch only when a shell command actually invokes apply_patch."""
    if "*** Begin Patch" not in command:
        return ""
    first = command.split("*** Begin Patch", 1)[0]
    if not re.search(r"(^|[\s;&|/'\"])(apply_patch|applypatch)([\s'\"]|$)", first):
        return ""
    return command[command.index("*** Begin Patch"):]


def _read_js_string(src: str, start: int) -> Tuple[int, Optional[str]]:
    """Read a JS string at start. Return (end index, decoded value or None)."""
    quote = src[start]
    i = start + 1
    out: List[str] = []
    dynamic = False
    escapes = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "v": "\v", "0": "\0", "\n": ""}
    while i < len(src):
        ch = src[i]
        if ch == quote:
            return i + 1, None if dynamic else "".join(out)
        if quote == BT and src.startswith("$" + "{", i):
            dynamic = True
        if ch == BS and i + 1 < len(src):
            e = src[i + 1]
            i += 2
            if e == "u" and src[i:i + 1] == "{":
                end = src.find("}", i + 1)
                digits = src[i + 1:end] if end >= 0 else ""
                i = end + 1 if end >= 0 else len(src)
                try:
                    out.append(chr(int(digits, 16)))
                except (ValueError, OverflowError):
                    dynamic = True
            elif e in ("u", "x"):
                width = 4 if e == "u" else 2
                digits = src[i:i + width]
                i += width
                try:
                    out.append(chr(int(digits, 16)))
                except ValueError:
                    dynamic = True
            else:
                out.append(escapes.get(e, e))
            continue
        out.append(ch)
        i += 1
    return len(src), None


def code_mode_calls(script: str) -> Tuple[List[Tuple[str, Any]], int]:
    """Statically extract literal tool calls from a Codex code-mode script.

    Returns (extracted calls, total number of tool invocations seen). Nothing is executed.
    """
    masked = list(script)
    i = 0
    while i < len(script):
        if script[i] in ("'", '"', BT):
            end, _ = _read_js_string(script, i)
            for j in range(i + 1, max(i + 1, end - 1)):
                masked[j] = " "
            i = end
        else:
            i += 1
    mask = "".join(masked)
    matches = list(re.finditer(r"\btools\.([A-Za-z_][A-Za-z0-9_]*)\s*\(", mask))
    calls: List[Tuple[str, Any]] = []

    def skip_ws(pos: int) -> int:
        while pos < len(script) and script[pos].isspace():
            pos += 1
        return pos

    for m in matches:
        name = m.group(1)
        pos = skip_ws(m.end())
        if pos >= len(script):
            continue
        if script[pos] in ("'", '"', BT) and name in ("apply_patch", "exec_command", "shell"):
            end, value = _read_js_string(script, pos)
            rest = skip_ws(end)
            if value is not None and rest < len(script) and script[rest] == ")":
                calls.append((name, value if name == "apply_patch" else {"cmd": value}))
        elif script[pos] == "{":
            depth = 0
            close = -1
            for j in range(pos, len(script)):
                if mask[j] == "{":
                    depth += 1
                elif mask[j] == "}":
                    depth -= 1
                    if depth == 0:
                        close = j
                        break
            if close < 0:
                continue
            try:
                whole = json.loads(script[pos:close + 1])
                if isinstance(whole, dict):
                    calls.append((name, whole))
                    continue
            except (ValueError, RecursionError):
                pass
            args: dict = {}
            j = pos + 1
            level = 1
            expect_key = True
            while j < close:
                ch = script[j]
                if level == 1 and expect_key and not ch.isspace():
                    expect_key = False
                    km = re.match(r"""(?:["']?)([A-Za-z_][A-Za-z0-9_]*)(?:["']?)\s*:""", script[j:close])
                    if km:
                        k = skip_ws(j + km.end())
                        if k < close and script[k] in ("'", '"', BT):
                            end, value = _read_js_string(script, k)
                            after = skip_ws(end)
                            if value is not None and after <= close and script[after] in (",", "}"):
                                args[km.group(1)] = value
                            j = end
                            continue
                if ch in ("'", '"', BT):
                    j = _read_js_string(script, j)[0]
                    continue
                if ch in "{[(":
                    level += 1
                elif ch in "}])":
                    level -= 1
                elif ch == "," and level == 1:
                    expect_key = True
                j += 1
            if args:
                calls.append((name, args))
    return calls, len(matches)


def find_patch(value: Any) -> str:
    if isinstance(value, str):
        return value if "*** Begin Patch" in value else ""
    if isinstance(value, list):
        return find_patch(command_text(value))
    d = obj(value)
    for key in ("input", "patch", "command", "cmd", "raw"):
        if key in d:
            found = find_patch(d[key])
            if found:
                return found
    return ""
