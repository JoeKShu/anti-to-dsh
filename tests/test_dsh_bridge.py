# -*- coding: utf-8 -*-
"""Unit tests for dsh-bridge.py (stdlib unittest only, zero network)."""

import argparse
import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
MAIN_PATH = ROOT / "plugin" / "anti-to-dsh" / "skills" / "dsh-supervisor" / "scripts" / "dsh-bridge.py"

_spec = importlib.util.spec_from_file_location("dsh_bridge_under_test", MAIN_PATH)
dsh_bridge = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = dsh_bridge
_spec.loader.exec_module(dsh_bridge)


def capture_stdout(fn):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        result = fn()
    return result, buf.getvalue()


class ReadTextArgTests(unittest.TestCase):
    def test_file_with_bom_takes_priority(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "msg.txt"
            p.write_bytes(b"\xef\xbb\xbfhello\nworld\n")
            self.assertEqual(dsh_bridge.read_text_arg(None, str(p)), "hello\nworld\n")
            self.assertEqual(dsh_bridge.read_text_arg("-", str(p)), "hello\nworld\n")

    def test_file_and_positional_text_conflict(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "msg.txt"
            p.write_text("from file", encoding="utf-8")
            with self.assertRaises(dsh_bridge.BridgeError):
                dsh_bridge.read_text_arg("inline text", str(p))

    def test_missing_file_raises_bridge_error(self):
        with tempfile.TemporaryDirectory() as td:
            missing = str(Path(td) / "nope.txt")
            with self.assertRaises(dsh_bridge.BridgeError):
                dsh_bridge.read_text_arg(None, missing)

    def test_stdin_when_missing_or_dash(self):
        with mock.patch.object(dsh_bridge.sys, "stdin", io.StringIO("from stdin")):
            self.assertEqual(dsh_bridge.read_text_arg(None), "from stdin")
        with mock.patch.object(dsh_bridge.sys, "stdin", io.StringIO("dash stdin")):
            self.assertEqual(dsh_bridge.read_text_arg("-"), "dash stdin")


class ExtractModifiedPathsTests(unittest.TestCase):
    def test_write_and_edit(self):
        self.assertEqual(dsh_bridge.extract_modified_paths("write", {"path": "a.py"}), ["a.py"])
        self.assertEqual(dsh_bridge.extract_modified_paths("edit", {"file_path": "b.py"}), ["b.py"])
        self.assertEqual(
            dsh_bridge.extract_modified_paths("edit", json.dumps({"filePath": "c.py"})),
            ["c.py"],
        )

    def test_apply_patch_headers(self):
        patch = "*** Begin Patch\n*** Update File: src/a.py\n@@\n*** Add File: src/b.py\n+x\n*** Delete File: src/c.py\n*** End Patch"
        self.assertEqual(
            dsh_bridge.extract_modified_paths("apply_patch", {"patch": patch}),
            ["src/a.py", "src/b.py", "src/c.py"],
        )

    def test_run_code_write_operations(self):
        code = (
            "const a = await tools.ops_write_file({ path: 'a.py', content: 'x' });\n"
            "const b = await tools.ops_edit_file({ file_path: 'b.py', oldText: 'x', newText: 'y' });\n"
            "const c = await tools.ops_apply_patch({ patch: `*** Begin Patch\n*** Update File: c.py\n*** Add File: d.py\n*** End Patch` });\n"
        )
        self.assertEqual(
            dsh_bridge.extract_modified_paths("run_code", {"code": code}),
            ["a.py", "b.py", "c.py", "d.py"],
        )

    def test_run_code_ignores_read_operations(self):
        code = (
            "await tools.ops_read_files({ files: [{ path: 'read.py' }] });\n"
            "await tools.ops_stat({ path: 'stat.py' });\n"
            "await tools.ops_glob({ path: 'glob.py' });\n"
            "await tools.ops_grep({ path: 'grep.py' });\n"
            "await tools.ops_inspect_local_file({ path: 'inspect.py' });\n"
        )
        self.assertEqual(dsh_bridge.extract_modified_paths("run_code", {"code": code}), [])

    def test_run_code_dedupes_and_accepts_json_string(self):
        code = (
            "await tools.ops_write_file({ path: 'dup.py', content: '1' });\n"
            "await tools.edit({ file_path: 'dup.py' });\n"
            "await tools.ops_edit_file({ path: 'dup.py' });\n"
        )
        self.assertEqual(
            dsh_bridge.extract_modified_paths("run_code", json.dumps({"code": code})),
            ["dup.py"],
        )

    def test_ptc_label_in_summary_state(self):
        state = dsh_bridge.SummaryState(sid="sid1")
        _, out = capture_stdout(lambda: state.handle_event({
            "type": "tool/call",
            "seq": 1,
            "name": "run_code",
            "arguments": {"code": "await tools.ops_write_file({ path: 'ptc.py', content: 'x' });"},
        }))
        self.assertIn("📝 [修改文件·PTC推断] ptc.py", out)


class SummaryStateTests(unittest.TestCase):
    def test_truncate_reply_head_tail_and_marker(self):
        text = "H" * 720 + "M" * 900 + "T" * 280
        out = dsh_bridge.truncate_reply(text, 1000)
        self.assertTrue(out.startswith("H" * 720))
        self.assertTrue(out.endswith("T" * 280))
        self.assertIn("… [已省略 900 字，完整内容见摘要日志] …", out)
        self.assertNotIn("M" * 20, out)
        self.assertEqual(dsh_bridge.truncate_reply("short", 1000), "short")
        self.assertEqual(dsh_bridge.truncate_reply("x" * 100, 0), "x" * 100)

    def test_long_final_reply_truncated_on_turn_end(self):
        state = dsh_bridge.SummaryState(max_reply_chars=100, sid="sid1")
        text = "A" * 72 + "B" * 900 + "C" * 28
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            state.handle_event({"type": "turn/start", "turn": 1, "seq": 1})
            state.handle_event({"type": "assistant/message", "seq": 2, "text": text})
            self.assertNotIn("A" * 72, buf.getvalue())
            state.handle_event({"type": "turn/end", "turn": 1, "seq": 3, "reason": {"kind": "done"}})
        out = buf.getvalue()
        self.assertIn("A" * 72, out)
        self.assertIn("C" * 28, out)
        self.assertIn("已省略 900 字", out)
        self.assertNotIn("B" * 100, out)

    def test_intermediate_message_folded_before_tool_call(self):
        state = dsh_bridge.SummaryState(sid="sid1")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            state.handle_event({"type": "turn/start", "turn": 1, "seq": 1})
            state.handle_event({"type": "assistant/message", "seq": 2, "text": "first line\nsecond line"})
            state.handle_event({"type": "tool/call", "seq": 3, "name": "write", "arguments": {"path": "x.py"}})
        out = buf.getvalue()
        self.assertIn("中间消息", out)
        self.assertIn("first line", out)
        self.assertNotIn("second line", out)
        self.assertIn("📝 [修改文件] x.py", out)
        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            state.handle_event({"type": "assistant/message", "seq": 4, "text": "final answer"})
            state.handle_event({"type": "turn/end", "turn": 1, "seq": 5, "reason": {"kind": "done"}})
        out2 = buf2.getvalue()
        self.assertIn("[#4 DSH] final answer", out2)
        self.assertNotIn("中间消息", out2)

    def test_intermediate_first_line_capped_at_200(self):
        state = dsh_bridge.SummaryState(sid="sid1")
        text = "X" * 300 + "\nsecond"
        _, out = capture_stdout(lambda: (
            state.handle_event({"type": "assistant/message", "seq": 1, "text": text}),
            state.handle_event({"type": "tool/call", "seq": 2, "name": "read", "arguments": {}}),
        ))
        self.assertIn("中间消息", out)
        self.assertNotIn("X" * 200, out)
        self.assertNotIn("second", out)

    def test_verbose_does_not_fold(self):
        state = dsh_bridge.SummaryState(verbose=True, sid="sid1")
        _, out = capture_stdout(lambda: state.handle_event({
            "type": "assistant/message",
            "seq": 1,
            "text": "line1\nline2",
        }))
        self.assertIn("line1\nline2", out)

    def test_pending_flushed_as_final_on_approval(self):
        state = dsh_bridge.SummaryState(sid="sid1")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            state.handle_event({"type": "assistant/message", "seq": 1, "text": "need approval"})
            state.handle_event({"type": "approval/asked", "seq": 2, "id": "a1", "toolName": "x"})
        self.assertIn("[#1 DSH] need approval", buf.getvalue())


class FakeResponse:
    def __init__(self, lines):
        self.lines = lines

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def __iter__(self):
        return iter(self.lines)


def _ndjson(messages):
    return [(json.dumps(m, ensure_ascii=False) + "\n").encode("utf-8") for m in messages]


class ReplayGuardTests(unittest.TestCase):
    def test_replay_events_do_not_count_in_summary_state(self):
        state = dsh_bridge.SummaryState(max_tools=1, max_errors=1, sid="sid-abc")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertIsNone(state.handle_event({"type": "turn/start", "turn": 1, "seq": 1}, count_guard=False))
            self.assertIsNone(state.handle_event({"type": "tool/call", "seq": 2, "name": "read", "arguments": {}}, count_guard=False))
            self.assertIsNone(state.handle_event({"type": "tool/result", "seq": 3, "name": "read", "error": "boom"}, count_guard=False))
            self.assertEqual(state.tool_calls_in_turn, 0)
            self.assertEqual(state.consecutive_errors, 0)
            self.assertIsNone(state.handle_event({"type": "tool/call", "seq": 4, "name": "read", "arguments": {}}, count_guard=True))
            self.assertEqual(state.handle_event({"type": "tool/call", "seq": 5, "name": "read", "arguments": {}}, count_guard=True), 3)
        out = buf.getvalue()
        self.assertIn("续接：dsh-bridge watch sid-abc --from-cursor --exit-on-idle --summary", out)

    def test_stream_session_replay_not_counted(self):
        messages = [
            {"type": "bridge/ready", "state": {"running": True, "cursor": 5}},
            {"type": "session/event", "event": {"type": "turn/start", "turn": 1, "seq": 3}},
            {"type": "session/event", "event": {"type": "tool/call", "seq": 4, "name": "read", "arguments": {}}},
            {"type": "session/event", "event": {"type": "tool/result", "seq": 5, "name": "read", "error": "old"}},
            {"type": "session/event", "event": {"type": "tool/call", "seq": 6, "name": "read", "arguments": {}}},
            {"type": "session/event", "event": {"type": "tool/call", "seq": 7, "name": "read", "arguments": {}}},
        ]
        buf = io.StringIO()
        with mock.patch.object(dsh_bridge, "read_token", return_value="tok"), \
             mock.patch.object(dsh_bridge.urllib.request, "urlopen", return_value=FakeResponse(_ndjson(messages))):
            with contextlib.redirect_stdout(buf):
                code = dsh_bridge.stream_session(
                    "http://127.0.0.1:1", "sid1", exit_on_idle=True, since=-1,
                    verbose=False, as_json=False, summary=False, max_tools=1, diff_stat=False,
                )
        self.assertEqual(code, 3)
        out = buf.getvalue()
        self.assertIn("续接：dsh-bridge watch sid1 --from-cursor --exit-on-idle --summary", out)

    def test_stream_session_all_replay_returns_zero(self):
        messages = [
            {"type": "bridge/ready", "state": {"running": True, "cursor": 5}},
            {"type": "session/event", "event": {"type": "tool/call", "seq": 2, "name": "read", "arguments": {}}},
            {"type": "session/event", "event": {"type": "tool/call", "seq": 3, "name": "read", "arguments": {}}},
        ]
        with mock.patch.object(dsh_bridge, "read_token", return_value="tok"), \
             mock.patch.object(dsh_bridge.urllib.request, "urlopen", return_value=FakeResponse(_ndjson(messages))):
            with contextlib.redirect_stdout(io.StringIO()):
                code = dsh_bridge.stream_session(
                    "http://127.0.0.1:1", "sid1", exit_on_idle=True, since=-1,
                    verbose=False, as_json=False, summary=False, max_tools=1, diff_stat=False,
                )
        self.assertEqual(code, 0)


class EffortFallbackTests(unittest.TestCase):
    def test_fallback_uses_supported_efforts_nearest_lower(self):
        calls = []

        def fake(url, method, path, body=None, timeout=120):
            calls.append((url, method, path, body))
            if len(calls) == 1:
                raise dsh_bridge.BridgeError(
                    "HTTP 500 [bridge/unsupported-effort]: UNSUPPORTED_REASONING_EFFORT",
                    status=500,
                    code="bridge/unsupported-effort",
                    payload={"error": {"code": "bridge/unsupported-effort", "supportedEfforts": ["off", "low", "medium"]}},
                )
            return {"ok": True}

        with mock.patch.object(dsh_bridge, "api_request", side_effect=fake):
            applied, out = capture_stdout(lambda: dsh_bridge.apply_effort_with_fallback("http://x", "sid1", "high"))
        self.assertEqual(applied, "medium")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][3], {"reasoningEffort": "medium"})
        self.assertIn("⚠️ 模型不支持 effort=high，已自动降级为 medium", out)

    def test_fallback_uses_nearest_higher_when_no_lower(self):
        calls = []

        def fake(url, method, path, body=None, timeout=120):
            calls.append(body)
            if len(calls) == 1:
                raise dsh_bridge.BridgeError(
                    "UNSUPPORTED_REASONING_EFFORT",
                    status=500,
                    code="bridge/unsupported-effort",
                    payload={"supportedEfforts": ["low", "high"]},
                )
            return {"ok": True}

        with mock.patch.object(dsh_bridge, "api_request", side_effect=fake):
            applied, _ = capture_stdout(lambda: dsh_bridge.apply_effort_with_fallback("http://x", "sid1", "off"))
        self.assertEqual(applied, "low")
        self.assertEqual(calls[1], {"reasoningEffort": "low"})

    def test_fallback_without_supported_list_medium_and_max(self):
        for effort, expected in (("medium", "low"), ("max", "high")):
            calls = []

            def fake(url, method, path, body=None, timeout=120):
                calls.append(body)
                if len(calls) == 1:
                    raise dsh_bridge.BridgeError(
                        "UNSUPPORTED_REASONING_EFFORT",
                        status=500,
                        code="bridge/unsupported-effort",
                        payload={"error": {"code": "bridge/unsupported-effort"}},
                    )
                return {"ok": True}

            with mock.patch.object(dsh_bridge, "api_request", side_effect=fake):
                applied, out = capture_stdout(lambda: dsh_bridge.apply_effort_with_fallback("http://x", "sid1", effort))
            self.assertEqual(applied, expected)
            self.assertEqual(calls[1], {"reasoningEffort": expected})
            self.assertIn(f"已自动降级为 {expected}", out)

    def test_other_error_is_not_swallowed(self):
        calls = []

        def fake(url, method, path, body=None, timeout=120):
            calls.append(body)
            raise dsh_bridge.BridgeError("HTTP 500 other", status=500, code="bridge/other", payload={})

        with mock.patch.object(dsh_bridge, "api_request", side_effect=fake):
            with self.assertRaises(dsh_bridge.BridgeError):
                dsh_bridge.apply_effort_with_fallback("http://x", "sid1", "high")
        self.assertEqual(len(calls), 1)

    def test_retry_failure_propagates(self):
        calls = []

        def fake(url, method, path, body=None, timeout=120):
            calls.append(body)
            if len(calls) == 1:
                raise dsh_bridge.BridgeError(
                    "UNSUPPORTED_REASONING_EFFORT",
                    status=500,
                    code="bridge/unsupported-effort",
                    payload={"supportedEfforts": ["low"]},
                )
            raise dsh_bridge.BridgeError("retry failed", status=500, code="bridge/other")

        with mock.patch.object(dsh_bridge, "api_request", side_effect=fake):
            with self.assertRaises(dsh_bridge.BridgeError):
                capture_stdout(lambda: dsh_bridge.apply_effort_with_fallback("http://x", "sid1", "medium"))
        self.assertEqual(len(calls), 2)

    def test_bridge_error_attributes(self):
        err = dsh_bridge.BridgeError("msg", status=500, code="c", payload={"a": 1})
        self.assertEqual(str(err), "msg")
        self.assertEqual(err.status, 500)
        self.assertEqual(err.code, "c")
        self.assertEqual(err.payload, {"a": 1})

    def test_cmd_new_sets_effort_after_creation(self):
        calls = []

        def fake(url, method, path, body=None, timeout=120):
            calls.append((method, path, body))
            if path == "/sessions":
                return {"sessionId": "sid-new", "workspaceId": "w", "cwd": "/tmp", "model": {"selected": {"provider": "p", "model": "m", "reasoningEffort": "medium"}}}
            if path == "/sessions/sid-new/model":
                return {"ok": True}
            raise AssertionError(path)

        args = argparse.Namespace(url="http://x", cwd="/tmp", preset=None, title=None, permission=None, effort="high", json=True)
        with mock.patch.object(dsh_bridge, "api_request", side_effect=fake):
            with contextlib.redirect_stdout(io.StringIO()):
                dsh_bridge.cmd_new(args)
        self.assertEqual(calls[0][1], "/sessions")
        self.assertNotIn("reasoningEffort", calls[0][2])
        self.assertEqual(calls[1][1], "/sessions/sid-new/model")
        self.assertEqual(calls[1][2], {"reasoningEffort": "high"})


class DeleteFileTests(unittest.TestCase):
    def test_delete_only_after_prompt_success(self):
        parser = dsh_bridge.build_parser()
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "msg.txt"
            p.write_text("hello", encoding="utf-8")
            args = parser.parse_args(["send", "sid1", "--file", str(p), "--delete-file"])
            calls = []

            def fake(url, method, path, body=None, timeout=120):
                calls.append((method, path, body))
                if path.endswith("/prompt"):
                    return {"requestId": "r1", "beforeCursor": 1}
                return {}

            with mock.patch.object(dsh_bridge, "api_request", side_effect=fake):
                with contextlib.redirect_stdout(io.StringIO()):
                    ret = dsh_bridge.cmd_send(args)
            self.assertEqual(ret, 0)
            self.assertFalse(p.exists())
            self.assertEqual(calls[0][1], "/sessions/sid1/prompt")

    def test_failed_prompt_keeps_file(self):
        parser = dsh_bridge.build_parser()
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "msg.txt"
            p.write_text("hello", encoding="utf-8")
            args = parser.parse_args(["send", "sid1", "--file", str(p), "--delete-file"])

            def fake(url, method, path, body=None, timeout=120):
                raise dsh_bridge.BridgeError("prompt failed", status=500)

            with mock.patch.object(dsh_bridge, "api_request", side_effect=fake):
                with self.assertRaises(dsh_bridge.BridgeError):
                    dsh_bridge.cmd_send(args)
            self.assertTrue(p.exists())


class ArgparseTests(unittest.TestCase):
    def setUp(self):
        self.parser = dsh_bridge.build_parser()

    def test_send_file_watch_exit_on_idle_summary(self):
        args = self.parser.parse_args(["send", "sid1", "--file", "x", "--watch", "--exit-on-idle", "--summary"])
        self.assertEqual(args.file, "x")
        self.assertTrue(args.watch)
        self.assertTrue(args.exit_on_idle)
        self.assertTrue(args.summary)
        self.assertIs(args.func, dsh_bridge.cmd_send)

    def test_log_json_after_subcommand(self):
        args = self.parser.parse_args(["log", "sid1", "-n", "5", "--json"])
        self.assertTrue(args.json)
        self.assertEqual(args.limit, 5)
        self.assertIs(args.func, dsh_bridge.cmd_log)

    def test_watch_from_cursor_flags(self):
        args = self.parser.parse_args(["watch", "sid1", "--from-cursor", "--exit-on-idle", "--summary", "--max-tools", "25"])
        self.assertTrue(args.from_cursor)
        self.assertTrue(args.exit_on_idle)
        self.assertTrue(args.summary)
        self.assertEqual(args.max_tools, 25)
        self.assertIs(args.func, dsh_bridge.cmd_watch)

    def test_top_level_json_and_url_not_overwritten(self):
        args = self.parser.parse_args(["--json", "log", "sid1", "-n", "5"])
        self.assertTrue(args.json)
        args = self.parser.parse_args(["--url", "http://top", "log", "sid1", "-n", "5"])
        self.assertEqual(args.url, "http://top")
        args = self.parser.parse_args(["log", "sid1", "-n", "5", "--url", "http://sub", "--json"])
        self.assertEqual(args.url, "http://sub")
        self.assertTrue(args.json)

    def test_defaults_and_supervision_flags(self):
        args = self.parser.parse_args(["status"])
        self.assertEqual(args.url, dsh_bridge.DEFAULT_URL)
        self.assertFalse(args.json)
        args = self.parser.parse_args(["send", "sid1", "hi"])
        self.assertEqual(args.max_reply_chars, 2500)
        self.assertIsNone(args.diff_stat)
        args = self.parser.parse_args(["send", "sid1", "hi", "--summary"])
        self.assertIsNone(args.diff_stat)
        args = self.parser.parse_args(["send", "sid1", "hi", "--summary", "--no-diff-stat"])
        self.assertFalse(args.diff_stat)
        args = self.parser.parse_args(["send", "sid1", "hi", "--diff-stat"])
        self.assertTrue(args.diff_stat)

    def test_run_file_and_exit_on_idle(self):
        args = self.parser.parse_args(["run", "--file", "task.txt", "--delete-file", "--exit-on-idle", "--summary"])
        self.assertEqual(args.file, "task.txt")
        self.assertTrue(args.delete_file)
        self.assertTrue(args.exit_on_idle)
        self.assertTrue(args.summary)
        self.assertEqual(args.text, "-")
        self.assertIs(args.func, dsh_bridge.cmd_run)


if __name__ == "__main__":
    unittest.main()