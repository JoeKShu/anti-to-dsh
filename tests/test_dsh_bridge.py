# -*- coding: utf-8 -*-
"""Unit tests for dsh-bridge.py (stdlib unittest only, zero network)."""

import argparse
import contextlib
import importlib.util
import io
import json
import os
import subprocess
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
        self.assertIn(
            f"续接：{dsh_bridge.resume_watch_command('sid-abc', 5)}",
            out,
        )
        self.assertIn("--max-tools 0", out)
        self.assertNotIn("续接：dsh-bridge watch", out)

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
        self.assertIn(
            f"续接：{dsh_bridge.resume_watch_command('sid1', 7)}",
            out,
        )
        self.assertIn("--max-tools 0", out)
        self.assertIn("工具分布:", out)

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
        self.assertEqual(args.max_reply_chars, 0)
        self.assertEqual(args.idle_timeout_secs, 0)
        self.assertIsNone(args.whitelist)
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

    def test_tail_scope_heartbeat_and_xhigh(self):
        args = self.parser.parse_args(["log", "sid1", "--tail", "4"])
        self.assertEqual(args.limit, 4)
        self.assertIs(args.func, dsh_bridge.cmd_log)
        args = self.parser.parse_args(["new", "--effort", "xhigh"])
        self.assertEqual(args.effort, "xhigh")
        args = self.parser.parse_args(["send", "sid1", "hi"])
        self.assertTrue(args.exit_on_approval)
        self.assertEqual(args.heartbeat_tools, 15)
        self.assertEqual(args.heartbeat_secs, 30)
        self.assertEqual(args.diff_scope, "session")
        self.assertFalse(args.pause_on_max_tools)
        args = self.parser.parse_args([
            "watch", "sid1", "--no-exit-on-approval", "--diff-scope", "repo",
            "--heartbeat-tools", "0", "--heartbeat-secs", "0", "--pause-on-max-tools",
        ])
        self.assertFalse(args.exit_on_approval)
        self.assertEqual(args.diff_scope, "repo")
        self.assertEqual(args.heartbeat_tools, 0)
        self.assertTrue(args.pause_on_max_tools)
        self.assertIs(args.func, dsh_bridge.cmd_watch)
        self.assertIs(self.parser.parse_args(["states", "--active"]).func, dsh_bridge.cmd_states)
        self.assertIs(self.parser.parse_args(["preflight", "-C", "."]).func, dsh_bridge.cmd_preflight)


class HttpAndTokenTests(unittest.TestCase):
    def test_404_session_missing_is_not_upgrade_hint(self):
        text = dsh_bridge.describe_http_error(404, "session/not-found", "gone")
        self.assertIn("会话 ID 不存在或已被删除", text)
        hinted = dsh_bridge.describe_http_error(404, None, "session not found")
        self.assertIn("请核对完整 UUID", hinted)
        other = dsh_bridge.describe_http_error(404, "not-found", "missing route")
        self.assertIn("v3.3.0", other)
        self.assertNotIn("会话 ID 不存在", other)

    def test_read_token_permission_is_bridge_error(self):
        with mock.patch.dict(dsh_bridge.os.environ, {"DSH_BRIDGE_TOKEN": ""}), \
             mock.patch.object(type(dsh_bridge.TOKEN_FILE), "exists", return_value=True), \
             mock.patch.object(type(dsh_bridge.TOKEN_FILE), "read_text", side_effect=PermissionError("denied")):
            with self.assertRaises(dsh_bridge.BridgeError) as ctx:
                dsh_bridge.read_token()
        self.assertIn("无法读取 token 文件", str(ctx.exception))
        self.assertIn("BypassSandbox: true", str(ctx.exception))

    def test_configure_stdio_reconfigure_and_missing_method(self):
        class Stream:
            def __init__(self):
                self.kwargs = None

            def reconfigure(self, **kwargs):
                self.kwargs = kwargs

        stream = Stream()
        dsh_bridge.configure_stdio(stream, stream)
        self.assertEqual(stream.kwargs["encoding"], "utf-8")
        self.assertEqual(stream.kwargs["errors"], "replace")
        dsh_bridge.configure_stdio(object(), object())


class ApprovalAndGuardTests(unittest.TestCase):
    def test_approval_line_clips_command_and_exits_4(self):
        state = dsh_bridge.SummaryState(sid="sid1")
        command = "echo " + ("x" * 400)
        code, out = capture_stdout(lambda: state.handle_event({
            "type": "approval/asked",
            "seq": 2,
            "id": "a1",
            "toolName": "pwsh",
            "command": command,
        }))
        self.assertEqual(code, 4)
        self.assertIn("command=echo ", out)
        self.assertNotIn("x" * 400, out)
        self.assertLessEqual(len(dsh_bridge.clip_text(command, 300)), 301)

    def test_no_exit_on_approval(self):
        state = dsh_bridge.SummaryState(exit_on_approval=False, sid="sid1")
        code, out = capture_stdout(lambda: state.handle_event({
            "type": "approval/asked", "seq": 1, "id": "a", "toolName": "read", "command": "noop",
        }))
        self.assertIsNone(code)
        self.assertIn("command=noop", out)

    def test_consecutive_error_steps_not_each_tool(self):
        state = dsh_bridge.SummaryState(max_errors=2, sid="sid1")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertIsNone(state.handle_event({"type": "tool/call", "seq": 1, "name": "read", "arguments": {}}))
            self.assertIsNone(state.handle_event({"type": "tool/call", "seq": 2, "name": "read", "arguments": {}}))
            self.assertIsNone(state.handle_event({"type": "tool/result", "seq": 3, "name": "read", "error": "e1"}))
            self.assertIsNone(state.handle_event({"type": "tool/result", "seq": 4, "name": "read", "error": "e2"}))
            self.assertEqual(state.consecutive_errors, 1)
            self.assertIsNone(state.handle_event({"type": "tool/call", "seq": 5, "name": "read", "arguments": {}}))
            self.assertIsNone(state.handle_event({"type": "tool/result", "seq": 6, "name": "read", "output": "ok"}))
            self.assertEqual(state.consecutive_errors, 0)
            self.assertIsNone(state.handle_event({"type": "tool/call", "seq": 7, "name": "read", "arguments": {}}))
            self.assertIsNone(state.handle_event({"type": "tool/result", "seq": 8, "name": "read", "error": "again"}))
            self.assertEqual(state.consecutive_errors, 1)
            code = state.handle_event({"type": "tool/call", "seq": 9, "name": "read", "arguments": {}})
            self.assertIsNone(code)
            code = state.handle_event({"type": "tool/result", "seq": 10, "name": "read", "error": "stop"})
        self.assertEqual(code, 2)
        self.assertIn("出错步骤", buf.getvalue())

    def test_sandbox_failure_exits_immediately(self):
        state = dsh_bridge.SummaryState(max_errors=0, sid="sid1")
        code, out = capture_stdout(lambda: state.handle_event({
            "type": "tool/result", "seq": 1, "name": "pwsh", "error": "SANDBOX_PREPARATION_FAILED",
        }))
        self.assertEqual(code, 2)
        self.assertIn("SANDBOX_PREPARATION_FAILED", out)

    def test_max_tools_prints_distribution_and_real_invocation(self):
        state = dsh_bridge.SummaryState(max_tools=1, sid="sid-z")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertIsNone(state.handle_event({"type": "tool/call", "seq": 1, "name": "read", "arguments": {}}))
            code = state.handle_event({"type": "tool/call", "seq": 2, "name": "edit", "arguments": {}})
        self.assertEqual(code, 3)
        out = buf.getvalue()
        self.assertIn("工具分布:", out)
        self.assertIn("read=1", out)
        self.assertIn("edit=1", out)
        self.assertIn("已改文件数:", out)
        self.assertIn(dsh_bridge.resume_watch_command("sid-z", 2), out)
        self.assertIn("--max-tools 0", out)

    def test_compress_line_and_heartbeat(self):
        state = dsh_bridge.SummaryState(summary_heartbeat=True, heartbeat_tools=1, heartbeat_secs=0, sid="sid1")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            state.handle_event({"type": "tool/call", "seq": 2, "name": "compress", "arguments": {}})
        out = buf.getvalue()
        self.assertIn("🗜️ [上下文压缩] seq=#2", out)
        self.assertIn("⏱️ [进度]", out)
        self.assertIn("step=", out)
        self.assertIn("cursor=", out)

    def test_modified_path_alias_dedupes(self):
        state = dsh_bridge.SummaryState(cwd="X:/repo", sid="sid1")
        self.assertEqual(state.remember_modified("X:/repo/src/foo.cpp"), "src/foo.cpp")
        self.assertIsNone(state.remember_modified("src/foo.cpp"))
        self.assertEqual(state.modified_files, ["src/foo.cpp"])


class StreamExitTests(unittest.TestCase):
    def _run(self, messages, **kwargs):
        params = dict(
            exit_on_idle=True, since=-1, verbose=False, as_json=False,
            summary=False, diff_stat=False,
        )
        params.update(kwargs)
        with mock.patch.object(dsh_bridge, "read_token", return_value="tok"), \
             mock.patch.object(dsh_bridge.urllib.request, "urlopen", return_value=FakeResponse(_ndjson(messages))):
            return capture_stdout(lambda: dsh_bridge.stream_session("http://127.0.0.1:1", "sid1", **params))

    def test_bridge_done_approval_and_question(self):
        code, out = self._run([{"type": "bridge/done", "reason": "approval-required"}])
        self.assertEqual(code, 4)
        self.assertIn("reason=approval-required", out)
        code, out = self._run([{"type": "bridge/done", "reason": "question-required"}])
        self.assertEqual(code, 5)
        self.assertIn("正在提问", out)

    def test_live_approval_exits_4(self):
        code, out = self._run([{
            "type": "session/event",
            "event": {"type": "approval/asked", "seq": 1, "id": "a", "toolName": "pwsh", "command": "echo hi"},
        }])
        self.assertEqual(code, 4)
        self.assertIn("command=echo hi", out)

    def test_turn_end_error_and_aborted(self):
        error_msgs = [
            {"type": "session/event", "event": {"type": "turn/end", "turn": 1, "seq": 1, "reason": {"kind": "error"}}},
            {"type": "bridge/done", "reason": "idle"},
        ]
        code, _ = self._run(error_msgs)
        self.assertEqual(code, 6)
        aborted = [
            {"type": "session/event", "event": {"type": "turn/end", "turn": 1, "seq": 1, "reason": {"kind": "aborted"}}},
            {"type": "bridge/done", "reason": "completed"},
        ]
        code, _ = self._run(aborted)
        self.assertEqual(code, 7)

    def test_pause_on_max_tools_cancels(self):
        messages = [
            {"type": "bridge/ready", "state": {"running": True, "cursor": 0}},
            {"type": "session/event", "event": {"type": "tool/call", "seq": 1, "name": "read", "arguments": {}}},
            {"type": "session/event", "event": {"type": "tool/call", "seq": 2, "name": "edit", "arguments": {}}},
        ]
        calls = []

        def fake(url, method, path, body=None, timeout=120):
            calls.append((method, path, body))
            return {}

        with mock.patch.object(dsh_bridge, "api_request", side_effect=fake):
            code, out = self._run(messages, max_tools=1, pause_on_max_tools=True)
        self.assertEqual(code, 3)
        self.assertIn("工具分布:", out)
        self.assertTrue(any(method == "POST" and str(path).endswith("/cancel") for method, path, _body in calls))


class CommandAndDiffTests(unittest.TestCase):
    def test_cmd_error_kind_returns_1(self):
        args = argparse.Namespace(url="http://x", sid="sid1", command_parts=["permission", "read-only"])

        def fake(url, method, path, body=None, timeout=120):
            return {"outcome": {"result": {"kind": "error", "text": "no"}}}

        with mock.patch.object(dsh_bridge, "api_request", side_effect=fake):
            code, out = capture_stdout(lambda: dsh_bridge.cmd_cmd(args))
        self.assertEqual(code, 1)
        self.assertIn("error", out)
        with mock.patch.object(dsh_bridge, "api_request", return_value={"outcome": {"result": {"kind": "ok"}}}), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(dsh_bridge.cmd_cmd(args), 0)

    def test_cmd_new_prints_permission(self):
        args = argparse.Namespace(
            url="http://x", cwd="/tmp", preset=None, title=None,
            permission="workspace-write", effort=None, json=False,
        )

        def fake(url, method, path, body=None, timeout=120):
            return {"sessionId": "sid-new", "workspaceId": "w", "cwd": "/tmp"}

        with mock.patch.object(dsh_bridge, "api_request", side_effect=fake):
            _, out = capture_stdout(lambda: dsh_bridge.cmd_new(args))
        self.assertIn("permissionRequested: workspace-write", out)
        self.assertNotIn("permissionApplied", out)
        self.assertNotIn("permissionMode", out)
        self.assertNotIn("permission: workspace-write", out)

    def test_effort_uses_health_cache_without_error_roundtrip(self):
        saved = dict(dsh_bridge._HEALTH_EFFORTS)
        calls = []

        def fake(url, method, path, body=None, timeout=120):
            calls.append(body)
            return {"ok": True}

        try:
            dsh_bridge._HEALTH_EFFORTS.clear()
            dsh_bridge._HEALTH_EFFORTS["http://x"] = ["off", "low", "medium"]
            with mock.patch.object(dsh_bridge, "api_request", side_effect=fake):
                applied, out = capture_stdout(lambda: dsh_bridge.apply_effort_with_fallback("http://x", "sid1", "xhigh"))
        finally:
            dsh_bridge._HEALTH_EFFORTS.clear()
            dsh_bridge._HEALTH_EFFORTS.update(saved)
        self.assertEqual(applied, "medium")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0], {"reasoningEffort": "medium"})
        self.assertIn("已自动降级为 medium", out)

    def test_states_falls_back_when_batch_route_is_404(self):
        parser = dsh_bridge.build_parser()
        args = parser.parse_args(["states", "--active"])

        def fake(url, method, path, body=None, timeout=120):
            if path == "/sessions/states":
                raise dsh_bridge.BridgeError("missing", status=404, code="not-found")
            if path == "/sessions":
                return {"items": [{"sessionId": "sid-a", "running": True, "title": "Hello"}]}
            if path.endswith("/state"):
                return {"state": {"running": True, "cursor": 9, "pendingInputs": ["ask"]}}
            raise AssertionError(path)

        with mock.patch.object(dsh_bridge, "api_request", side_effect=fake):
            code, out = capture_stdout(lambda: dsh_bridge.cmd_states(args))
        self.assertEqual(code, 0)
        self.assertIn("sid-a", out)
        self.assertIn("运行中", out)
        self.assertIn("9", out)

    def test_preflight_table(self):
        parser = dsh_bridge.build_parser()

        def fake_api(url, method, path, body=None, timeout=120):
            self.assertEqual(path, "/health")
            return {"mode": "readonly", "allowedWorkspaces": ["/work"], "supportedEfforts": ["low"]}

        def fake_run(args, **kwargs):
            cp = mock.Mock()
            cp.stderr = ""
            if "--verify" in args:
                cp.returncode = 1
                cp.stdout = ""
            else:
                cp.returncode = 0
                cp.stdout = "true\n"
            return cp

        with tempfile.TemporaryDirectory() as td:
            args = parser.parse_args(["preflight", "-C", td])
            with mock.patch.object(dsh_bridge, "api_request", side_effect=fake_api), \
                 mock.patch.object(dsh_bridge.subprocess, "run", side_effect=fake_run):
                code, out = capture_stdout(lambda: dsh_bridge.cmd_preflight(args))
        self.assertEqual(code, 0)
        self.assertIn("在线", out)
        self.assertIn("readonly", out)
        self.assertIn("1 条", out)
        self.assertIn("HEAD", out)
        self.assertIn("无", out)

    def test_no_head_does_not_mark_preexisting_untracked(self):
        with tempfile.TemporaryDirectory() as td:
            tracker = dsh_bridge.DiffStatTracker("http://x", "sid", scope="session")
            tracker.available = True
            tracker.cwd = td
            tracker.git_root = td
            tracker.has_head = False
            tracker.baseline = {"?? old.txt"}
            tracker.baseline_untracked = {"old.txt"}
            tracker.regex_paths = ["old.txt", "new.txt"]

            def fake(_args):
                cp = mock.Mock()
                cp.returncode = 0
                cp.stdout = "?? old.txt\n?? new.txt\n"
                cp.stderr = ""
                return cp

            with mock.patch.object(tracker, "_run_git", side_effect=fake):
                _, out = capture_stdout(lambda: tracker.on_turn_end())
        self.assertIn("+ 新增: new.txt", out)
        self.assertNotIn("+ 新增: old.txt", out)

    def test_fallback_lists_recorded_files_without_git(self):
        tracker = dsh_bridge.DiffStatTracker("http://x", "sid", scope="repo", modified_provider=lambda: ["a.py"])
        tracker.available = False
        _, out = capture_stdout(lambda: tracker.on_turn_end())
        self.assertIn("无 Git 兜底", out)
        self.assertIn("a.py", out)


class Contract331Tests(unittest.TestCase):
    def test_cli_version_and_cmd_errorlevel(self):
        self.assertEqual(dsh_bridge.CLI_VERSION, "3.4.0")
        cmd = (MAIN_PATH.with_name("dsh-bridge.cmd")).read_text(encoding="ascii")
        self.assertEqual(cmd.count('set "EC=%ERRORLEVEL%"'), 3)
        self.assertEqual(cmd.count("endlocal & exit /b %EC%"), 3)

    def test_cmd_new_separates_requested_and_applied(self):
        args = argparse.Namespace(
            url="http://x", cwd="/tmp", preset="code", title=None,
            permission="workspace-write", effort=None, json=False,
        )

        def fake(url, method, path, body=None, timeout=120):
            return {
                "sessionId": "sid-new",
                "workspaceId": "w",
                "cwd": "/tmp",
                "agentPreset": "standard",
                "permission": {"outcome": {"result": {"text": "read-only"}}},
            }

        with mock.patch.object(dsh_bridge, "api_request", side_effect=fake):
            _, out = capture_stdout(lambda: dsh_bridge.cmd_new(args))
        self.assertIn("presetRequested: code", out)
        self.assertIn("presetApplied(host): standard", out)
        self.assertIn("permissionRequested: workspace-write", out)
        self.assertIn("permissionApplied: read-only", out)
        self.assertNotIn("permissionMode", out)
        self.assertNotIn("permission: workspace-write", out)

    def test_heartbeat_dedup_backoff_and_business_reset(self):
        clock = {"t": 1000.0}

        def now():
            return clock["t"]

        with mock.patch.object(dsh_bridge.time, "monotonic", now):
            state = dsh_bridge.SummaryState(
                summary_heartbeat=True, heartbeat_tools=0, heartbeat_secs=10, sid="sid1",
            )
            self.assertEqual(state.heartbeat_interval, 10)
            clock["t"] = 1010.0
            _, out1 = capture_stdout(state.maybe_heartbeat)
            self.assertIn("⏱️ [进度] step=0 tools=0", out1)
            self.assertNotIn("等待模型", out1)
            self.assertEqual(state.last_output_time, 1000.0)
            self.assertEqual(state.heartbeat_interval, 10)
            clock["t"] = 1015.0
            _, out2 = capture_stdout(state.maybe_heartbeat)
            self.assertEqual(out2, "")
            clock["t"] = 1020.0
            _, out3 = capture_stdout(state.maybe_heartbeat)
            self.assertIn("⏱️ [等待模型] idle=10s", out3)
            self.assertEqual(state.heartbeat_interval, 20)
            clock["t"] = 1040.0
            _, out4 = capture_stdout(state.maybe_heartbeat)
            self.assertIn("idle=30s", out4)
            self.assertEqual(state.heartbeat_interval, 40)
            state.heartbeat_interval = 80
            state.last_heartbeat_time = clock["t"]
            clock["t"] = 1120.0
            _, out5 = capture_stdout(state.maybe_heartbeat)
            self.assertIn("等待模型", out5)
            self.assertEqual(state.heartbeat_interval, 120)
            state._out("正文")
            self.assertEqual(state.heartbeat_interval, 10)

    def test_heartbeat_signature_change_resets_interval(self):
        clock = {"t": 1000.0}
        with mock.patch.object(dsh_bridge.time, "monotonic", lambda: clock["t"]):
            state = dsh_bridge.SummaryState(
                summary_heartbeat=True, heartbeat_tools=1, heartbeat_secs=10, sid="sid1",
            )
            state.step = 1
            state.tool_counts["read"] = 1
            state.tools_since_output = 1
            state._hb_sig = state._heartbeat_sig()
            state.last_heartbeat_time = 1000.0
            state.heartbeat_interval = 80
            state.idle_since = 1000.0
            clock["t"] = 1080.0
            state.step = 2
            _, out = capture_stdout(state.maybe_heartbeat)
        self.assertIn("⏱️ [进度]", out)
        self.assertNotIn("等待模型", out)
        self.assertEqual(state.heartbeat_interval, 10)
        self.assertEqual(state.idle_since, 1080.0)

    def test_turn_snapshot_identical_skip_and_no_index_diff(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "a.txt"
            path.write_bytes(b"old")
            tracker = dsh_bridge.DiffStatTracker("http://x", "sid", scope="session")
            tracker.available = True
            tracker.cwd = td
            tracker.git_root = td
            tracker.has_head = True
            calls = []

            def fake(args):
                calls.append(list(args))
                cp = mock.Mock()
                cp.stderr = ""
                if "status" in args:
                    cp.returncode = 0
                    cp.stdout = ""
                    return cp
                if "--no-index" in args:
                    cp.returncode = 1
                    tmp = args[args.index("--") + 1]
                    cp.stdout = f" {tmp} | 1 +-\n"
                    return cp
                cp.returncode = 0
                cp.stdout = ""
                return cp

            tracker.note_tool_call("write", {"file_path": "a.txt"})
            self.assertEqual(tracker.turn_snapshots.get("a.txt"), b"old")
            with mock.patch.object(tracker, "_run_git", side_effect=fake):
                _, same = capture_stdout(tracker.on_turn_end)
            self.assertFalse(any("--no-index" in c for c in calls))
            self.assertNotIn("a.txt", same)
            self.assertEqual(tracker.turn_snapshots, {})
            calls.clear()
            path.write_bytes(b"old")
            tracker.note_tool_call("write", {"file_path": "a.txt"})
            path.write_bytes(b"new")
            with mock.patch.object(tracker, "_run_git", side_effect=fake):
                _, changed = capture_stdout(tracker.on_turn_end)
            self.assertTrue(any("--no-index" in c for c in calls))
            self.assertIn("a.txt", changed)
            self.assertNotIn("dsh-snap-", changed)
            self.assertNotIn("不可用", changed)
            self.assertEqual(tracker.turn_snapshots, {})
            self.assertEqual(tracker._tmp_files, [])

    def test_snapshot_new_and_hidden_dotfile(self):
        with tempfile.TemporaryDirectory() as td:
            tracker = dsh_bridge.DiffStatTracker("http://x", "sid", scope="session")
            tracker.available = True
            tracker.cwd = td
            tracker.git_root = td
            tracker.has_head = True

            def fake(args):
                cp = mock.Mock()
                cp.returncode = 0
                cp.stderr = ""
                cp.stdout = "?? fresh.txt\n?? .env\n" if "status" in args else ""
                return cp

            tracker.note_tool_call("write", {"file_path": "fresh.txt"})
            tracker.note_tool_call("write", {"file_path": ".env"})
            self.assertIsNone(tracker.turn_snapshots.get("fresh.txt"))
            self.assertIsNone(tracker.turn_snapshots.get(".env"))
            (Path(td) / "fresh.txt").write_text("x", encoding="utf-8")
            (Path(td) / ".env").write_text("K=1", encoding="utf-8")
            with mock.patch.object(tracker, "_run_git", side_effect=fake):
                _, out = capture_stdout(tracker.on_turn_end)
        self.assertEqual(out.count("+ 新增: fresh.txt"), 1)
        self.assertEqual(out.count("+ 新增: .env"), 1)
        self.assertEqual(out.count("⚠️ [隐藏文件] 检测到未跟踪点文件: .env（审校清单，勿误提交）"), 1)

    def test_oversize_snapshot_falls_back_to_index_stat(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "a.txt"
            path.write_bytes(b"12345")
            tracker = dsh_bridge.DiffStatTracker("http://x", "sid", scope="session")
            tracker.available = True
            tracker.cwd = td
            tracker.git_root = td
            tracker.has_head = True
            tracker.snap_file_max = 4
            calls = []

            def fake(args):
                calls.append(list(args))
                cp = mock.Mock()
                cp.returncode = 0
                cp.stderr = ""
                if "status" in args:
                    cp.stdout = ""
                elif "--no-index" in args:
                    raise AssertionError(args)
                else:
                    cp.stdout = " a.txt | 1 +\n"
                return cp

            tracker.note_tool_call("write", {"file_path": "a.txt"})
            snap = tracker.turn_snapshots.get("a.txt")
            self.assertIsInstance(snap, str)
            self.assertTrue(snap.startswith("sha256:"))
            path.write_bytes(b"123456")
            with mock.patch.object(tracker, "_run_git", side_effect=fake):
                _, out = capture_stdout(tracker.on_turn_end)
        self.assertIn("a.txt | 1 + (相对index)", out)
        self.assertFalse(any("--no-index" in c for c in calls))

    def test_reattach_title_and_stream_banner(self):
        state = dsh_bridge.SummaryState(sid="sid1", reattached_from_cursor=401)
        state.remember_modified("a.py")
        _, out = capture_stdout(lambda: state.handle_event({
            "type": "turn/end", "turn": 1, "seq": 9, "reason": {"kind": "finished"},
        }))
        self.assertIn("📝 断点后修改文件 (1, cursor>401):", out)
        messages = [{"type": "bridge/ready", "state": {"running": True, "cursor": 3}}]
        with mock.patch.object(dsh_bridge, "read_token", return_value="tok"), \
             mock.patch.object(dsh_bridge.urllib.request, "urlopen", return_value=FakeResponse(_ndjson(messages))):
            _, banner = capture_stdout(lambda: dsh_bridge.stream_session(
                "http://127.0.0.1:1", "sid1", exit_on_idle=True, since=3,
                verbose=False, as_json=False, summary=False, diff_stat=False,
                reattached_from_cursor=3,
            ))
        self.assertIn("（重挂：仅统计 cursor>3 之后）", banner)

    def test_states_posts_active_only(self):
        parser = dsh_bridge.build_parser()
        args = parser.parse_args(["states", "--active", "sid-a"])
        seen = {}

        def fake(url, method, path, body=None, timeout=120):
            seen["body"] = body
            return {"items": []}

        with mock.patch.object(dsh_bridge, "api_request", side_effect=fake):
            code, _out = capture_stdout(lambda: dsh_bridge.cmd_states(args))
        self.assertEqual(code, 0)
        self.assertEqual(seen["body"], {"sessionIds": ["sid-a"], "activeOnly": True})

    def test_from_cursor_spellings_and_watch_since(self):
        parser = dsh_bridge.build_parser()
        cases = [
            (["watch", "sid1", "--from-cursor"], "auto"),
            (["watch", "--from-cursor", "sid1"], "auto"),
            (["watch", "--from-cursor", "401", "sid1"], "401"),
            (["watch", "sid1", "--from-cursor", "401"], "401"),
            (["watch", "sid1", "--from-cursor=401"], "401"),
            (["watch", "--from-cursor=auto", "sid1"], "auto"),
        ]
        for argv, expected in cases:
            args = parser.parse_args(dsh_bridge.normalize_watch_from_cursor(argv))
            self.assertEqual(args.sid, "sid1")
            self.assertEqual(args.from_cursor, expected)

        explicit = parser.parse_args(dsh_bridge.normalize_watch_from_cursor(
            ["watch", "sid1", "--from-cursor", "401"]
        ))
        with mock.patch.object(dsh_bridge, "api_request") as api, \
             mock.patch.object(dsh_bridge, "stream_session", return_value=0) as stream:
            self.assertEqual(dsh_bridge.cmd_watch(explicit), 0)
        api.assert_not_called()
        self.assertEqual(stream.call_args.kwargs["since"], 401)
        self.assertEqual(stream.call_args.kwargs["reattached_from_cursor"], 401)

        auto = parser.parse_args(dsh_bridge.normalize_watch_from_cursor(["watch", "--from-cursor", "sid1"]))

        def fake_state(url, method, path, body=None, timeout=120):
            return {"state": {"cursor": 12, "running": True}}

        with mock.patch.object(dsh_bridge, "api_request", side_effect=fake_state) as api, \
             mock.patch.object(dsh_bridge, "stream_session", return_value=0) as stream:
            self.assertEqual(dsh_bridge.cmd_watch(auto), 0)
        api.assert_called()
        self.assertEqual(stream.call_args.kwargs["since"], 12)
        self.assertEqual(stream.call_args.kwargs["reattached_from_cursor"], 12)

    def _soft_step(self, state, seq, text="FS_AMBIGUOUS_EDIT", field="error"):
        state.handle_event({"type": "tool/call", "seq": seq, "name": "edit", "arguments": {}})
        ev = {"type": "tool/result", "seq": seq + 1, "name": "edit"}
        ev[field] = text
        return state.handle_event(ev)

    def test_ambiguous_edit_is_soft_until_threshold(self):
        state = dsh_bridge.SummaryState(max_errors=2, sid="sid-soft")
        code, out = capture_stdout(lambda: self._soft_step(state, 1, field="output"))
        self.assertIsNone(code)
        self.assertEqual(state.consecutive_errors, 0)
        self.assertEqual(state.consecutive_soft_errors, 1)
        self.assertIn("ℹ️ [可自愈重试] 局部编辑未唯一匹配 (FS_AMBIGUOUS_EDIT)", out)
        self.assertIn("连续软错误 1 次", out)
        _, cleared = capture_stdout(lambda: (
            state.handle_event({"type": "tool/call", "seq": 10, "name": "read", "arguments": {}}),
            state.handle_event({"type": "tool/result", "seq": 11, "name": "read", "output": "ok"}),
        ))
        self.assertEqual(state.consecutive_soft_errors, 0)
        codes = []
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            for n in range(4):
                codes.append(self._soft_step(state, 20 + n * 2))
        self.assertEqual(codes[:3], [None, None, None])
        self.assertEqual(codes[3], 2)
        self.assertEqual(state.consecutive_errors, 0)
        text = buf.getvalue()
        self.assertIn("连续软错误 4 次", text)
        self.assertIn("请先用 state 确认是否已自愈，确认卡住再用 --steer 介入纠偏。", text)

    def test_hard_max_errors_wording(self):
        state = dsh_bridge.SummaryState(max_errors=1, sid="sid-hard")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            state.handle_event({"type": "tool/call", "seq": 1, "name": "read", "arguments": {}})
            code = state.handle_event({"type": "tool/result", "seq": 2, "name": "read", "error": "boom"})
        self.assertEqual(code, 2)
        out = buf.getvalue()
        self.assertIn("出错步骤", out)
        self.assertIn("请先用 state 确认是否已自愈，确认卡住再用 --steer 介入纠偏。", out)
        self.assertNotIn("请立即用 --steer 介入纠偏", out)
        self.assertIn("--from-cursor 2", out)

    def test_non_summary_stream_counts_soft_error(self):
        messages = [
            {"type": "bridge/ready", "state": {"running": True, "cursor": 0}},
            {"type": "session/event", "event": {"type": "tool/call", "seq": 1, "name": "edit", "arguments": {}}},
            {"type": "session/event", "event": {"type": "tool/result", "seq": 2, "name": "edit", "error": "FS_AMBIGUOUS_EDIT"}},
        ]
        with mock.patch.object(dsh_bridge, "read_token", return_value="tok"), \
             mock.patch.object(dsh_bridge.urllib.request, "urlopen", return_value=FakeResponse(_ndjson(messages))):
            code, out = capture_stdout(lambda: dsh_bridge.stream_session(
                "http://127.0.0.1:1", "sid1", exit_on_idle=True, since=-1,
                verbose=False, as_json=False, summary=False, max_errors=2, diff_stat=False,
            ))
        self.assertEqual(code, 0)
        self.assertIn("可自愈重试", out)
        self.assertIn("连续软错误 1 次", out)


class Contract340Tests(unittest.TestCase):
    def test_d24_default_does_not_truncate_final_reply(self):
        self.assertEqual(dsh_bridge.SummaryState(sid="sid1").max_reply_chars, 0)
        state = dsh_bridge.SummaryState(sid="sid1")
        text = "A" * 5000
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            state.handle_event({"type": "turn/start", "turn": 1, "seq": 1})
            state.handle_event({"type": "assistant/message", "seq": 2, "text": text})
            state.handle_event({"type": "turn/end", "turn": 1, "seq": 3, "reason": {"kind": "done"}})
        out = buf.getvalue()
        self.assertIn(text, out)
        self.assertNotIn("已省略", out)

    def _run_main_fake(self, rc):
        fake_parser = mock.Mock()
        fake_parser.parse_args.return_value = argparse.Namespace(func=lambda _args: rc)
        with mock.patch.object(dsh_bridge, "build_parser", return_value=fake_parser):
            with contextlib.redirect_stdout(io.StringIO()) as buf, contextlib.redirect_stderr(io.StringIO()):
                code = dsh_bridge.main(["watch", "sid1"])
        return code, buf.getvalue()

    def test_d13_main_prints_exit_code_tail_line(self):
        expected = {
            2: "max-errors/sandbox",
            3: "max-tools",
            4: "approval-required",
            5: "question-required",
            6: "turn-error",
            7: "aborted",
            8: "idle-timeout",
        }
        for rc, reason in expected.items():
            code, out = self._run_main_fake(rc)
            self.assertEqual(code, rc)
            self.assertIn(f"[退出码] code={rc} ({reason})", out)
        for rc in (0, 1, 130):
            code, out = self._run_main_fake(rc)
            self.assertEqual(code, rc)
            self.assertNotIn("[退出码]", out)

    def test_d13_bridge_error_keeps_code_1_without_tail(self):
        def boom(_args):
            raise dsh_bridge.BridgeError("boom")

        fake_parser = mock.Mock()
        fake_parser.parse_args.return_value = argparse.Namespace(func=boom)
        with mock.patch.object(dsh_bridge, "build_parser", return_value=fake_parser):
            with contextlib.redirect_stdout(io.StringIO()) as buf, contextlib.redirect_stderr(io.StringIO()) as err:
                code = dsh_bridge.main(["status"])
        self.assertEqual(code, 1)
        self.assertNotIn("[退出码]", buf.getvalue())
        self.assertIn("boom", err.getvalue())

    @unittest.skipUnless(os.name == "nt", "requires Windows cmd.exe")
    def test_d13_cmd_wrapper_passes_through_exit_code(self):
        cmd_text = MAIN_PATH.with_name("dsh-bridge.cmd").read_text(encoding="ascii")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            (td_path / "dsh-bridge.cmd").write_text(cmd_text, encoding="ascii")
            (td_path / "dsh-bridge.py").write_text(
                "import sys\nprint('[退出码] code=8 (idle-timeout)')\nsys.exit(8)\n",
                encoding="utf-8",
            )
            env = dict(os.environ)
            env["DSH_BRIDGE_PYTHON"] = sys.executable
            proc = subprocess.run(
                ["cmd", "/c", str(td_path / "dsh-bridge.cmd")],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                env=env, timeout=60,
            )
        self.assertEqual(proc.returncode, 8, proc.stderr)
        self.assertIn("[退出码] code=8 (idle-timeout)", proc.stdout)

    @unittest.skipUnless(os.name == "nt", "requires Windows cmd.exe")
    def test_d13_real_cmd_wrapper_bad_subcommand_returns_2(self):
        env = dict(os.environ)
        env["DSH_BRIDGE_PYTHON"] = sys.executable
        proc = subprocess.run(
            ["cmd", "/c", str(MAIN_PATH.with_name("dsh-bridge.cmd")), "definitely-not-a-subcommand"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=60,
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)

    def test_d17_windows_resume_hint_uses_cmd_wrapper(self):
        with mock.patch.object(dsh_bridge.os, "name", "nt"):
            self.assertEqual(
                dsh_bridge.resume_watch_command("sid-win", 12),
                "dsh-bridge.cmd watch sid-win --from-cursor 12 --exit-on-idle --summary --max-tools 0",
            )
            self.assertEqual(
                dsh_bridge.resume_watch_command("sid-win", None),
                "dsh-bridge.cmd watch sid-win --from-cursor auto --exit-on-idle --summary --max-tools 0",
            )
            state = dsh_bridge.SummaryState(sid="sid-win")
            state.note_cursor(12)
            self.assertEqual(
                state._resume_hint(),
                "续接：dsh-bridge.cmd watch sid-win --from-cursor 12 --exit-on-idle --summary --max-tools 0",
            )

    def test_d23_long_thinking_warning_in_heartbeat(self):
        clock = {"t": 1000.0}
        with mock.patch.object(dsh_bridge.time, "monotonic", lambda: clock["t"]):
            state = dsh_bridge.SummaryState(
                summary_heartbeat=True, heartbeat_tools=0, heartbeat_secs=10, sid="sid1",
            )
            clock["t"] = 1010.0
            _, out1 = capture_stdout(state.maybe_heartbeat)
            self.assertIn("⏱️ [进度]", out1)
            self.assertNotIn("长思考预警", out1)
            clock["t"] = 1320.0
            code, out2 = capture_stdout(state.maybe_heartbeat)
        self.assertIsNone(code)
        self.assertIn("idle=310s", out2)
        self.assertIn("（长思考预警：建议核查是否过度推演或改用 effort=low）", out2)

    def test_d23_idle_timeout_returns_8(self):
        clock = {"t": 1000.0}
        with mock.patch.object(dsh_bridge.time, "monotonic", lambda: clock["t"]):
            state = dsh_bridge.SummaryState(
                summary_heartbeat=True, heartbeat_tools=0, heartbeat_secs=10,
                idle_timeout_secs=120, sid="sid-t",
            )
            state.note_cursor(7)
            state.step = 3
            state.tool_counts["read"] = 2
            clock["t"] = 1010.0
            state.maybe_heartbeat()
            clock["t"] = 1130.0
            code, out = capture_stdout(state.maybe_heartbeat)
        self.assertEqual(code, 8)
        self.assertIn("⚠️ [早退告警] 已连续静止 120s（达到 --idle-timeout-secs 120s）", out)
        self.assertIn("step=3", out)
        self.assertIn("tools=2", out)
        self.assertIn("cursor=7", out)
        self.assertIn("续接：", out)

    def test_d23_idle_timeout_propagates_through_handle_event(self):
        clock = {"t": 1000.0}
        with mock.patch.object(dsh_bridge.time, "monotonic", lambda: clock["t"]):
            state = dsh_bridge.SummaryState(
                summary_heartbeat=True, heartbeat_tools=0, heartbeat_secs=10,
                idle_timeout_secs=60, sid="sid-t",
            )
            clock["t"] = 1010.0
            state.maybe_heartbeat()
            clock["t"] = 1070.0
            code, out = capture_stdout(lambda: state.handle_event({"type": "heartbeat/ping"}))
        self.assertEqual(code, 8)
        self.assertIn("已连续静止 60s", out)

    def test_d23_parser_and_wiring_for_idle_timeout(self):
        parser = dsh_bridge.build_parser()
        args = parser.parse_args(["watch", "sid1", "--idle-timeout-secs", "45", "--whitelist", "src", "tests"])
        self.assertEqual(args.idle_timeout_secs, 45)
        self.assertEqual(args.whitelist, ["src", "tests"])
        kwargs = dsh_bridge.listen_kwargs(args)
        self.assertEqual(kwargs["idle_timeout_secs"], 45)
        self.assertEqual(kwargs["whitelist"], ["src", "tests"])
        created = {}
        real_state = dsh_bridge.SummaryState

        def fake_state(**kw):
            created.update(kw)
            return real_state(**kw)

        with mock.patch.object(dsh_bridge, "read_token", return_value="tok"), \
             mock.patch.object(dsh_bridge.urllib.request, "urlopen", return_value=FakeResponse([])), \
             mock.patch.object(dsh_bridge, "SummaryState", side_effect=fake_state):
            code, _out = capture_stdout(lambda: dsh_bridge.stream_session(
                "http://127.0.0.1:1", "sid1", exit_on_idle=True, since=-1,
                verbose=False, as_json=False, summary=False, diff_stat=False,
                idle_timeout_secs=45, whitelist=["src"],
            ))
        self.assertEqual(code, 0)
        self.assertEqual(created["idle_timeout_secs"], 45)
        self.assertEqual(created["whitelist"], ["src"])
        self.assertEqual(created["max_reply_chars"], 0)

    def test_d25_new_file_line_count_and_residue_warning(self):
        with tempfile.TemporaryDirectory() as td:
            tracker = dsh_bridge.DiffStatTracker("http://x", "sid", scope="session")
            tracker.available = True
            tracker.cwd = td
            tracker.git_root = td
            tracker.has_head = True

            def fake(args):
                cp = mock.Mock()
                cp.returncode = 0
                cp.stderr = ""
                cp.stdout = "?? new.txt\n?? bin.dat\n" if "status" in args else ""
                return cp

            tracker.note_tool_call("write", {"file_path": "new.txt"})
            tracker.note_tool_call("write", {"file_path": "bin.dat"})
            (Path(td) / "new.txt").write_text("a\nb\nc\n", encoding="utf-8")
            (Path(td) / "bin.dat").write_bytes(b"\x00\x01\x02")
            with mock.patch.object(tracker, "_run_git", side_effect=fake):
                _, out = capture_stdout(tracker.on_turn_end)
        self.assertIn("+ 新增: new.txt (3 lines)", out)
        self.assertIn("+ 新增: bin.dat (3 bytes)", out)
        self.assertIn("⚠️ [新增未跟踪文件] 共 2 个（请审校确认无临时脚本/探针残留）", out)

    def test_d25_oversize_new_file_shows_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            tracker = dsh_bridge.DiffStatTracker("http://x", "sid", scope="session")
            tracker.available = True
            tracker.cwd = td
            tracker.git_root = td
            tracker.has_head = True
            tracker.new_file_text_max = 4

            def fake(args):
                cp = mock.Mock()
                cp.returncode = 0
                cp.stderr = ""
                cp.stdout = "?? big.txt\n" if "status" in args else ""
                return cp

            tracker.note_tool_call("write", {"file_path": "big.txt"})
            (Path(td) / "big.txt").write_text("12345", encoding="utf-8")
            with mock.patch.object(tracker, "_run_git", side_effect=fake):
                _, out = capture_stdout(tracker.on_turn_end)
        self.assertIn("+ 新增: big.txt (5 bytes)", out)
        self.assertIn("⚠️ [新增未跟踪文件] 共 1 个", out)

    def test_d26_states_shows_phase_and_last_event(self):
        parser = dsh_bridge.build_parser()
        args = parser.parse_args(["states"])

        def fake(url, method, path, body=None, timeout=120):
            return {
                "items": [
                    {
                        "sessionId": "sid-p",
                        "running": True,
                        "phase": "editing",
                        "lastEventType": "tool/call",
                        "cursor": 3,
                    }
                ]
            }

        with mock.patch.object(dsh_bridge, "api_request", side_effect=fake):
            code, out = capture_stdout(lambda: dsh_bridge.cmd_states(args))
        self.assertEqual(code, 0)
        self.assertIn("sid-p", out)
        self.assertIn("运行中(editing·tool/call)", out)

    def test_d26_state_keeps_json_passthrough(self):
        parser = dsh_bridge.build_parser()
        args = parser.parse_args(["state", "sid-p"])
        payload = {"state": {"running": True, "phase": "editing", "lastEventType": "tool/call"}}
        with mock.patch.object(dsh_bridge, "api_request", return_value=payload):
            _, out = capture_stdout(lambda: dsh_bridge.cmd_state(args))
        self.assertIn('"phase": "editing"', out)
        self.assertIn('"lastEventType": "tool/call"', out)

    def test_d27_repeated_reads_after_compress_warn_once(self):
        state = dsh_bridge.SummaryState(cwd="X:/repo", sid="sid1")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            state.handle_event({"type": "turn/start", "turn": 1, "seq": 1})
            state.handle_event({"type": "tool/call", "seq": 2, "name": "compress", "arguments": {}})
            self.assertTrue(state.saw_compress_in_turn)
            state.handle_event({"type": "tool/call", "seq": 3, "name": "read", "arguments": {"path": "X:/repo/a.py"}})
            state.handle_event({"type": "tool/call", "seq": 4, "name": "ops_read_files", "arguments": {"files": [{"path": "a.py"}]}})
            state.handle_event({"type": "tool/call", "seq": 5, "name": "ops_inspect_local_file", "arguments": {"file_path": "X:/repo/a.py"}})
            state.handle_event({"type": "tool/call", "seq": 6, "name": "read", "arguments": {"path": "X:/repo/a.py"}})
        out = buf.getvalue()
        self.assertIn("⚠️ [重复读取] 压缩后已重复读取 a.py 3 次，建议收窄上下文", out)
        self.assertEqual(out.count("⚠️ [重复读取]"), 1)

    def test_d27_reads_before_compress_or_new_turn_do_not_count(self):
        state = dsh_bridge.SummaryState(cwd="X:/repo", sid="sid1")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            state.handle_event({"type": "turn/start", "turn": 1, "seq": 1})
            for seq in (2, 3, 4):
                state.handle_event({"type": "tool/call", "seq": seq, "name": "read", "arguments": {"path": "a.py"}})
            state.handle_event({"type": "tool/call", "seq": 5, "name": "compress", "arguments": {}})
            state.handle_event({"type": "tool/call", "seq": 6, "name": "read", "arguments": {"path": "a.py"}})
            state.handle_event({"type": "turn/start", "turn": 2, "seq": 7})
            self.assertFalse(state.saw_compress_in_turn)
            self.assertEqual(state.post_compress_reads, {})
        self.assertNotIn("重复读取", buf.getvalue())

    def test_d29_cmd_new_permission_note_and_readonly_hint(self):
        def make_args(permission="read-only"):
            return argparse.Namespace(
                url="http://x", cwd="/tmp", preset=None, title=None,
                permission=permission, effort=None, json=False,
            )

        def with_note(url, method, path, body=None, timeout=120):
            return {
                "sessionId": "sid-new",
                "workspaceId": "w",
                "cwd": "/tmp",
                "agentPreset": "unrestricted-child-x",
                "permissionNote": "宿主返回的只读说明",
            }

        with mock.patch.object(dsh_bridge, "api_request", side_effect=with_note):
            _, out = capture_stdout(lambda: dsh_bridge.cmd_new(make_args()))
        self.assertIn("（注：宿主返回的只读说明）", out)
        self.assertNotIn("unrestricted-child-*", out)

        def no_note(url, method, path, body=None, timeout=120):
            return {
                "sessionId": "sid-new",
                "workspaceId": "w",
                "cwd": "/tmp",
                "agentPreset": "unrestricted-child-x",
            }

        with mock.patch.object(dsh_bridge, "api_request", side_effect=no_note):
            _, out = capture_stdout(lambda: dsh_bridge.cmd_new(make_args()))
        self.assertIn("（注：unrestricted-child-* 为宿主内部预设名；实际只读门禁由 permissionRequested 控制）", out)

        with mock.patch.object(dsh_bridge, "api_request", side_effect=no_note):
            _, out = capture_stdout(lambda: dsh_bridge.cmd_new(make_args("workspace-write")))
        self.assertNotIn("（注：", out)

    def test_d19_whitelist_out_of_bounds_warns_non_blocking(self):
        with tempfile.TemporaryDirectory() as td:
            state = dsh_bridge.SummaryState(cwd=td, whitelist=["src"], sid="sid1")
            ok = os.path.join(td, "src", "ok.py")
            bad = os.path.join(td, "other", "bad.py")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertIsNone(state.handle_event({
                    "type": "tool/call", "seq": 1, "name": "write", "arguments": {"path": ok},
                }))
                self.assertIsNone(state.handle_event({
                    "type": "tool/call", "seq": 2, "name": "write", "arguments": {"path": bad},
                }))
                self.assertIsNone(state.handle_event({
                    "type": "tool/call", "seq": 3, "name": "write", "arguments": {"path": bad},
                }))
            out = buf.getvalue()
        self.assertIn("⚠️ [白名单越界] 修改了白名单外文件: other/bad.py", out)
        self.assertNotIn("白名单越界] 修改了白名单外文件: src/ok.py", out)
        self.assertEqual(out.count("⚠️ [白名单越界]"), 1)
        self.assertIn("src/ok.py", out)

    def test_d19_no_whitelist_no_warning(self):
        state = dsh_bridge.SummaryState(cwd="X:/repo", sid="sid1")
        _, out = capture_stdout(lambda: state.handle_event({
            "type": "tool/call", "seq": 1, "name": "write", "arguments": {"path": "X:/repo/a.py"},
        }))
        self.assertNotIn("白名单越界", out)


if __name__ == "__main__":
    unittest.main()
