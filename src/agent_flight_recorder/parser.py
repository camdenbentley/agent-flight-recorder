"""Defensive parsers for Claude Code transcripts and Codex CLI rollouts."""

from __future__ import annotations

import gzip
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .actions import (added, code_mode_calls, command_text, find_patch,
                      normalize_path, parse_patch, recorded_changes, shell_patch,
                      shell_reads, structured_diff, unified)
from .model import (MAX_DETAIL, Event, FileAccess, RecorderError,
                    Session, arr, clip, integer, obj, string, text_of, timestamp)

CLAUDE_META = {
    "summary", "system", "file-history-snapshot", "file-history-delta", "progress",
    "queue-operation", "last-prompt", "custom-title", "ai-title", "mode",
    "permission-mode", "attachment", "pr-link", "tag", "agent-name", "atis-latch",
    "bridge-session", "cost-state", "saved_hook_context", "worktree-state",
}
CODEX_META = {
    "turn_context", "compacted", "token_usage_record", "world_state",
    "dynamic_tools_updated", "inter_agent_communication_metadata", "security_risk_score",
    "retained_context", "realtime_item", "state",
}
CODEX_EVENT_META = {
    "task_started", "task_complete", "turn_started", "turn_complete", "token_count",
    "agent_reasoning", "agent_reasoning_raw_content", "agent_reasoning_section_break",
    "context_compacted", "thread_rolled_back", "thread_settings_applied",
    "exec_command_begin", "exec_command_output_delta", "patch_apply_begin",
    "patch_apply_updated", "mcp_tool_call_begin", "mcp_tool_call_progress",
    "web_search_begin", "web_search_end", "item_started", "turn_diff",
    "session_configured", "environment_connected", "environment_disconnected",
    "shutdown_complete", "mcp_startup_update", "mcp_startup_complete",
    "image_generation_begin", "thread_goal_updated", "hook_started", "hook_completed",
}
CONTEXT_PREFIXES = (
    "<environment_context>", "<user_instructions>", "<permissions instructions>",
    "<permissions_instructions>", "# AGENTS.md instructions", "<external_codex_apps_open_page>",
    "<skill>", "<turn_aborted>", "<subagent_notification>", "<apps_instructions>",
    "<collaboration_mode>", "<user_shell_command>", "<system-reminder>",
)


def bounded(value: Any, depth: int = 0) -> Any:
    if depth > 12:
        return "<nested value truncated>"
    if isinstance(value, str):
        return clip(value, MAX_DETAIL)
    if isinstance(value, dict):
        if value.get("type") in ("base64",) and "data" in value:
            return {"type": "base64", "data": "[binary data omitted]"}
        return {str(k): bounded(v, depth + 1) for k, v in list(value.items())[:200]}
    if isinstance(value, list):
        return [bounded(v, depth + 1) for v in value[:500]]
    if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
        return str(value)
    return value


def one_line(value: str, limit: int = 160) -> str:
    s = " ".join(value.split())
    return s if len(s) <= limit else s[:limit - 1] + "…"


def detect_agent(records: List[dict]) -> str:
    for r in records:
        t = r.get("type")
        if t in ("session_meta", "response_item", "event_msg", "turn_context",
                 "thread.started", "turn.started"):
            return "codex"
        if t in ("function_call", "function_call_output", "custom_tool_call", "local_shell_call"):
            return "codex"
        if "sessionId" in r or "parentUuid" in r or "toolUseResult" in r:
            return "claude"
        if t == "message" and ("role" in r or "content" in r):
            return "codex"
        if t in ("user", "assistant") and isinstance(r.get("message"), (dict, str)):
            return "claude"
        if t == "summary" and "leafUuid" in r:
            return "claude"
        if not t and "id" in r and "instructions" in r:
            return "codex"
    return "unknown"


def read_records(path: Path, warnings: List[str]) -> List[Tuple[int, dict]]:
    records: List[Tuple[int, dict]] = []
    try:
        opener = gzip.open if path.name.endswith(".gz") else open
        with opener(str(path), "rb") as fh:
            for number, raw in enumerate(fh, 1):
                if number == 1 and raw.startswith(b"\xef\xbb\xbf"):
                    raw = raw[3:]
                if not raw.strip():
                    continue
                try:
                    decoded = raw.decode("utf-8")
                except UnicodeDecodeError:
                    decoded = raw.decode("utf-8", errors="replace")
                    warnings.append(f"line {number}: replaced invalid UTF-8")
                try:
                    value = json.loads(decoded)
                except (ValueError, RecursionError):
                    warnings.append(f"line {number}: skipped invalid or incomplete JSON")
                    continue
                if not isinstance(value, dict):
                    warnings.append(f"line {number}: skipped JSON value that is not an object")
                    continue
                records.append((number, value))
    except (OSError, EOFError) as exc:
        raise RecorderError(f"{path}: cannot read file: {exc}") from exc
    return records


class Builder:
    def __init__(self, session: Session):
        self.s = session
        self.line = 0
        self.ts: Optional[str] = None
        self.calls: Dict[str, List[Event]] = {}

    def add(self, kind: str, summary: str = "", **kwargs: Any) -> Event:
        e = Event(type=kind, summary=one_line(summary, 300), timestamp=self.ts, line=self.line, **kwargs)
        self.s.events.append(e)
        return e

    def generic(self, record: Any, label: str, known: bool = False) -> Event:
        data = bounded(record)
        detail = ""
        d = obj(record)
        for key in ("message", "summary", "content", "text", "subtype"):
            if d.get(key):
                detail = text_of(d[key])
                break
        return self.add("metadata" if known else "generic",
                        label + (": " + detail if detail else ""), input=data)

    def norm(self, path: Any) -> str:
        return normalize_path(path, self.s.project)

    def tool(self, name: str, args: Any, call_id: str = "") -> Event:
        a = obj(args)
        low = name.lower()
        e = self.add("tool_call", name, tool=name, call_id=call_id, input=bounded(args), status="pending")
        path = a.get("file_path") or a.get("filePath") or a.get("path") or a.get("notebook_path") or ""
        path = path if isinstance(path, str) else ""

        if low in ("read", "read_file", "view", "view_image", "notebookread"):
            e.type = "file_read"
            e.summary = path or name
            if path:
                e.files = [FileAccess(path, "read")]
        elif low in ("write", "write_file", "create_file"):
            e.type = "file_write"
            e.summary = path or name
            content = a.get("content", a.get("file_text", ""))
            if path:
                e.files = [FileAccess(path, "write", added(path, string(content)))]
        elif low in ("edit", "str_replace", "str_replace_editor", "multiedit", "notebookedit", "edit_file"):
            e.type = "file_edit"
            e.summary = path or name
            edits = arr(a.get("edits")) if low == "multiedit" else [a]
            diffs: List[str] = []
            for edit in edits:
                ed = obj(edit)
                old = string(ed.get("old_string", ed.get("old_str", ed.get("oldString", ""))))
                new = string(ed.get("new_string", ed.get("new_str", ed.get("newString",
                                                                      ed.get("new_source", "")))))
                if low == "multiedit" or low == "str_replace_editor":
                    if low == "str_replace_editor" and a.get("command") == "view":
                        e.type = "file_read"
                        break
                d = unified(path, old, new, partial=True)
                if d:
                    diffs.append(d)
            if path:
                if e.type == "file_read":
                    e.files = [FileAccess(path, "read")]
                elif low == "str_replace_editor" and a.get("command") == "create":
                    e.type = "file_write"
                    e.files = [FileAccess(path, "write", added(path, string(a.get("file_text"))))]
                elif low == "notebookedit" and a.get("edit_mode") == "delete":
                    e.files = [FileAccess(path, "edit", "Deleted notebook cell " + string(a.get("cell_id"))) ]
                else:
                    e.files = [FileAccess(path, "edit", clip("\n".join(diffs), MAX_DETAIL))]
            if low == "multiedit":
                e.summary = f"{path} ({len(edits)} edits)"
        elif low == "apply_patch":
            patch = find_patch(args)
            changes = parse_patch(patch) if patch else recorded_changes(a.get("changes"))
            self.set_changes(e, changes)
            if isinstance(args, str):
                e.text = clip(args, MAX_DETAIL)
        elif low in ("bash", "shell", "shell_command", "exec_command", "local_shell",
                     "container.exec", "terminal", "powershell"):
            command_value = a.get("command", a.get("cmd", args if isinstance(args, str) else ""))
            cmd = command_text(command_value)
            patch = shell_patch(cmd)
            if patch:
                e.command = cmd
                self.set_changes(e, parse_patch(patch))
            else:
                e.type = "command"
                e.command = clip(cmd, MAX_DETAIL)
                e.summary = one_line(cmd, 300) or name
                e.files = [FileAccess(p, "read") for p in shell_reads(cmd)]
        elif low in ("grep", "glob", "search", "find", "ls", "list_dir"):
            pattern = string(a.get("pattern", a.get("query", "")))
            bits = [pattern] if pattern else []
            if path:
                bits.append(("in " if pattern else "") + path)
            e.summary = one_line(f"{name}: " + " ".join(bits), 300)
            # A search names a scope, not necessarily a file that was read.
        elif low in ("todowrite", "update_plan"):
            todos = arr(a.get("todos", a.get("plan")))
            lines = []
            for t in todos:
                t = obj(t)
                status = string(t.get("status"))
                mark = {"completed": "[x]", "in_progress": "[~]"}.get(status, "[ ]")
                lines.append(mark + " " + string(t.get("content", t.get("step", ""))))
            e.text = "\n".join(lines)
            e.summary = f"{name}: {len(todos)} items"
            if lines:
                e.summary += " — " + one_line("; ".join(lines), 240)
        elif low in ("task", "agent", "spawn_agent", "collab"):
            e.summary = f"{name}: " + one_line(string(a.get("description") or a.get("prompt") or a.get("message")), 280)
        elif low in ("webfetch", "websearch", "web_search", "web.run"):
            action = obj(a.get("action"))
            e.summary = f"{name}: " + one_line(string(a.get("url") or a.get("query") or action.get("query") or ""), 280)
        else:
            detail = one_line(string(args), 220) if args not in (None, "", {}) else ""
            e.summary = name + (": " + detail if detail else "")
        if call_id:
            self.calls.setdefault(call_id, []).append(e)
        return e

    @staticmethod
    def set_changes(e: Event, changes: List[FileAccess]) -> None:
        e.files = changes
        if changes and all(c.action == "write" for c in changes):
            e.type = "file_write"
        else:
            e.type = "file_edit"
        e.summary = ", ".join((c.path + (" (delete)" if c.action == "delete" else "")) for c in changes) or e.tool

    def finish(self, e: Event, output: str, failed: bool = False,
               code: Optional[int] = None, running: bool = False) -> None:
        if output or not e.output:
            e.output = clip(output)
        if code is not None:
            e.exit_code = code
        failed = failed or (code is not None and code != 0)
        # A later duplicate result must not erase a recorded failure.
        if e.is_error:
            failed = True
        e.is_error = failed
        e.status = "error" if failed else ("running" if running else "ok")
        if self.ts:
            e.result_timestamp = self.ts


def codex_output(value: Any) -> Dict[str, Any]:
    """Decode the several output encodings used by Codex over time."""
    result: Dict[str, Any] = {"text": "", "code": None, "failed": False, "running": False}
    if isinstance(value, dict):
        meta = obj(value.get("metadata"))
        code = integer(value.get("exit_code", meta.get("exit_code")))
        inner = value.get("content", value.get("output", value.get("content_items")))
        if inner is not None and isinstance(inner, (str, list)):
            parsed = codex_output(inner)
            result.update(parsed)
        else:
            result["text"] = text_of(value)
        if code is not None:
            result["code"] = code
        if value.get("success") is False or value.get("is_error") is True or value.get("isError") is True:
            result["failed"] = True
        if value.get("session_id") is not None and code is None and "output" in value:
            result["running"] = True
        return result
    if isinstance(value, list):
        parts = [text_of(v) for v in value]
        texts: List[str] = []
        for p in parts:
            stripped = p.strip()
            if stripped.startswith("{") and stripped.endswith("}"):
                try:
                    decoded = json.loads(stripped)
                except (ValueError, RecursionError):
                    decoded = None
                if isinstance(decoded, dict) and ("exit_code" in decoded or "output" in decoded):
                    sub = codex_output(decoded)
                    texts.append(sub["text"])
                    if sub["code"] is not None and (result["code"] in (None, 0)):
                        result["code"] = sub["code"]
                    result["failed"] = result["failed"] or sub["failed"]
                    result["running"] = result["running"] or sub["running"]
                    continue
            texts.append(p)
        # Parse each section: code-mode wrappers prefix a separate status block.
        combined = "\n".join(t for t in texts if t)
        parsed = codex_output(combined)
        result["text"] = combined
        if result["code"] is None:
            result["code"] = parsed["code"]
        result["failed"] = result["failed"] or parsed["failed"]
        result["running"] = result["running"] or parsed["running"]
        return result
    if not isinstance(value, str):
        result["text"] = text_of(value)
        return result

    text = value
    stripped = text.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            decoded = json.loads(stripped)
        except (ValueError, RecursionError):
            decoded = None
        if isinstance(decoded, dict) and any(k in decoded for k in ("exit_code", "metadata", "output", "success")):
            if "content" not in decoded or isinstance(decoded.get("content"), (str, list)):
                inner = decoded.get("output", decoded.get("content"))
                meta = obj(decoded.get("metadata"))
                code = integer(decoded.get("exit_code", meta.get("exit_code")))
                result["code"] = code
                result["text"] = text_of(inner) if inner is not None else text
                result["failed"] = decoded.get("success") is False
                result["running"] = decoded.get("session_id") is not None and code is None
                return result

    # Only inspect the wrapper header, never arbitrary command output.
    lines = text.splitlines()
    header_end = -1
    found = False
    for i, line in enumerate(lines[:12]):
        m = re.match(r"^(?:Exit code:|Process exited with code|exit_code:)\s*(-?\d+)\s*$", line, re.I)
        if m:
            result["code"] = int(m.group(1))
            found = True
        elif re.match(r"^(Wall time:|Chunk ID:|Total output lines:|Original token count:|"
                      r"Total output bytes:|Script completed|Script failed|Script running)", line, re.I):
            found = True
            if line.lower().startswith("script failed"):
                result["failed"] = True
        elif re.match(r"^Process running with session ID", line, re.I):
            found = True
            result["running"] = True
        elif line.strip() in ("Output:", "Final output:"):
            if found:
                header_end = i
            break
        elif line.strip() == "":
            continue
        else:
            break
    if header_end >= 0:
        result["text"] = "\n".join(lines[header_end + 1:])
    else:
        result["text"] = text
    if stripped == "aborted" or re.match(
            r"^(?:error:|exec_command failed|execution error|failed to|apply_patch verification failed|"
            r"apply_patch failed|Script failed|tool call error)", stripped, re.I):
        result["failed"] = True
    return result


class ClaudeParser(Builder):
    def __init__(self, session: Session):
        super().__init__(session)
        self.seen = set()
        self.sidechain = False

    def mark(self, start: int) -> None:
        if self.sidechain:
            for e in self.s.events[start:]:
                e.sidechain = True

    def message(self, role: str, text: str, record: dict) -> None:
        if not text:
            return
        if role == "user":
            if record.get("isMeta") or record.get("isCompactSummary") or text.lstrip().startswith("<system-reminder>"):
                self.add("metadata", "context: " + text, text=clip(text, MAX_DETAIL))
            else:
                self.add("user_prompt", text, text=clip(text, MAX_DETAIL))
        else:
            if record.get("isApiErrorMessage"):
                self.add("error", text, text=clip(text, MAX_DETAIL), status="error", is_error=True)
            else:
                self.add("assistant_message", text, text=clip(text, MAX_DETAIL))

    def feed(self, r: dict) -> None:
        uid = r.get("uuid")
        if isinstance(uid, str) and uid:
            if uid in self.seen:
                return
            self.seen.add(uid)
        if r.get("cwd") and not self.s.project:
            self.s.project = string(r.get("cwd"))
        if r.get("gitBranch"):
            self.s.branch = string(r.get("gitBranch"))
        if r.get("version"):
            self.s.version = string(r.get("version"))
        if r.get("sessionId") and not getattr(self, "_has_id", False):
            self.s.id = string(r["sessionId"])
            self._has_id = True
        self.sidechain = bool(r.get("isSidechain"))
        start = len(self.s.events)
        try:
            self._feed(r)
        finally:
            self.mark(start)

    def _feed(self, r: dict) -> None:
        t = string(r.get("type"))
        if t in ("user", "assistant"):
            msg = r.get("message")
            if isinstance(msg, str):
                content: Any = msg
            elif isinstance(msg, dict):
                content = msg.get("content")
            else:
                self.generic(r, t + " (unrecognized message)")
                return
            if isinstance(content, str):
                self.message(t, content, r)
                return
            if not isinstance(content, list):
                if content is not None:
                    self.generic(r, t + " (unrecognized content)")
                return
            results = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]
            for b in content:
                if isinstance(b, str):
                    self.message(t, b, r)
                    continue
                if not isinstance(b, dict):
                    self.generic({"content": b}, t + " content")
                    continue
                bt = string(b.get("type"))
                if bt in ("text", "input_text", "output_text"):
                    self.message(t, text_of(b.get("text")), r)
                elif bt in ("tool_use", "server_tool_use", "mcp_tool_use"):
                    self.tool(string(b.get("name")) or "unknown", b.get("input", {}), string(b.get("id")))
                elif bt == "tool_result" or bt.endswith("_tool_result"):
                    extra = r.get("toolUseResult", r.get("tool_use_result")) if len(results) == 1 else None
                    self.result(b, extra)
                elif bt in ("thinking", "redacted_thinking"):
                    thought = string(b.get("thinking"))
                    self.add("metadata", "thinking" + (": " + thought if thought else ""), text=clip(thought, MAX_DETAIL))
                elif bt in ("image", "document"):
                    self.message(t, "[" + bt + "]", r)
                else:
                    self.generic(b, f"{t} content: {bt or 'unknown'}")
        elif t == "summary":
            self.s.title = string(r.get("summary")) or self.s.title
            self.add("metadata", "summary: " + string(r.get("summary")))
        elif t in ("custom-title", "ai-title"):
            title = r.get("customTitle") or r.get("aiTitle")
            if title and (t == "custom-title" or not self.s.title):
                self.s.title = string(title)
            self.add("metadata", t + ": " + string(title))
        elif t == "system":
            subtype = string(r.get("subtype"))
            content = text_of(r.get("content"))
            if r.get("level") == "error" or subtype in ("api_error", "error"):
                detail = content or text_of(r.get("error")) or subtype
                self.add("error", detail, text=clip(detail, MAX_DETAIL), status="error", is_error=True)
            else:
                self.add("metadata", "system" + ("/" + subtype if subtype else "") + (": " + content if content else ""),
                         input=bounded(r))
        elif t == "error":
            detail = text_of(r.get("error", r.get("message"))) or "Unknown error"
            self.add("error", detail, text=detail, status="error", is_error=True)
        elif t in CLAUDE_META:
            self.generic(r, t, known=True)
        else:
            self.generic(r, t or "unknown record")

    def result(self, b: dict, extra: Any) -> None:
        cid = string(b.get("tool_use_id") or b.get("tool_call_id"))
        output = text_of(b.get("content"))
        failed = b.get("is_error") is True
        matched = self.calls.get(cid, []) if cid else []
        if not matched:
            if failed:
                self.add("error", output or "Tool error without matching call", call_id=cid,
                         output=clip(output), text=clip(output, MAX_DETAIL), status="error", is_error=True)
            else:
                self.add("generic", "tool result without matching call: " + output, call_id=cid,
                         output=clip(output), status="ok")
            return
        e = matched[-1]
        x = obj(extra)
        code = integer(b.get("exit_code", x.get("exitCode", x.get("exit_code"))))
        if e.type == "command":
            if code is None:
                m = re.match(r"^\s*(?:Error:\s*)?(?:Command failed with )?[Ee]xit code[: ]\s*(-?\d+)", output)
                if m:
                    code = int(m.group(1))
            if not output and x:
                output = text_of({"stdout": x.get("stdout", ""), "stderr": x.get("stderr", "")})
            if x.get("interrupted") is True:
                failed = True
        if not failed and e.type in ("file_write", "file_edit") and x:
            for f in e.files:
                recorded = structured_diff(f.path, x.get("structuredPatch"))
                if recorded:
                    f.diff = recorded
                elif e.type == "file_write" and isinstance(x.get("originalFile"), str):
                    new = string(x.get("content", obj(e.input).get("content")))
                    f.diff = unified(f.path, x["originalFile"], new)
        self.finish(e, output, failed, code)


class CodexParser(Builder):
    def __init__(self, session: Session):
        super().__init__(session)
        # Each message source is matched one-to-one against the other source.
        self.primary_messages: List[Tuple[Event, bool]] = []
        self.message_pairs: Dict[int, Dict[str, Any]] = {}
        self.groups: Dict[str, Dict[str, Any]] = {}
        self.open_groups: List[str] = []
        self.mirrored: Dict[int, set] = {}
        self.session_seen = False
        self.active_cwd = ""

    def feed(self, r: dict) -> None:
        t = string(r.get("type"))
        if t == "session_meta":
            p = obj(r.get("payload"))
            if not self.session_seen:
                self.session_seen = True
                sid = p.get("id") or p.get("session_id")
                if sid:
                    self.s.id = string(sid)
                self.s.project = string(p.get("cwd")) or self.s.project
                self.active_cwd = self.s.project
                self.s.version = string(p.get("cli_version"))
                self.s.branch = string(obj(p.get("git")).get("branch"))
            self.add("metadata", "session_meta: " + string(p.get("id")))
        elif t == "response_item":
            if isinstance(r.get("payload"), dict):
                self.response(r["payload"])
            else:
                self.generic(r, "response_item")
        elif t == "event_msg":
            if isinstance(r.get("payload"), dict):
                self.event(r["payload"])
            else:
                self.generic(r, "event_msg")
        elif t == "turn_context":
            p = obj(r.get("payload"))
            if p.get("cwd"):
                self.active_cwd = string(p["cwd"])
                if not self.s.project:
                    self.s.project = self.active_cwd
            self.add("metadata", "turn_context" + (": " + string(p.get("model")) if p.get("model") else ""))
        elif t in CODEX_META:
            self.generic(r, t, known=True)
        elif t in ("message", "function_call", "function_call_output", "custom_tool_call",
                   "custom_tool_call_output", "local_shell_call", "reasoning", "web_search_call",
                   "agent_message"):
            self.response(r)
        elif t == "thread.started":
            if r.get("thread_id"):
                self.s.id = string(r["thread_id"])
            self.add("metadata", "thread.started")
        elif t in ("item.started", "item.updated", "item.completed"):
            if t == "item.completed":
                self.item(obj(r.get("item")))
            else:
                self.add("metadata", t)
        elif t in ("turn.started", "turn.completed"):
            self.add("metadata", t)
        elif t in ("turn.failed", "error"):
            self.error(text_of(r.get("error", r.get("message"))) or t)
        elif t == "inter_agent_communication":
            p = obj(r.get("payload"))
            body = text_of(p.get("content"))
            self.add("tool_call", "inter-agent message: " + body, text=clip(body, MAX_DETAIL))
        elif not t and "id" in r and ("instructions" in r or "timestamp" in r):
            if not self.session_seen:
                self.session_seen = True
                self.s.id = string(r.get("id"))
                self.s.project = string(r.get("cwd")) or self.s.project
            self.add("metadata", "legacy session metadata")
        else:
            self.generic(r, t or "unknown record")

    def error(self, message: str) -> None:
        self.add("error", message, text=clip(message, MAX_DETAIL), status="error", is_error=True)

    def message(self, kind: str, text: str, mirror: bool) -> None:
        text = text.strip()
        if not text:
            return
        # One-to-one matching: a repeated identical prompt is a separate message.
        index = self.__dict__.setdefault("_unmatched", {})
        opposite = index.get((kind, text, not mirror), [])
        if opposite:
            info = opposite.pop(0)
            info["paired"] = True
            return
        e = self.add(kind, text, text=clip(text, MAX_DETAIL))
        info = {"mirror": mirror, "paired": False, "text": text}
        self.message_pairs[id(e)] = info
        index.setdefault((kind, text, mirror), []).append(info)

    def absolute(self, files: List[FileAccess], cwd: str = "") -> None:
        """Resolve paths from a changed working directory; finalize later against project."""
        base = cwd or self.active_cwd
        if base.startswith("file://"):
            base = normalize_path(base)
        for f in files:
            if base and base != self.s.project and f.path and not f.path.startswith(("/", "~")):
                if not re.match(r"^[A-Za-z]:", f.path):
                    f.path = normalize_path(base.rstrip("/") + "/" + f.path)

    def call(self, name: str, args: Any, cid: str) -> List[Event]:
        if name == "exec" and isinstance(args, str) and "tools." in args:
            extracted, total = code_mode_calls(args)
            events: List[Event] = []
            for subname, subargs in extracted:
                events.append(self.tool(subname, subargs, cid))
            if not extracted or len(extracted) < total:
                wrapper = self.add("tool_call", "exec: " + args, tool="exec", call_id=cid,
                                   input=clip(args, MAX_DETAIL), text=clip(args, MAX_DETAIL), status="pending")
                if cid:
                    self.calls.setdefault(cid, []).append(wrapper)
                events.append(wrapper)
            for e in events:
                self.absolute(e.files)
            return events
        if name == "exec" and isinstance(args, str):
            e = self.tool("shell", {"command": args}, cid)
            e.tool = "exec"
        else:
            e = self.tool(name, args, cid)
        cwd = string(obj(args).get("workdir") or obj(args).get("cwd"))
        self.absolute(e.files, cwd)
        return [e]

    def response(self, p: dict) -> None:
        t = string(p.get("type"))
        if t == "message":
            role = string(p.get("role"))
            content = p.get("content")
            blocks = content if isinstance(content, list) else [content]
            user_parts: List[str] = []
            for block in blocks:
                text = text_of(block) if not isinstance(block, dict) else (
                    string(block.get("text")) if block.get("text") is not None else text_of(block))
                if role in ("developer", "system"):
                    self.add("metadata", role + " context: " + text, text=clip(text, MAX_DETAIL))
                elif role == "user" and text.lstrip().startswith(CONTEXT_PREFIXES):
                    self.add("metadata", "context: " + text, text=clip(text, MAX_DETAIL))
                else:
                    user_parts.append(text)
            joined = "\n".join(x for x in user_parts if x)
            if joined:
                if role == "user":
                    self.message("user_prompt", joined, False)
                elif role == "assistant":
                    self.message("assistant_message", joined, False)
                elif role not in ("developer", "system"):
                    self.generic(p, "message role " + (role or "unknown"))
        elif t in ("function_call", "custom_tool_call"):
            name = string(p.get("name")) or "unknown"
            cid = string(p.get("call_id") or p.get("id"))
            raw = p.get("arguments") if t == "function_call" else p.get("input")
            args = raw
            if isinstance(raw, str) and t == "function_call":
                try:
                    args = json.loads(raw)
                except (ValueError, RecursionError):
                    args = raw
            namespace = string(p.get("namespace"))
            if namespace and namespace not in ("functions",):
                name = namespace + "." + name
            events = self.call(name, args, cid)
            if cid:
                self.groups[cid] = {
                    "events": events, "open": True,
                    "code_mode": name == "exec" and isinstance(args, str) and "tools." in args,
                    "children": [],
                }
                if cid in self.open_groups:
                    self.open_groups.remove(cid)
                self.open_groups.append(cid)
        elif t == "local_shell_call":
            cid = string(p.get("call_id") or p.get("id"))
            action = obj(p.get("action"))
            self.call("local_shell", {"command": action.get("command", ""),
                                      "workdir": action.get("working_directory", "")}, cid)
            if cid:
                self.groups[cid] = {"events": list(self.calls.get(cid, [])), "open": True,
                                    "code_mode": False, "children": []}
                self.open_groups.append(cid)
        elif t in ("function_call_output", "custom_tool_call_output", "tool_search_output"):
            cid = string(p.get("call_id"))
            self.output(cid, p)
        elif t == "reasoning":
            summary = text_of(p.get("summary"))
            # Reasoning summaries are a list of {type, text}.
            self.add("metadata", "reasoning" + (": " + summary if summary else ""), text=clip(summary, MAX_DETAIL))
        elif t == "web_search_call":
            action = obj(p.get("action"))
            failed = p.get("status") == "failed"
            self.add("tool_call", "web_search: " + string(action.get("query") or action.get("url") or ""),
                     tool="web_search", call_id=string(p.get("id")), input=bounded(action),
                     status="error" if failed else "ok", is_error=failed)
        elif t == "agent_message":
            body = text_of(p.get("content"))
            self.add("tool_call", "agent message from " + string(p.get("author")) + ": " + body,
                     tool="agent_message", text=clip(body, MAX_DETAIL))
        elif t == "tool_search_call":
            self.tool("tool_search", p.get("arguments"), string(p.get("call_id")))
        elif t in ("additional_tools", "compaction", "compaction_summary", "configuration_update",
                   "context_compaction"):
            self.add("metadata", t)
        else:
            self.generic(p, "response_item/" + (t or "unknown"))

    def close(self, cid: str) -> None:
        if cid in self.groups:
            self.groups[cid]["open"] = False
        if cid in self.open_groups:
            self.open_groups.remove(cid)

    def output(self, cid: str, p: dict) -> None:
        raw = p.get("output")
        if p.get("type") == "tool_search_output":
            raw = f"{len(arr(p.get('tools')))} tools found"
        parsed = codex_output(raw)
        failed = bool(parsed["failed"] or p.get("is_error") is True or p.get("success") is False)
        events = self.calls.get(cid, []) if cid else []
        group = self.groups.get(cid, {}) if cid else {}
        self.close(cid)
        if not events:
            text = parsed["text"]
            if failed:
                self.add("error", text or "Tool error", call_id=cid, text=clip(text, MAX_DETAIL),
                         output=clip(text), status="error", is_error=True)
            else:
                self.add("generic", "tool result without matching call: " + text, call_id=cid,
                         output=clip(text), status="ok")
            return
        code_mode = bool(group.get("code_mode"))
        for e in events:
            authoritative = bool(self.mirrored.get(id(e)))
            if authoritative:
                if not e.output and len(events) == 1:
                    e.output = clip(parsed["text"])
                # Keep the authoritative per-command details.
                if failed and e.status != "error" and len(events) == 1:
                    self.finish(e, e.output, True, e.exit_code)
                continue
            if len(events) == 1:
                self.finish(e, parsed["text"], failed, parsed["code"], parsed["running"])
            else:
                self.finish(e, parsed["text"], failed, None, parsed["running"])
        if code_mode and group.get("children") and failed:
            # Preserve a wrapper failure that no child recorded.
            children = group["children"]
            if not any(c.is_error for c in children) and not any(e.is_error for e in events):
                self.error(parsed["text"] or "Code-mode execution failed")

    def target(self, cid: str, kind: str, command: str = "", paths: Optional[List[str]] = None) -> Optional[Event]:
        mirror_key = kind
        if cid and cid in self.calls:
            for e in self.calls[cid]:
                if mirror_key in self.mirrored.get(id(e), set()):
                    continue
                if kind == "command":
                    if e.type == "command":
                        return e
                elif kind == "patch":
                    if e.type in ("file_write", "file_edit"):
                        return e
                else:
                    return e

        # Code-mode children have their own IDs. Match them to an open parent script.
        for parent in reversed(self.open_groups):
            group = self.groups.get(parent, {})
            if not group.get("code_mode"):
                continue
            for e in group["events"]:
                if mirror_key in self.mirrored.get(id(e), set()):
                    continue
                if kind == "command" and e.type == "command" and e.command.strip() == command.strip():
                    self.mirrored.setdefault(id(e), set())
                    return e
                if kind == "patch" and e.type in ("file_write", "file_edit"):
                    mine = {self.norm(self.resolve(f.path)) for f in e.files}
                    theirs = {self.norm(self.resolve(p)) for p in (paths or [])}
                    if mine & theirs:
                        return e
                if kind == "other" and e.tool == command:
                    return e
        return None

    def resolve(self, path: str) -> str:
        if path.startswith("/"):
            return path
        project = self.s.project
        return project.rstrip("/") + "/" + path if project else path

    def attach(self, e: Event, kind: str) -> None:
        self.mirrored.setdefault(id(e), set()).add(kind)

    def standalone(self, e: Event) -> None:
        """Associate an unmatched execution record with an open code-mode wrapper."""
        for parent in reversed(self.open_groups):
            group = self.groups.get(parent, {})
            if group.get("code_mode"):
                group["children"].append(e)
                break

    def mirror_command(self, p: dict, cid: str) -> None:
        cmd = command_text(p.get("command", p.get("cmd", "")))
        e = self.target(cid, "command", command=cmd)
        if e is None:
            # A shell-invoked patch may be recorded as a command execution.
            for candidate in self.calls.get(cid, []) if cid else []:
                if candidate.type in ("file_write", "file_edit") and candidate.command:
                    code = integer(p.get("exit_code"))
                    failed = string(p.get("status")) in ("failed", "declined")
                    self.finish(candidate, text_of(p.get("aggregated_output")), failed, code)
                    return
            e = self.add("command", cmd or "command", tool="shell", call_id=cid, command=clip(cmd, MAX_DETAIL),
                         files=[FileAccess(f, "read") for f in shell_reads(cmd)], status="pending")
            self.absolute(e.files, string(p.get("cwd")))
            self.standalone(e)
            if cid:
                self.calls.setdefault(cid, []).append(e)
        self.attach(e, "command")
        parsed_reads = []
        for item in arr(p.get("parsed_cmd")):
            item = obj(item)
            if item.get("type") == "read" and isinstance(item.get("path"), str):
                parsed_reads.append(FileAccess(item["path"], "read"))
        if parsed_reads:
            self.absolute(parsed_reads, string(p.get("cwd")))
            known = {self.norm(f.path) for f in e.files}
            for f in parsed_reads:
                if self.norm(f.path) not in known:
                    e.files.append(f)
                    known.add(self.norm(f.path))
        output = p.get("aggregated_output")
        if output is None:
            output = "\n".join(string(p.get(k)) for k in ("stdout", "stderr") if p.get(k))
        code = integer(p.get("exit_code", p.get("exitCode")))
        failed = string(p.get("status")) in ("failed", "declined")
        self.finish(e, text_of(output), failed, code)

    def mirror_patch(self, p: dict, cid: str) -> None:
        changes = recorded_changes(p.get("changes"))
        paths = [c.path for c in changes]
        e = self.target(cid, "patch", paths=paths)
        self.absolute(changes)
        if e is None:
            e = self.add("file_edit", "apply_patch", tool="apply_patch", call_id=cid, status="pending")
            self.set_changes(e, changes)
            self.standalone(e)
            if cid:
                self.calls.setdefault(cid, []).append(e)
        self.attach(e, "patch")
        if changes:
            # Preserve deletion information; authoritative diffs have real line numbers.
            e.files = changes
            self.set_changes(e, changes)
        output = "\n".join(string(p.get(k)) for k in ("stdout", "stderr") if p.get(k))
        failed = p.get("success") is False or string(p.get("status")) in ("failed", "declined")
        self.finish(e, output, failed)

    def mirror_other(self, p: dict, cid: str, name: str, args: Any, output: Any, failed: bool) -> None:
        e = self.target(cid, "other", command=name)
        if e is None:
            # An unmatched MCP mirror is only added if no parent code-mode call exists.
            parents = [g for c, g in self.groups.items() if g.get("open") and g.get("code_mode")]
            if parents and not failed:
                self.add("metadata", name)
                return
            e = self.tool(name, args, cid)
        self.attach(e, "other")
        self.finish(e, text_of(output), failed)

    def event(self, p: dict) -> None:
        t = string(p.get("type"))
        cid = string(p.get("call_id"))
        if t == "user_message":
            self.message("user_prompt", text_of(p.get("message")), True)
        elif t == "agent_message":
            self.message("assistant_message", text_of(p.get("message")), True)
        elif t == "exec_command_end":
            self.mirror_command(p, cid)
        elif t == "patch_apply_end":
            self.mirror_patch(p, cid)
        elif t == "item_completed":
            self.item(obj(p.get("item")))
        elif t in ("error", "stream_error"):
            self.error(text_of(p.get("message")) or t)
        elif t == "turn_aborted":
            reason = string(p.get("reason")) or "interrupted"
            err = text_of(p.get("error"))
            detail = "Turn aborted: " + reason + (": " + err if err else "")
            self.error(detail)
        elif t == "mcp_tool_call_end":
            inv = obj(p.get("invocation"))
            name = ".".join(x for x in (string(inv.get("server")), string(inv.get("tool"))) if x) or "mcp"
            res = obj(p.get("result"))
            failed = "Err" in res or res.get("isError") is True or bool(obj(res.get("Ok")).get("isError"))
            self.mirror_other(p, cid, name, inv.get("arguments"), res.get("Err", res.get("Ok", p.get("result"))), failed)
        elif t == "plan_update":
            self.add("metadata", "plan update: " + string(p.get("plan")))
        elif t == "view_image_tool_call":
            if cid and cid in self.calls:
                self.add("metadata", t)
            else:
                path = normalize_path(p.get("path"))
                self.add("file_read", path, tool="view_image", call_id=cid,
                         files=[FileAccess(path, "read")] if path else [], status="ok")
        elif t == "warning":
            self.add("metadata", "warning: " + text_of(p.get("message")))
        elif t in CODEX_EVENT_META:
            self.add("metadata", t)
        else:
            self.generic(p, "event_msg/" + (t or "unknown"))

    def item(self, p: dict) -> None:
        raw_type = string(p.get("type"))
        t = raw_type.replace("_", "").lower()
        cid = string(p.get("id"))
        if t == "usermessage":
            self.message("user_prompt", content_join(p.get("content")), True)
        elif t == "agentmessage":
            self.message("assistant_message", content_join(p.get("content")) if "content" in p else text_of(p.get("text")), True)
        elif t == "commandexecution":
            self.mirror_command(p, cid)
        elif t == "filechange":
            self.mirror_patch(p, cid)
        elif t == "imageview":
            path = normalize_path(p.get("path"))
            existing = [e for e in self.calls.get(cid, []) if e.type == "file_read"]
            if not existing:
                existing = [e for c in reversed(self.open_groups) for e in self.groups.get(c, {}).get("events", [])
                            if e.type == "file_read" and any(self.norm(f.path) == self.norm(path) for f in e.files)]
            if existing:
                self.add("metadata", "image view: " + path)
            else:
                self.add("file_read", path, tool="view_image", call_id=cid,
                         files=[FileAccess(path, "read")] if path else [], status="ok")
        elif t in ("reasoning", "contextcompaction", "plan", "enteredreviewmode", "exitedreviewmode",
                   "subagentactivity"):
            self.add("metadata", raw_type)
        elif t == "websearch":
            if any(e.tool == "web_search" and (e.call_id == cid or e.summary == "web_search: " + string(p.get("query")))
                   for e in self.s.events):
                self.add("metadata", raw_type)
            else:
                self.add("tool_call", "web_search: " + string(p.get("query")), tool="web_search", status="ok")
        elif t in ("mcptoolcall", "dynamictoolcall", "collabagenttoolcall"):
            tool = string(p.get("tool")) or raw_type
            server = string(p.get("server"))
            invocation = obj(p.get("invocation"))
            if invocation:
                tool = string(invocation.get("tool")) or tool
                server = string(invocation.get("server")) or server
            failed = string(p.get("status")) in ("failed", "error") or p.get("success") is False
            error = p.get("error")
            result = p.get("result", p.get("content_items"))
            if obj(result).get("isError") is True or obj(result).get("is_error") is True:
                failed = True
            # Match primary function calls by id or by tool name for code-mode calls.
            candidates = list(self.calls.get(cid, []))
            if not candidates:
                for e in reversed(self.s.events):
                    if e.type == "tool_call" and "other" not in self.mirrored.get(id(e), set()):
                        if e.tool == tool or (server and e.tool in (
                                f"mcp__{server}__{tool}", f"{server}.{tool}", f"mcp__{server}.{tool}")):
                            candidates = [e]
                            break
            if candidates:
                e = candidates[-1]
                self.attach(e, "other")
                if failed:
                    self.finish(e, text_of(error or result), True)
            else:
                parents = [g for g in self.groups.values() if g.get("open") and g.get("code_mode")]
                name = (server + "." if server else "") + tool
                e = self.add("tool_call", name + ": " + string(p.get("arguments", invocation.get("arguments", ""))),
                             tool=name, call_id=cid, input=bounded(p.get("arguments", invocation.get("arguments"))),
                             status="pending")
                self.finish(e, text_of(error or result), failed)
                if parents:
                    self.standalone(e)
        elif t == "error":
            self.error(text_of(p.get("message")) or "Codex error")
        else:
            self.generic(p, "item/" + (raw_type or "unknown"))

    def finish_session(self) -> None:
        # Hide code-mode wrappers whose actual operations were recorded separately.
        for group in self.groups.values():
            if not group.get("code_mode") or not group.get("children"):
                continue
            for e in group["events"]:
                if e.tool == "exec" and e.type == "tool_call" and not e.is_error:
                    e.type = "metadata"


def content_join(content: Any) -> str:
    if isinstance(content, str):
        return content
    parts = []
    for c in arr(content):
        if isinstance(c, str):
            parts.append(c)
        elif isinstance(c, dict):
            if isinstance(c.get("text"), str):
                parts.append(c["text"])
            elif string(c.get("type")).lower() in ("image", "local_image", "localimage", "input_image"):
                parts.append("[image]")
    return "\n".join(parts)


def parse_records(records: List[Tuple[int, dict]], source: str = "<memory>",
                  agent: str = "auto", warnings: Optional[List[str]] = None) -> Session:
    """Normalize numbered JSON records into a Session."""
    warnings = list(warnings or [])
    name = Path(source).name
    for suffix in (".jsonl.gz", ".jsonl", ".json", ".gz"):
        if name.endswith(suffix):
            name = name[:-len(suffix)]
            break
    detected = detect_agent([r for _, r in records]) if agent == "auto" else agent
    session = Session(id=name, agent=detected, source=source, warnings=warnings)
    builder: Builder
    if detected == "claude":
        builder = ClaudeParser(session)
    elif detected == "codex":
        builder = CodexParser(session)
    elif detected == "unknown":
        builder = Builder(session)
    else:
        raise RecorderError(f"unknown agent format: {agent}")

    for number, record in records:
        builder.line = number
        original_ts = record.get("timestamp")
        builder.ts = timestamp(original_ts)
        if builder.ts:
            session.timestamps.append(builder.ts)
        start = len(session.events)
        try:
            if isinstance(builder, (ClaudeParser, CodexParser)):
                builder.feed(record)
            else:
                builder.generic(record, string(record.get("type")) or "unknown record")
        except (TypeError, ValueError, KeyError, AttributeError, IndexError, RecursionError, OverflowError) as exc:
            del session.events[start:]
            session.warnings.append(f"line {number}: kept malformed record as generic event ({type(exc).__name__})")
            builder.generic(record if isinstance(record, dict) else {}, "malformed " + string(record.get("type")))
        if detected == "claude":
            uid = record.get("uuid")
            if isinstance(uid, str) and uid:
                for n, event in enumerate(session.events[start:]):
                    event.record_id = f"{uid}:{n}"

    if isinstance(builder, CodexParser):
        builder.finish_session()
    if detected == "claude" and not session.project:
        parent = Path(source).parent
        if parent.parent.name == "projects":
            session.project = parent.name

    session.metadata = [e for e in session.events if e.type == "metadata"]
    session.events = [e for e in session.events if e.type != "metadata"]
    for index, e in enumerate(session.events, 1):
        e.step = index
        for f in e.files:
            original = f.path
            f.path = normalize_path(original, session.project)
            if f.diff and original != f.path:
                # Rewrite only diff filename headers, leaving file content intact.
                lines = f.diff.split("\n")
                for j, line in enumerate(lines[:3]):
                    if line in ("--- a/" + original, "+++ b/" + original):
                        lines[j] = line[:6] + f.path
                f.diff = "\n".join(lines)
        if e.type in ("file_read", "file_write", "file_edit") and e.files:
            for f in e.files:
                if session.project and f.path and not f.path.startswith("/"):
                    absolute = session.project.rstrip("/") + "/" + f.path
                    e.summary = e.summary.replace(absolute, f.path)
    if not session.title:
        for e in session.events:
            if e.type == "user_prompt":
                session.title = one_line(e.text, 100)
                break
    return session


def load_session(path: Any, agent: str = "auto") -> Session:
    """Read a Claude Code or Codex JSONL file and return a normalized Session."""
    p = Path(path).expanduser()
    if not p.is_file():
        raise RecorderError(f"{p}: no such session file")
    warnings: List[str] = []
    records = read_records(p, warnings)
    return parse_records(records, str(p), agent=agent, warnings=warnings)
