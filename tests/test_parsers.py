
import gzip
import json
import tempfile
import unittest
from pathlib import Path

from agent_flight_recorder import RecorderError, load_session
from agent_flight_recorder.actions import (code_mode_calls, command_text, normalize_path,
                                             parse_patch, path_matches, shell_reads)
from agent_flight_recorder.parser import codex_output, parse_records

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def parse(records, agent="auto"):
    return parse_records(list(enumerate(records, 1)), "session.jsonl", agent=agent)


def claude_call(name, args, cid="t1"):
    return {"type": "assistant", "sessionId": "s", "cwd": "/work",
            "timestamp": "2026-01-01T00:00:00Z",
            "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": cid, "name": name, "input": args}]}}


def claude_result(content, cid="t1", error=False, **extra):
    return dict({"type": "user", "sessionId": "s", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": cid, "content": content, "is_error": error}]}}, **extra)


def cx(kind, **payload):
    return {"timestamp": "2026-01-01T00:00:01Z", "type": "response_item",
            "payload": dict(type=kind, **payload)}


def ce(kind, **payload):
    return {"timestamp": "2026-01-01T00:00:02Z", "type": "event_msg",
            "payload": dict(type=kind, **payload)}


META = {"timestamp": "2026-01-01T00:00:00Z", "type": "session_meta",
        "payload": {"id": "codex-1", "cwd": "/work"}}


def fn(name, args, cid="c1"):
    return cx("function_call", name=name, arguments=json.dumps(args), call_id=cid)


class ClaudeTests(unittest.TestCase):
    def test_example(self):
        s = load_session(EXAMPLES / "claude-session.jsonl")
        self.assertEqual(s.agent, "claude")
        self.assertEqual(s.project, "/home/dev/shop-api")
        self.assertEqual(s.branch, "fix/discount")
        self.assertEqual(len(s.events), 14)
        self.assertEqual([e.step for e in s.events], list(range(1, 15)))
        self.assertEqual(s.summary()["errors"], 1)
        self.assertEqual(s.events[8].exit_code, 1)

    def test_structured_diff(self):
        s = load_session(EXAMPLES / "claude-session.jsonl")
        self.assertIn("@@ -1,4 +1,4 @@", s.events[6].files[0].diff)

    def test_multi_edit_and_write(self):
        s = load_session(EXAMPLES / "claude-session.jsonl")
        multi = s.events[9]
        self.assertEqual(multi.tool, "MultiEdit")
        self.assertIn("+    if percent < 0 or percent > 100:", multi.files[0].diff)
        self.assertEqual(s.events[10].type, "file_write")
        self.assertEqual(s.events[10].files[0].path, "tests/test_free_checkout.py")

    def test_tool_results_are_not_user_prompts(self):
        s = load_session(EXAMPLES / "claude-session.jsonl")
        self.assertEqual(sum(e.type == "user_prompt" for e in s.events), 1)

    def test_parallel_results_match_ids(self):
        s = parse([
            claude_call("Read", {"file_path": "/work/a"}, "a"),
            claude_call("Read", {"file_path": "/work/b"}, "b"),
            claude_result([{"type": "text", "text": "B failed"}], "b", True),
            claude_result("A ok", "a"),
        ])
        self.assertEqual([e.output for e in s.events], ["A ok", "B failed"])
        self.assertEqual([e.is_error for e in s.events], [False, True])
        self.assertEqual(s.events[0].files[0].path, "a")

    def test_duplicate_uuid_ignored(self):
        r = {"type": "user", "uuid": "u1", "message": {"content": "hello"}}
        self.assertEqual(len(parse([r, r]).events), 1)

    def test_unknown_record_kept(self):
        s = parse([claude_call("Read", {"file_path": "a"}),
                   {"type": "brand_new_event", "message": "surprise"}])
        self.assertEqual(s.events[-1].type, "generic")
        self.assertIn("brand_new_event", s.events[-1].summary)
        self.assertEqual(s.events[-1].input["message"], "surprise")

    def test_unknown_content_block(self):
        s = parse([{"type": "assistant", "message": {"content": [{"type": "future_block"}]}}])
        self.assertEqual(s.events[0].type, "generic")

    def test_orphans_and_pending(self):
        s = parse([claude_result("bad", "missing", True),
                   claude_result("orphan", "missing2"),
                   claude_call("Bash", {"command": "sleep 1"}, "p")])
        self.assertEqual([e.type for e in s.events], ["error", "generic", "command"])
        self.assertEqual(s.events[-1].status, "pending")

    def test_write_uses_original_file(self):
        s = parse([claude_call("Write", {"file_path": "/work/a", "content": "new\n"}),
                   claude_result("ok", toolUseResult={"originalFile": "old\n", "content": "new\n"})])
        diff = s.events[0].files[0].diff
        self.assertIn("-old", diff)
        self.assertIn("+new", diff)

    def test_generated_edit_diff(self):
        s = parse([claude_call("Edit", {"file_path": "/work/a", "old_string": "x", "new_string": "y"})])
        self.assertIn("@@ recorded fragment @@", s.events[0].files[0].diff)

    def test_metadata_thinking_and_sidechain(self):
        side = claude_call("Read", {"file_path": "a"})
        side["isSidechain"] = True
        s = parse([
            {"type": "user", "isMeta": True, "message": {"content": "injected"}},
            {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "hmm"}]}},
            {"type": "file-history-snapshot", "snapshot": {}},
            {"type": "custom-title", "customTitle": "My title"},
            side,
        ])
        self.assertEqual(len(s.events), 1)
        self.assertTrue(s.events[0].sidechain)
        self.assertEqual(len(s.metadata), 4)
        self.assertEqual(s.title, "My title")

    def test_system_and_api_errors(self):
        s = parse([{"type": "system", "subtype": "api_error", "content": "overloaded"},
                   {"type": "assistant", "isApiErrorMessage": True,
                    "message": {"content": "request failed"}}])
        self.assertEqual([e.type for e in s.events], ["error", "error"])
        self.assertTrue(all(e.is_error for e in s.events))

    def test_notebook_and_interrupted_command(self):
        s = parse([
            claude_call("NotebookEdit", {"notebook_path": "/work/n.ipynb", "new_source": "print(1)"}, "n"),
            claude_call("Bash", {"command": "make"}, "b"),
            claude_result("", "b", toolUseResult={"interrupted": True, "stdout": "", "stderr": "stopped"}),
        ])
        self.assertEqual(s.events[0].files[0].path, "n.ipynb")
        self.assertTrue(s.events[1].is_error)
        self.assertEqual(s.events[1].output, "stopped")


class CodexTests(unittest.TestCase):
    def test_classic_example(self):
        s = load_session(EXAMPLES / "codex-session.jsonl")
        self.assertEqual(s.agent, "codex")
        self.assertEqual(len(s.events), 8)
        self.assertEqual(s.events[1].command, "cat shop/checkout.py")
        self.assertEqual(s.events[1].files[0].path, "shop/checkout.py")
        self.assertEqual(s.events[3].type, "file_edit")
        self.assertEqual([f.action for f in s.events[3].files], ["edit", "write"])
        self.assertEqual(s.events[4].exit_code, 1)
        self.assertTrue(s.events[4].is_error)
        self.assertEqual(s.events[6].exit_code, 0)

    def test_code_mode_example(self):
        s = load_session(EXAMPLES / "codex-code-mode.jsonl")
        self.assertEqual([e.type for e in s.events],
                         ["user_prompt", "command", "file_edit", "command", "assistant_message", "generic"])
        self.assertEqual([(f.path, f.action) for f in s.events[2].files],
                         [("weather/storage.py", "edit"), ("weather/cache.py", "delete")])
        self.assertEqual(s.events[3].exit_code, 1)

    def test_multistep_code_mode(self):
        script = ('await tools.exec_command({cmd: "pytest -q"});\n'
                  "await tools.exec_command({cmd: 'echo done'});")
        s = parse([
            META,
            cx("custom_tool_call", name="exec", call_id="p", input=script),
            ce("item_completed", item={"type": "CommandExecution", "id": "x1",
                                       "command": ["bash", "-lc", "pytest -q"], "exit_code": 2,
                                       "aggregated_output": "failed"}),
            ce("item_completed", item={"type": "CommandExecution", "id": "x2",
                                       "command": ["bash", "-lc", "echo done"], "exit_code": 0,
                                       "aggregated_output": "done"}),
            cx("custom_tool_call_output", call_id="p", output="Script completed\nOutput:\n"),
        ])
        self.assertEqual([(e.command, e.exit_code) for e in s.events],
                         [("pytest -q", 2), ("echo done", 0)])

    def test_dynamic_code_mode_uses_recorded_items(self):
        s = parse([
            META,
            cx("custom_tool_call", name="exec", call_id="p",
               input="for (const c of cmds) { await tools.exec_command({cmd: c}); }"),
            ce("item_completed", item={"type": "CommandExecution", "id": "x",
                                       "command": "ls", "exit_code": 0, "aggregated_output": "a"}),
            cx("custom_tool_call_output", call_id="p", output="done"),
        ])
        self.assertEqual([e.type for e in s.events], ["command"])
        self.assertEqual(s.events[0].command, "ls")

    def test_shell_patch(self):
        cmd = "apply_patch <<'PATCH'\n*** Begin Patch\n*** Delete File: old.txt\n*** End Patch\nPATCH"
        s = parse([META, fn("shell_command", {"command": cmd})])
        self.assertEqual(s.events[0].type, "file_edit")
        self.assertEqual(s.events[0].files[0].action, "delete")

    def test_apply_patch_function_and_failure(self):
        patch = "*** Begin Patch\n*** Add File: a.txt\n+a\n*** End Patch"
        s = parse([META, fn("apply_patch", {"input": patch}),
                   cx("function_call_output", call_id="c1",
                      output="apply_patch verification failed: a.txt already exists")])
        self.assertEqual(s.events[0].type, "file_write")
        self.assertTrue(s.events[0].is_error)

    def test_output_formats(self):
        legacy = codex_output(json.dumps({"output": "oops", "metadata": {"exit_code": 3}}))
        self.assertEqual((legacy["text"], legacy["code"]), ("oops", 3))
        text = codex_output("Exit code: 4\nWall time: 0.1 seconds\nOutput:\nbad")
        self.assertEqual((text["text"], text["code"]), ("bad", 4))
        running = codex_output("Chunk ID: x\nWall time: 1 seconds\nProcess running with session ID 8\nOutput:\n")
        self.assertTrue(running["running"])
        body = codex_output("Exit code: 0\nOutput:\nExit code: 9")
        self.assertEqual(body["code"], 0)
        self.assertEqual(codex_output({"success": False, "content": "no"})["failed"], True)

    def test_reading_file_content_does_not_create_false_error(self):
        s = parse([META, fn("read_file", {"path": "/work/log"}),
                   cx("function_call_output", call_id="c1", output="first line\nProcess exited with code 5")])
        self.assertFalse(s.events[0].is_error)

    def test_repeated_messages_deduplicated_one_to_one(self):
        msg = cx("message", role="user", content=[{"type": "input_text", "text": "again"}])
        s = parse([META, ce("user_message", message="again"), msg, msg,
                   ce("user_message", message="again"), ce("user_message", message="again")])
        self.assertEqual(sum(e.type == "user_prompt" for e in s.events), 3)

    def test_context_separated_per_block(self):
        s = parse([META, cx("message", role="developer", content="rules"),
                   cx("message", role="user", content=[
                       {"type": "input_text", "text": "<environment_context>x</environment_context>"},
                       {"type": "input_text", "text": "Real request"}])])
        self.assertEqual([e.text for e in s.events], ["Real request"])

    def test_legacy_and_exec_formats(self):
        legacy = parse([
            {"id": "old", "timestamp": "2025-01-01T00:00:00Z", "instructions": ""},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
            {"type": "local_shell_call", "call_id": "l", "action": {"command": ["ls", "-a"]}},
        ])
        self.assertEqual(legacy.id, "old")
        self.assertEqual([e.type for e in legacy.events], ["user_prompt", "command"])
        stream = parse([
            {"type": "thread.started", "thread_id": "th"},
            {"type": "item.completed", "item": {"id": "i", "type": "command_execution",
                                               "command": "false", "exit_code": 1, "aggregated_output": ""}},
        ])
        self.assertEqual(stream.id, "th")
        self.assertTrue(stream.events[0].is_error)

    def test_errors_and_unknown(self):
        s = parse([META, ce("error", message="network down"), ce("turn_aborted", reason="interrupted"),
                   ce("mystery", message="?"), cx("future_response")])
        self.assertEqual([e.type for e in s.events], ["error", "error", "generic", "generic"])

    def test_working_directory_change(self):
        s = parse([META, {"type": "turn_context", "payload": {"cwd": "/work/sub"}},
                   fn("exec_command", {"cmd": "cat a.py"})])
        self.assertEqual(s.events[0].files[0].path, "sub/a.py")

    def test_mirrored_only_events(self):
        s = parse([META,
                   ce("exec_command_end", call_id="a", command=["cat", "x"], exit_code=0,
                      aggregated_output="x"),
                   ce("patch_apply_end", call_id="b", success=False,
                      changes={"x": {"type": "delete", "content": "x"}}, stderr="denied")])
        self.assertEqual([e.type for e in s.events], ["command", "file_edit"])
        self.assertTrue(s.events[1].is_error)

    def test_forked_session_keeps_first_metadata(self):
        second = {"type": "session_meta", "payload": {"id": "parent", "cwd": "/other"}}
        s = parse([META, second])
        self.assertEqual((s.id, s.project), ("codex-1", "/work"))


class MalformedTests(unittest.TestCase):
    def test_bad_lines_bom_and_gzip(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "s.jsonl.gz"
            good = json.dumps(claude_call("Read", {"file_path": "a"})).encode()
            with gzip.open(str(p), "wb") as f:
                f.write(b"\xef\xbb\xbf" + good + b"\n\n[1,2]\n\xff\n{\"type\":")
            s = load_session(p)
            self.assertEqual(len(s.events), 1)
            self.assertEqual(len(s.warnings), 4)

    def test_empty_and_unknown(self):
        self.assertEqual(parse([]).events, [])
        s = parse([{"type": "other"}, {"type": {"nested": 1}}])
        self.assertEqual([e.type for e in s.events], ["generic", "generic"])

    def test_wrong_field_types_do_not_crash(self):
        weird = [None, 1, "text", [], {}, [None], {"a": []}]
        records = []
        for w in weird:
            records.extend([
                {"type": "user", "message": w},
                {"type": "assistant", "message": {"content": [w]}},
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "name": w, "input": w, "id": w}]}},
                {"type": "system", "content": w},
                {"type": "session_meta", "payload": w},
                {"type": "response_item", "payload": w},
                {"type": "event_msg", "payload": {"type": "item_completed", "item": w}},
                {"type": "response_item", "payload": {"type": "message", "role": w, "content": w}},
                {"type": "response_item", "payload": {"type": "function_call", "name": "shell",
                                                     "arguments": w, "call_id": "x"}},
            ])
        for agent in ("claude", "codex"):
            s = parse(records, agent=agent)
            self.assertIsInstance(s.to_dict(), dict)

    def test_missing_file(self):
        with self.assertRaises(RecorderError):
            load_session("/nonexistent/session.jsonl")

    def test_invalid_timestamps(self):
        from agent_flight_recorder.model import timestamp
        self.assertIsNone(timestamp("yesterday"))
        self.assertIsNone(timestamp(True))
        self.assertEqual(timestamp("2026-01-01T01:00:00.5+01:00"), "2026-01-01T00:00:00.500Z")
        self.assertEqual(timestamp("2026-01-01T00:00:00.123456789Z"), "2026-01-01T00:00:00.123Z")


class ActionTests(unittest.TestCase):
    def test_paths(self):
        self.assertEqual(normalize_path("/work/src/../a.py", "/work"), "a.py")
        self.assertEqual(normalize_path("file:///work/a%20b.py", "/work"), "a b.py")
        self.assertEqual(normalize_path("C:\\work\\a.py", "C:\\work"), "a.py")
        self.assertTrue(path_matches("src/a.py", "a.py"))
        self.assertFalse(path_matches("src/data.py", "a.py"))
        self.assertTrue(path_matches("src/a.py", "/work/src/a.py", "/work"))
        self.assertTrue(path_matches("src/a.py", "*.py"))
        self.assertFalse(path_matches("src/a.py", "/other/a.py", "/work"))

    def test_shell_reads(self):
        self.assertEqual(shell_reads("cat a.py b.py | grep x && head -n 5 c.py"), ["a.py", "b.py", "c.py"])
        self.assertEqual(shell_reads("sed -n '1,20p' file.txt"), ["file.txt"])
        self.assertEqual(shell_reads("sed -i 's/a/b/' file.txt"), [])
        self.assertEqual(shell_reads("cat > out.txt"), [])
        self.assertEqual(shell_reads("cat 'unterminated"), [])
        self.assertEqual(command_text(["/bin/zsh", "-lc", "echo hi"]), "echo hi")

    def test_patch_parser(self):
        p = parse_patch("*** Begin Patch\n*** Add File: a\n+one\n*** Update File: b\n@@\n-x\n+y\n*** End Patch")
        self.assertEqual([(f.path, f.action) for f in p], [("a", "write"), ("b", "edit")])

    def test_code_mode_ignores_calls_inside_strings(self):
        script = 'tools.apply_patch("*** Begin Patch\\n*** Add File: a\\n+tools.exec_command({cmd:1})\\n*** End Patch")'
        calls, total = code_mode_calls(script)
        self.assertEqual(total, 1)
        self.assertEqual(calls[0][0], "apply_patch")

    def test_code_mode_dynamic_strings_not_extracted(self):
        tick = chr(96)
        calls, total = code_mode_calls("tools.exec_command({cmd: " + tick + "$" + "{x}" + tick + "})")
        self.assertEqual(calls, [])
        self.assertEqual(total, 1)
