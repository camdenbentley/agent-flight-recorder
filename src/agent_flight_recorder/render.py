"""Terminal, Markdown, HTML, and JSON rendering."""

from __future__ import annotations

import base64
import copy
import hashlib
import html
import json
import re
from pathlib import PurePosixPath
from typing import Any, Dict, List, Optional, Sequence

from .analysis import diagnosis, file_summary
from .model import Event, Session, string

_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-_])")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]")
COLORS = {
    "user_prompt": "1;36", "assistant_message": "34", "file_read": "90",
    "file_write": "32", "file_edit": "33", "command": "35", "tool_call": "36",
    "error": "1;31", "generic": "37", "metadata": "90",
}


def safe(value: Any) -> str:
    """Remove terminal control sequences from untrusted log text."""
    text = string(value)
    text = _ANSI.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return _CONTROL.sub("", text)


def shorten(text: str, width: int) -> str:
    text = " ".join(safe(text).split())
    if width <= 0 or len(text) <= width:
        return text
    return text[:max(1, width - 1)] + "…"


def short_id(sid: str) -> str:
    return sid if len(sid) <= 20 else sid[:8] + "…" + sid[-4:]


def duration(seconds: float) -> str:
    n = int(round(seconds))
    if n < 60:
        return f"{n}s"
    if n < 3600:
        return f"{n // 60}m{n % 60:02d}s"
    return f"{n // 3600}h{(n % 3600) // 60:02d}m"


def clock(ts: Optional[str]) -> str:
    return ts[11:19] if ts and len(ts) >= 19 else "--:--:--"


def full_time(ts: Optional[str]) -> str:
    return (ts[:19].replace("T", " ") + " UTC") if ts else "unknown"


def project_name(project: str) -> str:
    if not project:
        return "unknown"
    return PurePosixPath(project.replace(chr(92), "/")).name or project


def paint(text: str, code: str, enabled: bool) -> str:
    return f"\033[{code}m{text}\033[0m" if enabled and code else text


def table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    data = [[safe(h) for h in headers]] + [[" ".join(safe(c).splitlines()) for c in row] for row in rows]
    widths = [max(len(row[i]) for row in data) for i in range(len(headers))]
    lines = []
    for idx, row in enumerate(data):
        lines.append("  ".join(c.ljust(widths[i]) for i, c in enumerate(row)).rstrip())
        if idx == 0:
            lines.append("  ".join("-" * w for w in widths))
    return "\n".join(lines)


def header(s: Session) -> str:
    info = s.summary()
    text = (f"{s.agent} session {s.id}\n"
            f"Project: {s.project or 'unknown'} | Start: {full_time(info['start'])} | "
            f"Duration: {duration(info['duration_seconds'])} | "
            f"Events: {info['event_count']} | Errors: {info['errors']}")
    if s.merged_sources:
        text += "\nMerged: " + ", ".join(x["label"] for x in s.merged_sources)
    return safe(text)


def event_line(e: Event, color: bool = False, width: int = 120) -> str:
    number = f"{e.step:4d}" if e.step else "   -"
    status = ""
    if e.is_error:
        status = " [ERROR" + (f" exit {e.exit_code}" if e.exit_code is not None else "") + "]"
    elif e.type == "command" and e.exit_code is not None:
        status = f" [exit {e.exit_code}]"
    elif e.status in ("pending", "running"):
        status = " [no result]" if e.status == "pending" else " [running]"
    if e.sidechain:
        status += " [subagent" + (": " + safe(e.origin) if e.origin else "") + "]"
    elif e.origin:
        status += " [session: " + safe(e.origin) + "]"
    prefix = f"{number}  {clock(e.timestamp)}  "
    kind = f"{e.type:<17}"
    body = safe(e.summary)
    if width > 0:
        body = shorten(body, max(20, width - len(prefix) - len(kind) - 2 - len(status)))
    code = "1;31" if e.is_error else COLORS.get(e.type, "")
    return prefix + paint(kind, code, color) + "  " + body + paint(status, "1;31" if e.is_error else "90", color)


def detail_sections(e: Event) -> List[tuple]:
    """Return (label, content) sections describing an event."""
    sections = []
    if e.origin_source:
        sections.append(("source", f"{e.origin_source} (line {e.line})"))
    if e.command:
        sections.append(("command", e.command))
    if e.text and not (e.files and e.tool == "apply_patch"):
        sections.append(("message" if e.type in ("user_prompt", "assistant_message", "error") else "details", e.text))
    elif e.type in ("tool_call", "generic") and e.input is not None and not e.files:
        value = e.input if isinstance(e.input, str) else json.dumps(e.input, ensure_ascii=False, indent=2, sort_keys=True)
        sections.append(("input", value))
    for f in e.files:
        if f.diff:
            sections.append(("diff", f.diff))
        elif f.action == "read" and e.type == "command":
            sections.append(("file read", f.path))
    if e.output:
        sections.append(("error output" if e.is_error else "output", e.output))
    return sections


def details(e: Event, color: bool = False, max_lines: int = 40) -> str:
    out = [event_line(e, color, 0)]
    for label, content in detail_sections(e):
        lines = safe(content).splitlines() or [""]
        out.append("      " + label + ":")
        shown = lines if max_lines <= 0 else lines[:max_lines]
        for line in shown:
            code = ""
            if label == "diff":
                if line.startswith("+") and not line.startswith("+++"):
                    code = "32"
                elif line.startswith("-") and not line.startswith("---"):
                    code = "31"
                elif line.startswith("@@"):
                    code = "36"
            out.append("        " + paint(line, code, color))
        if len(shown) < len(lines):
            out.append(f"        ... ({len(lines) - len(shown)} more lines)")
    return "\n".join(out)


def render_sessions(sessions: Sequence[Session]) -> str:
    if not sessions:
        return "No sessions found."
    rows = []
    for s in sessions:
        i = s.summary()
        rows.append([short_id(s.id), s.agent, project_name(s.project), full_time(i["start"]),
                     duration(i["duration_seconds"]), i["event_count"], i["errors"]])
    return table(["SESSION", "AGENT", "PROJECT", "START", "DURATION", "EVENTS", "ERRORS"], rows)


def render_files(files: Sequence[Dict[str, Any]]) -> str:
    if not files:
        return "No files touched."
    rows = [[f["path"], f["reads"], f["writes"] + f["edits"] + f["deletes"], f["failed"],
             f["first_step"], f["last_step"]] for f in files]
    return table(["FILE", "READS", "CHANGES", "FAILED", "FIRST", "LAST"], rows)


def state_text(state: Dict[str, Any]) -> str:
    lines = [f"--- State after step {state['step']} ---"]
    changed = state["files_changed"]
    lines.append(f"Files read: {state['files_read']} | Files changed: {len(changed)}"
                 + (" (" + ", ".join(changed) + ")" if changed else ""))
    lines.append(f"Commands: {state['commands']} | Failures: " +
                 (", ".join(str(x) for x in state["failed_steps"]) or "none"))
    if state["pending_steps"]:
        lines.append("Calls without a final result: " + ", ".join(str(x) for x in state["pending_steps"]))
    if state["todos"]:
        lines.append("Todo list:")
        lines.extend("  " + x for x in state["todos"].splitlines())
    return safe("\n".join(lines))


def render_diagnosis(s: Session, d: Optional[Dict[str, Any]], color: bool = False,
                     failure: Optional[int] = None, max_lines: int = 40) -> str:
    if d is None:
        return "No failures recorded in this session."
    e: Event = d["failure"]
    title = f"Failure at step {e.step}" if failure is not None else f"First failure: step {e.step}"
    out = [paint(title, "1;31", color)]
    if d["prompt"] is not None:
        out += ["", "User request:", event_line(d["prompt"], color, 0)]
    out += ["", "Recent changes before the failure:"]
    if d["edits"]:
        for change in d["edits"]:
            out.append(details(change, color, max_lines))
    else:
        out.append("  No earlier file changes recorded.")
    shown = {x.step for x in d["edits"]}
    if d["prompt"] is not None:
        shown.add(d["prompt"].step)
    preceding = [x for x in d["preceding"] if x.step not in shown]
    if preceding:
        out += ["", "Other immediately preceding steps:"]
        out.extend(event_line(x, color) for x in preceding)
    out += ["", "Failing step:", details(e, color, max_lines)]
    if d["recovered_at"] is not None:
        out += ["", f"The same action later succeeded at step {d['recovered_at']}."]
    if d["later_failures"]:
        out += ["", "Later failures:"]
        out.extend(event_line(x, color) for x in d["later_failures"])
    return "\n".join(out)


_SECRETS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\b(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"),
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"),
]
_ASSIGNMENT = re.compile(
    r"""(?i)\b((?:api[_-]?key|access[_-]?token|auth[_-]?token|password|passwd|secret|authorization|client[_-]?secret)"""
    r"""["']?\s*[:=]\s*)("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[^\s,;}]+)""")
_BEARER = re.compile(r"(?i)\b(Bearer)\s+[A-Za-z0-9._~+/-]{8,}=*")


def redact_text(value: str) -> str:
    for pattern in _SECRETS:
        value = pattern.sub("[REDACTED]", value)
    value = _BEARER.sub(lambda m: m.group(1) + " [REDACTED]", value)
    value = _ASSIGNMENT.sub(lambda m: m.group(1) + "[REDACTED]", value)
    return value


def redact_session(s: Session) -> Session:
    """Return a copy with common secret patterns replaced. Best effort only."""
    sensitive = re.compile(r"(?i)^(?:api[_-]?key|access[_-]?token|auth[_-]?token|password|passwd|secret|"
                           r"authorization|client[_-]?secret|token)$")

    def walk(v: Any) -> Any:
        if isinstance(v, str):
            return redact_text(v)
        if isinstance(v, list):
            return [walk(x) for x in v]
        if isinstance(v, dict):
            return {k: ("[REDACTED]" if sensitive.match(str(k)) else walk(x)) for k, x in v.items()}
        return v

    result = copy.deepcopy(s)
    for name in ("id", "source", "project", "title", "branch", "version"):
        setattr(result, name, walk(getattr(result, name)))
    for e in result.events + result.metadata:
        for name in ("summary", "tool", "text", "command", "output", "origin", "origin_source"):
            setattr(e, name, walk(getattr(e, name)))
        e.input = walk(e.input)
        for f in e.files:
            f.path = walk(f.path)
            f.diff = walk(f.diff)
    result.warnings = walk(result.warnings)
    result.merged_sources = walk(result.merged_sources)
    return result


def fence(content: str, language: str = "") -> str:
    tick = chr(96)
    longest = max([len(m.group(0)) for m in re.finditer(tick + "+", content)] or [0])
    marker = tick * max(3, longest + 1)
    return f"{marker}{language}\n{content}\n{marker}"


def md_cell(value: Any) -> str:
    text = html.escape(safe(value), quote=False).replace("|", "&#124;").replace("\n", " ")
    return text.replace(chr(96), "&#96;")


def diagnosis_dict(d: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if d is None:
        return None
    return {
        "failure_step": d["failure"].step,
        "preceding_edit_steps": [e.step for e in d["edits"]],
        "preceding_steps": [e.step for e in d["preceding"]],
        "later_failure_steps": [e.step for e in d["later_failures"]],
        "recovered_at": d["recovered_at"],
    }


def export_session(s: Session, fmt: str = "html", events: Optional[List[Event]] = None) -> str:
    """Render a session as md, html, or json."""
    selected = list(s.events) if events is None else events
    if fmt == "json":
        data = s.to_dict()
        data["schema_version"] = 1
        data["events"] = [e.to_dict() for e in selected]
        data["files"] = file_summary(s)
        data["diagnosis"] = diagnosis_dict(diagnosis(s))
        return json.dumps(data, indent=2, ensure_ascii=True) + "\n"
    if fmt == "md":
        return render_markdown(s, selected)
    if fmt == "html":
        return render_html(s, selected)
    raise ValueError(f"unsupported export format: {fmt}")


def render_markdown(s: Session, events: List[Event]) -> str:
    i = s.summary()
    out = [
        "# Agent flight recorder", "",
        "| Field | Value |", "|---|---|",
        f"| Session | {md_cell(s.id)} |",
        f"| Agent | {md_cell(s.agent)} |",
        f"| Project | {md_cell(s.project or 'unknown')} |",
        f"| Title | {md_cell(s.title)} |",
        f"| Start | {full_time(i['start'])} |",
        f"| Duration | {duration(i['duration_seconds'])} |",
        f"| Events | {i['event_count']} |",
        f"| Errors | {i['errors']} |", "",
    ]
    d = diagnosis(s)
    if d:
        steps = ", ".join(str(e.step) for e in d["edits"]) or "none"
        out += ["## First failure", "",
                f"Step {d['failure'].step}: {md_cell(d['failure'].summary)}", "",
                f"Preceding file changes: {steps}.", ""]
    files = file_summary(s)
    if files:
        out += ["## Files", "", "| File | Reads | Changes | Failed | First | Last |", "|---|---:|---:|---:|---:|---:|"]
        for f in files:
            out.append(f"| {md_cell(f['path'])} | {f['reads']} | {f['writes'] + f['edits'] + f['deletes']} | "
                       f"{f['failed']} | {f['first_step']} | {f['last_step']} |")
        out.append("")
    out += ["## Timeline", ""]
    for e in events:
        label = f"Step {e.step}" if e.step else "Metadata"
        flag = " — ERROR" if e.is_error else ""
        if e.exit_code is not None:
            flag += f" (exit {e.exit_code})"
        if e.origin:
            flag += f" — {'subagent ' if e.sidechain else 'session '}{md_cell(e.origin)}"
        out += [f"### {label}: {e.type}{flag}", "",
                f"*{full_time(e.timestamp)}* · source line {e.line}", "",
                md_cell(e.summary), ""]
        for name, content in detail_sections(e):
            out += [f"{name.capitalize()}:", "", fence(safe(content), "diff" if name == "diff" else ""), ""]
    if s.warnings:
        out += ["## Parse warnings", ""] + ["- " + md_cell(w) for w in s.warnings] + [""]
    return "\n".join(out)


_CSS = """
:root{color-scheme:light dark;--bg:#f6f7f9;--card:#fff;--fg:#1d2330;--muted:#5d6675;--line:#dce0e7;
--red:#b42318;--add:#e6f6eb;--del:#fdeceb;--accent:#2457c5}
@media(prefers-color-scheme:dark){:root{--bg:#14171c;--card:#1d2129;--fg:#e6e9ef;--muted:#a2abb9;--line:#343b48;
--red:#ff8a80;--add:#163522;--del:#43201f;--accent:#8ab4ff}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif}
main{max-width:1100px;margin:auto;padding:24px 16px 60px}h1{margin:0 0 4px;font-size:28px}
h2{margin-top:32px;font-size:20px}a{color:var(--accent)}.muted{color:var(--muted);overflow-wrap:anywhere}
.stats{display:flex;gap:12px;flex-wrap:wrap;margin:18px 0}.stat{background:var(--card);border:1px solid var(--line);
border-radius:8px;padding:10px 18px}.stat b{display:block;font-size:22px}
table{border-collapse:collapse;width:100%;background:var(--card)}th,td{text-align:left;padding:7px 10px;
border-bottom:1px solid var(--line);overflow-wrap:anywhere}.scroll{overflow-x:auto}
.controls{position:sticky;top:0;background:var(--bg);padding:12px 0;display:flex;gap:10px;flex-wrap:wrap;z-index:2}
input,select{font:inherit;padding:7px 10px;border:1px solid var(--line);border-radius:6px;background:var(--card);color:var(--fg)}
input[type=search]{flex:1;min-width:180px}details.event{background:var(--card);border:1px solid var(--line);border-radius:8px;margin:7px 0}
details.event.failed{border-left:4px solid var(--red)}summary{cursor:pointer;padding:10px 12px;overflow-wrap:anywhere}
.num{font-family:ui-monospace,monospace;color:var(--muted);margin-right:8px}
.kind{display:inline-block;font:12px ui-monospace,monospace;padding:2px 6px;border-radius:4px;
background:var(--bg);border:1px solid var(--line);margin-right:8px}.err{color:var(--red);font-weight:600}
.body{padding:0 12px 12px}.label{font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);margin:10px 0 4px}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:var(--bg);padding:10px;border-radius:6px;
font:13px/1.45 ui-monospace,SFMono-Regular,Consolas,monospace;margin:0}
.add{display:block;background:var(--add)}.del{display:block;background:var(--del)}
.alert{border:1px solid var(--red);border-radius:8px;padding:12px 16px;background:var(--card)}
"""

_JS = """
(function(){
 const q=document.getElementById('q'), type=document.getElementById('type'),
 errors=document.getElementById('errors'), count=document.getElementById('count');
 const events=Array.from(document.querySelectorAll('details.event'));
 function update(){
   const term=q.value.toLowerCase(); let shown=0;
   events.forEach(function(e){
     const ok=(!term||e.textContent.toLowerCase().includes(term)) &&
       (!type.value||e.dataset.type===type.value) && (!errors.checked||e.dataset.error==='1');
     e.hidden=!ok; if(ok)shown++;
   });
   count.textContent=shown+' of '+events.length+' events';
 }
 [q,type,errors].forEach(function(el){el.addEventListener('input',update);el.addEventListener('change',update);});
 document.querySelectorAll('a[href^="#step-"]').forEach(function(a){a.addEventListener('click',function(){
   const target=document.getElementById(a.getAttribute('href').slice(1));
   if(target){q.value='';type.value='';errors.checked=false;update();target.open=true;}
 });});
 update();
})();
"""


def render_html(s: Session, events: List[Event]) -> str:
    def h(v: Any) -> str:
        return html.escape(safe(v), quote=True)

    script_hash = "sha256-" + base64.b64encode(hashlib.sha256(_JS.encode("utf-8")).digest()).decode("ascii")
    i = s.summary()
    title = h("Agent flight recorder — " + short_id(s.id))
    out = [
        "<!DOCTYPE html>", '<html lang="en">', "<head>", '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"""<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src '{script_hash}'; base-uri 'none'; form-action 'none'">""",
        f"<title>{title}</title>", f"<style>{_CSS}</style>", "</head>", "<body><main>",
        "<h1>Agent flight recorder</h1>",
        f'<div class="muted">{h(s.agent)} · {h(s.id)}<br>{h(s.project or "unknown project")}<br>'
        f'{h(full_time(i["start"]))} · {h(i["branch"])}</div>',
        f"<p>{h(s.title)}</p>",
        '<div class="stats">' + "".join(
            f'<div class="stat"><b>{h(v)}</b>{h(k)}</div>' for k, v in [
                ("events", i["event_count"]), ("errors", i["errors"]),
                ("duration", duration(i["duration_seconds"])), ("files", len(file_summary(s)))]) + "</div>",
    ]
    d = diagnosis(s)
    if d:
        f = d["failure"]
        edits = ", ".join(f'<a href="#step-{e.step}">step {e.step}</a>' for e in d["edits"]) or "none"
        out.append(f'<div class="alert"><strong class="err">First failure</strong>: '
                   f'<a href="#step-{f.step}">step {f.step}</a> — {h(f.summary)}'
                   f"<br>Preceding file changes: {edits}</div>")
    files = file_summary(s)
    if files:
        out.append('<h2>Files touched</h2><div class="scroll"><table><thead><tr>'
                   "<th>File</th><th>Reads</th><th>Changes</th><th>Failed</th><th>First</th><th>Last</th>"
                   "</tr></thead><tbody>")
        for file in files:
            out.append(f'<tr><td>{h(file["path"])}</td><td>{file["reads"]}</td>'
                       f'<td>{file["writes"] + file["edits"] + file["deletes"]}</td><td>{file["failed"]}</td>'
                       f'<td><a href="#step-{file["first_step"]}">{file["first_step"]}</a></td>'
                       f'<td><a href="#step-{file["last_step"]}">{file["last_step"]}</a></td></tr>')
        out.append("</tbody></table></div>")
    options = "".join(f'<option value="{h(t)}">{h(t)}</option>' for t in sorted({e.type for e in events}))
    out += ["<h2>Timeline</h2>",
            '<div class="controls"><input id="q" type="search" placeholder="Search timeline" aria-label="Search timeline">'
            f'<select id="type" aria-label="Event type"><option value="">All types</option>{options}</select>'
            '<label><input id="errors" type="checkbox"> Errors only</label>'
            '<span class="muted" id="count"></span></div>']
    for e in events:
        anchor = f' id="step-{e.step}"' if e.step else ""
        flag = ""
        if e.is_error:
            flag = ' <span class="err">ERROR</span>'
        if e.exit_code is not None:
            flag += f' <span class="muted">exit {e.exit_code}</span>'
        if e.origin:
            flag += f' <span class="muted">[{"subagent" if e.sidechain else "session"}: {h(e.origin)}]</span>'
        is_open = " open" if d and e is d["failure"] else ""
        out.append(f'<details class="event{" failed" if e.is_error else ""}"{anchor} data-type="{h(e.type)}" '
                   f'data-error="{1 if e.is_error else 0}"{is_open}><summary>'
                   f'<span class="num">{e.step or "-"}</span><span class="kind">{h(e.type)}</span>'
                   f'{h(e.summary)}{flag}</summary><div class="body">'
                   f'<div class="muted">{h(full_time(e.timestamp))} · source line {e.line}'
                   + (f" · tool {h(e.tool)}" if e.tool else "")
                   + (f" · {h(e.status)}" if e.status else "") + "</div>")
        for name, content in detail_sections(e):
            if name == "diff":
                lines = []
                for line in content.splitlines():
                    cls = "add" if line.startswith("+") and not line.startswith("+++") else (
                        "del" if line.startswith("-") and not line.startswith("---") else "")
                    lines.append(f'<span class="{cls}">{h(line)}</span>' if cls else h(line))
                rendered = "\n".join(lines)
            else:
                rendered = h(content)
            out.append(f'<div class="label">{h(name)}</div><pre>{rendered}</pre>')
        out.append("</div></details>")
    if s.warnings:
        out.append("<h2>Parse warnings</h2><ul>" + "".join(f"<li>{h(w)}</li>" for w in s.warnings) + "</ul>")
    out += ["</main>", "<script>" + _JS + "</script>", "</body></html>", ""]
    return "\n".join(out)
