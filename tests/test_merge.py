import contextlib
import gzip
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_flight_recorder import load_session
from agent_flight_recorder.cli import main
from agent_flight_recorder.merge import merge_sessions


def user(text, second, uid, session="parent"):
    rec = {"type": "user", "sessionId": session, "cwd": "/project", "uuid": uid,
           "message": {"role": "user", "content": text}}
    if second is not None:
        rec["timestamp"] = f"2026-12-29T15:00:{second:02d}Z"
    return rec


def tool(second, uid, path="/project/child.py", session="parent", call="call-1"):
    return {"type": "assistant", "sessionId": session, "cwd": "/project", "uuid": uid,
            "timestamp": f"2026-12-29T15:00:{second:02d}Z",
            "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": call, "name": "Write",
                 "input": {"file_path": path, "content": "hello\n"}}]}}


class MergeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.root / ".claude"),
                                           "CODEX_HOME": str(self.root / ".codex")})
        env.start()
        self.addCleanup(env.stop)
        self.start = user("Start work", 0, "u1")
        self.end = user("Finished later", 30, "u2")
        self.parent = self.write("parent.jsonl", [self.start, self.end])
        self.child = self.write("parent/subagents/agent-a.jsonl", [
            {"type": "summary", "summary": "Child task"},
            user("Inspect files", 10, "c1"),
            tool(20, "c2"),
        ])

    def write(self, name, records):
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        data = "".join(json.dumps(x) + "\n" for x in records).encode()
        if name.endswith(".gz"):
            data = gzip.compress(data)
        p.write_bytes(data)
        return p

    def cli(self, *args, code=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = main(list(map(str, args)))
        self.assertEqual(result, code, out.getvalue() + err.getvalue())
        return out.getvalue(), err.getvalue()

    def test_chronological_merge_and_provenance(self):
        base = load_session(self.parent)
        merged = merge_sessions(base, include_subagents=True)
        self.assertEqual([e.summary for e in merged.events], ["Start work", "Inspect files", "child.py", "Finished later"])
        self.assertEqual([e.step for e in merged.events], [1, 2, 3, 4])
        child = merged.events[2]
        self.assertTrue(child.sidechain)
        self.assertEqual(child.origin, "agent-a")
        self.assertEqual(child.origin_source, str(self.child))
        self.assertEqual(child.line, 3)
        self.assertEqual(len(base.events), 2)

    def test_default_and_merged_cli_output(self):
        out, _ = self.cli("timeline", self.parent, "--json")
        self.assertEqual(len(json.loads(out)), 2)
        self.assertNotIn("origin", json.loads(out)[0])
        out, _ = self.cli("timeline", self.parent, "--include-subagents")
        self.assertIn("[subagent: agent-a]", out)
        self.assertIn("Merged: agent-a", out)
        out, _ = self.cli("files", self.parent, "--include-subagents", "--json")
        self.assertIn("child.py", out)

    def test_metadata_is_ordered_by_time(self):
        child = self.write("parent/subagents/agent-b.jsonl", [
            {"type": "system", "timestamp": "2026-12-29T15:00:15Z", "uuid": "m1", "content": "middle context",
             "sessionId": "parent", "isSidechain": True},
            user("Nested task", 16, "n1")])
        nested = self.root / "parent/subagents/workflows/run1"
        nested.mkdir(parents=True)
        child.rename(nested / "agent-b.jsonl")
        out, _ = self.cli("timeline", self.parent, "--include-subagents", "--include-metadata", "--json")
        events = json.loads(out)
        texts = [e["summary"] for e in events]
        nested_events = [e for e in events if e.get("origin", "").startswith("workflows/")]
        self.assertTrue(nested_events)
        meta = [e for e in events if e["type"] == "metadata"]
        self.assertTrue(meta)
        self.assertLess(texts.index("Inspect files"), texts.index("Nested task"))

    def test_resumed_session_deduplicates_claude_records(self):
        pending = tool(5, "t1", "/project/a.py")
        self.write("parent.jsonl", [self.start, pending])
        completed = {"type": "user", "sessionId": "parent", "uuid": "r1",
                     "timestamp": "2026-12-29T15:00:06Z",
                     "message": {"role": "user", "content": [
                         {"type": "tool_result", "tool_use_id": "call-1", "content": "written"}]}}
        resumed = self.write("resumed.jsonl", [self.start, pending, completed,
                                               user("Continued", 40, "u3", session="resumed")])
        out, _ = self.cli("export", self.parent, "--merge", resumed, "--format", "json")
        data = json.loads(out)
        self.assertEqual([e["type"] for e in data["events"]], ["user_prompt", "file_write", "user_prompt"])
        self.assertEqual(data["events"][1]["status"], "ok")
        self.assertEqual(data["events"][1]["output"], "written")
        self.assertEqual(data["session"]["merged_sources"][0]["kind"], "session")
        again = merge_sessions(load_session(self.parent), others=[load_session(self.parent)])
        self.assertEqual(len(again.events), 2)

    def test_resolve_parent_and_latest_despite_shared_child_id(self):
        self.write("parent/subagents/agent-a.jsonl", [user("Later child activity", 50, "c9")])
        out, _ = self.cli("timeline", "parent", "--root", self.root, "--include-subagents", "--json")
        self.assertEqual(json.loads(out)[0]["summary"], "Start work")
        out, _ = self.cli("timeline", "par", "--root", self.root, "--json")
        self.assertEqual(len(json.loads(out)), 2)
        out, _ = self.cli("timeline", "latest", "--root", self.root, "--json")
        self.assertEqual(json.loads(out)[0]["summary"], "Start work")
        out, _ = self.cli("timeline", "agent-a", "--root", self.root, "--json")
        self.assertEqual(json.loads(out)[0]["summary"], "Later child activity")

    def test_bad_child_is_reported_and_skipped(self):
        bad = self.root / "parent/subagents/agent-bad.jsonl.gz"
        bad.write_bytes(b"not gzip")
        out, err = self.cli("timeline", self.parent, "--include-subagents")
        self.assertIn("cannot read file", err)
        self.assertIn("Inspect files", out)

    def test_exports_protect_child_inputs_and_label_sources(self):
        before = self.child.read_bytes()
        self.cli("export", self.parent, "--include-subagents", "--format", "md",
                 "-o", self.child, "--force", code=2)
        self.assertEqual(self.child.read_bytes(), before)
        for fmt in ("md", "html"):
            out, _ = self.cli("export", self.parent, "--include-subagents", "--format", fmt)
            self.assertIn("agent-a", out)

    def test_gzip_undated_events_and_absent_children(self):
        parent = self.write("z/z.jsonl.gz", [user("one", 0, "z1"), user("undated", None, "z2"),
                                             user("three", 20, "z3")])
        self.write("z/z/subagents/agent-z.jsonl.gz", [user("child", 10, "z4")])
        merged = merge_sessions(load_session(parent), include_subagents=True)
        self.assertEqual([e.summary for e in merged.events], ["one", "undated", "child", "three"])
        alone = self.write("alone.jsonl", [self.start])
        merged = merge_sessions(load_session(alone), include_subagents=True)
        self.assertEqual(merged.to_dict(), load_session(alone).to_dict())

    def test_child_in_another_worktree_keeps_distinct_path(self):
        rec = tool(10, "w1", "/worktree/a.py")
        rec["cwd"] = "/worktree"
        self.write("parent/subagents/agent-a.jsonl", [rec])
        merged = merge_sessions(load_session(self.parent), include_subagents=True)
        self.assertEqual(merged.events[1].paths, ["/worktree/a.py"])


if __name__ == "__main__":
    unittest.main()
