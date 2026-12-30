
import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_flight_recorder import load_session
from agent_flight_recorder.analysis import diagnosis, file_summary, replay_state
from agent_flight_recorder.cli import main
from agent_flight_recorder.parser import parse_records
from agent_flight_recorder.render import export_session, redact_session

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
CLAUDE = str(EXAMPLES / "claude-session.jsonl")
CODEX = str(EXAMPLES / "codex-session.jsonl")
ROOT = str(EXAMPLES)


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        env = mock.patch.dict(os.environ, {
            "CLAUDE_CONFIG_DIR": str(self.home / ".claude"),
            "CODEX_HOME": str(self.home / ".codex"),
        })
        env.start()
        self.addCleanup(env.stop)

    def run_cli(self, *args, code=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                result = main(list(args))
            except SystemExit as exc:
                result = exc.code
        self.assertEqual(result, code, msg=out.getvalue() + err.getvalue())
        return out.getvalue(), err.getvalue()

    def install(self):
        a = self.home / ".claude" / "projects" / "-home-dev-shop-api" / "a.jsonl"
        b = self.home / ".codex" / "sessions" / "2026" / "12" / "29" / "rollout-b.jsonl"
        a.parent.mkdir(parents=True)
        b.parent.mkdir(parents=True)
        shutil.copy(CLAUDE, a)
        shutil.copy(CODEX, b)

    def test_default_discovery(self):
        out, _ = self.run_cli("sessions")
        self.assertIn("No sessions found", out)
        self.install()
        out, _ = self.run_cli("sessions", "--json")
        self.assertEqual([s["agent"] for s in json.loads(out)], ["codex", "claude"])

    def test_sessions_filters(self):
        out, _ = self.run_cli("sessions", "--root", ROOT, "--agent", "claude", "--json")
        data = json.loads(out)
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["duration_seconds"], 168)
        out, _ = self.run_cli("sessions", "--root", ROOT, "--project", "weather")
        self.assertIn("weather-cli", out)
        self.assertNotIn("shop-api", out)
        out, _ = self.run_cli("sessions", "--root", ROOT, "--limit", "1", "--full")
        self.assertIn("codex-code-mode.jsonl", out)

    def test_duplicate_roots(self):
        out, _ = self.run_cli("sessions", "--root", ROOT, "--root", CLAUDE, "--json")
        self.assertEqual(len(json.loads(out)), 3)

    def test_resolve_ids(self):
        out, _ = self.run_cli("timeline", "c1a0", "--root", ROOT, "--json")
        self.assertEqual(len(json.loads(out)), 14)
        out, _ = self.run_cli("timeline", "latest", "--root", ROOT)
        self.assertIn("weather-cli", out)
        _, err = self.run_cli("timeline", "019b7d20", "--root", ROOT, code=2)
        self.assertIn("ambiguous", err)
        self.run_cli("timeline", "missing", "--root", ROOT, code=2)
        self.run_cli("timeline", "./missing.jsonl", code=2)
        self.run_cli("sessions", "--root", str(self.home / "none"), code=2)

    def ids(self, *args):
        out, _ = self.run_cli("timeline", CLAUDE, "--json", *args)
        return [e["step"] for e in json.loads(out)]

    def test_timeline_filters(self):
        self.assertEqual(self.ids("--type", "changes"), [7, 10, 11])
        self.assertEqual(self.ids("--type", "file_write", "--type", "file_read"), [5, 6, 11])
        self.assertEqual(self.ids("--path", "coupons.py"), [6])
        self.assertEqual(self.ids("--errors-only"), [9])
        self.assertEqual(self.ids("--grep", "ASSERT 1000"), [9])
        self.assertEqual(self.ids("--grep", "ASSERT 1000", "--case-sensitive"), [])
        self.assertEqual(self.ids("--limit", "2"), [1, 2])
        self.assertEqual(self.ids("--type", "metadata"), [0])
        self.run_cli("timeline", CLAUDE, "--type", "bad", code=2)
        self.run_cli("timeline", CLAUDE, "--grep", "[", code=2)

    def test_color(self):
        out, _ = self.run_cli("timeline", CLAUDE)
        self.assertNotIn("\x1b", out)
        out, _ = self.run_cli("timeline", CLAUDE, "--color", "always")
        self.assertIn("\x1b[", out)

    def test_files(self):
        out, _ = self.run_cli("files", CLAUDE, "--changed", "--json")
        data = json.loads(out)
        self.assertEqual([f["path"] for f in data], ["shop/pricing.py", "tests/test_free_checkout.py"])
        self.assertEqual((data[0]["reads"], data[0]["edits"], data[0]["first_step"], data[0]["last_step"]),
                         (1, 2, 5, 10))

    def test_failed_changes_not_counted_as_changes(self):
        records = [
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "1", "name": "Write", "input": {"file_path": "a", "content": "x"}}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "1", "is_error": True, "content": "denied"}]}},
        ]
        s = parse_records(list(enumerate(records, 1)))
        f = file_summary(s)[0]
        self.assertEqual((f["writes"], f["failed"]), (0, 1))

    def test_blame(self):
        out, _ = self.run_cli("blame", "pricing.py", "--root", ROOT, "--json")
        self.assertEqual([x["step"] for x in json.loads(out)], [7, 10])
        out, _ = self.run_cli("blame", "checkout.py", "--root", ROOT, "--limit", "1", "--no-diff")
        self.assertIn("step 6", out)
        self.assertNotIn("+++", out)
        out, _ = self.run_cli("blame", "nothing.py", "--root", ROOT)
        self.assertIn("No recorded changes", out)

    def test_blame_failed_option(self):
        p = self.home / "failed.jsonl"
        rows = [
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "1", "name": "Write", "input": {"file_path": "a", "content": "x"}}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "1", "is_error": True, "content": "denied"}]}},
        ]
        p.write_text("".join(json.dumps(r) + "\n" for r in rows))
        out, _ = self.run_cli("blame", "a", "--session", str(p), "--json")
        self.assertEqual(json.loads(out), [])
        out, _ = self.run_cli("blame", "a", "--session", str(p), "--include-failed", "--json")
        self.assertEqual(len(json.loads(out)), 1)

    def test_diagnosis(self):
        s = load_session(CLAUDE)
        d = diagnosis(s)
        self.assertEqual(d["failure"].step, 9)
        self.assertEqual([e.step for e in d["edits"]], [7])
        self.assertEqual(d["recovered_at"], 12)
        out, _ = self.run_cli("replay", CODEX)
        self.assertIn("First failure: step 5", out)
        self.assertIn("MINIMUM_ORDER", out)

    def test_diagnosis_specific_failure(self):
        s = load_session(CODEX)
        self.assertEqual(diagnosis(s, failure=5, context=0)["edits"], [])
        self.run_cli("replay", CODEX, "--failure", "1", code=2)
        p = self.home / "ok.jsonl"
        p.write_text(json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n")
        out, _ = self.run_cli("replay", str(p))
        self.assertIn("No failures recorded", out)

    def test_replay_range(self):
        out, _ = self.run_cli("replay", CLAUDE, "--from", "6", "--to", "8", "--json")
        data = json.loads(out)
        self.assertEqual([e["step"] for e in data["events"]], [6, 7, 8])
        self.assertEqual(data["state"]["files_changed"], ["shop/pricing.py"])
        self.assertEqual(data["state"]["failed_steps"], [])
        out, _ = self.run_cli("replay", CLAUDE, "--to", "1")
        self.assertIn("State after step 1", out)
        for args in [("--from", "0"), ("--to", "99"), ("--from", "5", "--to", "2"),
                     ("--to", "2", "--diagnose"), ("--interactive", "--json")]:
            self.run_cli("replay", CLAUDE, *args, code=2)

    def test_replay_includes_todos(self):
        state = replay_state(load_session(CLAUDE), 14)
        self.assertIn("[x] Fix discount", state["todos"])

    def test_interactive(self):
        with mock.patch("builtins.input", side_effect=["", "b", "n", "q"]):
            out, _ = self.run_cli("replay", CLAUDE, "--interactive", "--from", "3")
        self.assertEqual(
            [line for line in out.splitlines() if line.startswith("--- State")],
            [f"--- State after step {n} ---" for n in (3, 4, 3, 9)])
        with mock.patch("builtins.input", side_effect=EOFError):
            self.run_cli("replay", CLAUDE, "--interactive")

    def test_exports(self):
        for fmt in ("md", "html", "json"):
            out, _ = self.run_cli("export", CLAUDE, "--format", fmt)
            self.assertIn("shop/pricing.py", out)
        target = self.home / "report.html"
        self.run_cli("export", CLAUDE, "-o", str(target), "--errors-only")
        content = target.read_text()
        self.assertIn('id="step-9"', content)
        self.assertNotIn('id="step-8"', content)
        self.run_cli("export", CLAUDE, "-o", str(target), code=2)
        self.run_cli("export", CLAUDE, "-o", str(target), "--force", "--format", "json")
        self.assertEqual(json.loads(target.read_text())["schema_version"], 1)

    def test_export_protects_input(self):
        p = self.home / "input.jsonl"
        shutil.copy(CLAUDE, p)
        before = p.read_bytes()
        self.run_cli("export", str(p), "-o", str(p), "--force", code=2)
        self.assertEqual(before, p.read_bytes())
        link = self.home / "link.html"
        try:
            link.symlink_to(p)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        self.run_cli("export", CLAUDE, "-o", str(link), "--force", code=2)

    def test_warnings(self):
        p = self.home / "partial.jsonl"
        p.write_text(Path(CODEX).read_text() + '{"type":')
        _, err = self.run_cli("timeline", str(p))
        self.assertIn("invalid or incomplete JSON", err)
        _, err = self.run_cli("timeline", str(p), "--quiet")
        self.assertEqual(err, "")


class SafetyTests(unittest.TestCase):
    def session(self, text):
        return parse_records([(1, {"type": "user", "message": {"content": text}})])

    def test_html_escapes_and_is_self_contained(self):
        tick = chr(96)
        payload = '<script>alert("x")</script><img src="https://example.com/x">' + tick * 5
        s = self.session(payload)
        out = export_session(s, "html")
        self.assertNotIn("<script>alert", out)
        self.assertNotIn("<img", out)
        self.assertIn("&lt;script&gt;", out)
        self.assertEqual(out.count("<script>"), 1)
        self.assertIn(tick * 6, export_session(s, "md"))

    def test_terminal_controls_removed(self):
        from agent_flight_recorder.render import details
        s = self.session("hello\x1b[31m red\x07")
        out = details(s.events[0])
        self.assertNotIn("\x1b", out)
        self.assertNotIn("\x07", out)

    def test_redaction(self):
        token = "ghp_" + "A" * 30
        s = self.session("password=hunter2 token " + token)
        s.events[0].input = {"api_key": "abc", "nested": ["Bearer abcdefghijklmnop"]}
        red = redact_session(s)
        out = export_session(red, "json")
        for secret in ("hunter2", token, "abcdefghijklmnop", '"abc"'):
            self.assertNotIn(secret, out)
        self.assertIn("hunter2", s.events[0].text)

    def test_surrogates_do_not_break_reports(self):
        s = self.session("bad \ud800 text")
        export_session(s, "html").encode("utf-8")
