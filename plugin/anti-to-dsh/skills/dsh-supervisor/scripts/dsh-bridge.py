#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""dsh-bridge — 零依赖本地 CLI，连接 DSH 桌面版 anti-to-dsh-bridge 插件（默认 127.0.0.1:3089）。

本脚本随 Antigravity 插件 `anti-to-dsh` 一起分发（plugin/anti-to-dsh/skills/dsh-supervisor/scripts/），
完全自包含：同目录的 dsh-bridge.cmd 会直接调用 %~dp0dsh-bridge.py，不依赖 ~/.dsh/dsh-bridge/ 或全局 PATH。

使 Antigravity 能直接在正在运行的 DSH 桌面版进程内：
- 新建会话（桌面版左侧边栏秒级刷新出现）
- 发送指令 / 中途无损纠偏 (--steer)（桌面版聊天窗实时显示指令与回复）
- 实时监听事件流 (watch / send --watch / run)
- 查看会话列表与历史记录（支持无缝半路接管桌面版已有会话）
- 执行 slash 命令 (/permission, /plan, /compact) 与中止 turn (cancel)
- 读取 DSH 侧三态闸门（full / readonly / paused）、工作区白名单与最近请求时间

安全边界：DSH 侧可能处于 paused（HTTP 423）或 readonly（HTTP 403）。那是 DSH 用户主动设的闸门，
本脚本只会如实报错并给出处置建议，绝不自行绕过，也绝不静默降级到 `dsh headless`。
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DSH_HOME = Path(os.environ.get("DSH_HOME") or (Path.home() / ".dsh"))
CLI_VERSION = "3.4.0"
DEFAULT_URL = os.environ.get("DSH_BRIDGE_URL", "http://127.0.0.1:3089").rstrip("/")
TOKEN_FILE = Path(os.environ.get("DSH_BRIDGE_TOKEN_FILE") or (DSH_HOME / ".anti-to-dsh-token"))
EFFORT_CHOICES = ["off", "low", "medium", "high", "xhigh", "max"]
EFFORT_HELP = "off|low|medium|high|xhigh|max"
_HEALTH_EFFORTS: dict[str, list[str]] = {}


def configure_stdio(stdout=None, stderr=None) -> None:
    """Force UTF-8 stdout/stderr. Objects without reconfigure are left alone."""
    streams = (
        sys.stdout if stdout is None else stdout,
        sys.stderr if stderr is None else stderr,
    )
    for stream in streams:
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError, AttributeError, TypeError):
            continue


configure_stdio()


def bridge_invocation() -> str:
    """How this process was launched, without a bare `dsh-bridge` that may not be on PATH."""
    exe = Path(sys.executable).name or "python"
    script = Path(__file__).name or "dsh-bridge.py"
    return f"{exe} {script}"

TAG_MAP = {
    "dispatch": "[Antigravity 指挥]",
    "steer": "[Antigravity 纠偏]",
    "review": "[Antigravity 审核反馈]",
    "takeover": "[Antigravity 接管]",
    "none": "",
}

MODE_LABELS = {
    "full": "full（全部放行）",
    "readonly": "readonly（只读：写操作被 DSH 侧拒绝）",
    "paused": "paused（已熔断：除 /health 外全部 423）",
}


class BridgeError(Exception):
    def __init__(self, message: str, status: int | None = None, code: str | None = None, payload=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.payload = payload


# ---------------------------------------------------------------------------
# 错误文案：DSH 侧主动熔断 / 只读 / 越界时的清晰中文提示
# ---------------------------------------------------------------------------

def describe_http_error(status: int, code: str | None, message: str) -> str:
    code = (code or "").strip()

    if status == 423 or code == "bridge/paused":
        return "\n".join(
            [
                "DSH 桌面版桥接已被主动熔断（HTTP 423 · bridge/paused）。",
                f"DSH 侧原始说明：{message or '（无）'}",
                "含义：DSH 用户执行了 /anti pause（或插件 config.mode=paused）。这是 DSH 侧**有意**关闭的写入通道，",
                "      不是网络抖动、不是密钥失效、更不是权限不足。",
                "现在必须这样做：",
                "  1) 立刻停止派发 / 纠偏 / 建会话等一切写操作，不要重试、不要换端口、不要改 token 试图绕过；",
                "  2) 把「DSH 侧处于 paused」这一事实如实汇报给用户；",
                "  3) 等用户明确要求恢复后，由**用户**在 DSH 会话（或桌面版聊天框）里执行 /anti resume；",
                "  4) 恢复后重跑 `dsh-bridge status` 确认 mode=full，再继续原有任务。",
                "禁止：改用 `dsh headless` 兜底绕过熔断（除非用户明确指示）。",
            ]
        )

    if status == 403 and code == "bridge/read-only":
        return "\n".join(
            [
                "DSH 桌面版桥接处于只读模式（HTTP 403 · bridge/read-only）。",
                f"DSH 侧原始说明：{message or '（无）'}",
                "含义：DSH 只放行 /health、会话列表、会话状态、历史事件与事件流；",
                "      新建会话、发指令、纠偏、执行 slash 命令、改名、中止——全部被 DSH 侧拒绝。",
                "      这是 DSH 用户主动设的只读闸门，不是密钥或路径问题。",
                "现在必须这样做：",
                "  1) 停止写操作，不要尝试其它 endpoint、不要降级 headless；",
                "  2) 把「DSH 侧只读」如实汇报给用户；",
                "  3) 需要写入时，请用户在 DSH 会话里执行 /anti full 解除只读；",
                "  4) 解除后重跑 `dsh-bridge status` 复核 mode，再继续。",
            ]
        )

    if status == 403 and code == "bridge/workspace-denied":
        return "\n".join(
            [
                "目标工作区不在 DSH 侧白名单内（HTTP 403 · bridge/workspace-denied）。",
                f"DSH 侧原始说明：{message or '（无）'}",
                "含义：DSH 的 allowedWorkspaces 白名单只允许操作白名单目录**及其子目录**里的会话，",
                "      其它目录一律拒绝（fail-closed，包含新建会话的目标 cwd）。",
                "现在必须这样做：",
                "  1) 不要用别的 sessionId 或换 cwd 反复试探白名单边界；",
                "  2) 把被拒绝的 cwd 和当前白名单原样汇报给用户；",
                "  3) 请用户在 DSH 侧执行 /anti status 查看 allowedWorkspaces；必要时调整插件 config.allowedWorkspaces 后重载插件。",
            ]
        )

    if status == 409 or code == "bridge/session-busy":
        return "\n".join(
            [
                "会话当前正在运行中（HTTP 409 · bridge/session-busy）。",
                f"DSH 侧原始说明：{message or '（无）'}",
                "含义：该会话可能正由用户在 DSH 桌面版亲自操作，或上一轮尚未结束；默认 queue 模式不会插队。",
                "现在必须这样做：",
                "  1) 如需中途纠偏：改用 `--steer`（无损打断当前 turn 并转向）；",
                "  2) 如需强制排队：追加 `--queue`（向服务端传 allowBusy=true）；",
                "  3) 否则先用 `dsh-bridge state <sid>` 查看 running 状态，等本轮结束后再发送。",
            ]
        )

    if status == 403:
        return "\n".join(
            [
                f"DSH 侧拒绝了该请求（HTTP 403 · {code or 'forbidden'}）。",
                f"DSH 侧原始说明：{message or '（无）'}",
                "这通常是 DSH 的只读闸门或工作区白名单生效；先跑 `dsh-bridge status` 看 mode 与 allowedWorkspaces，再如实汇报用户，不要绕过。",
            ]
        )

    if status == 401:
        return "\n".join(
            [
                "桥接密钥不匹配（HTTP 401 · unauthorized）。",
                "含义：本地 ~/.dsh/.anti-to-dsh-token 与 DSH 侧内存中的有效 token 不一致，",
                f"      常见原因是 DSH 侧刚执行过 /anti rotate（会立即作废旧 token）。密钥文件：{TOKEN_FILE}",
                "处理：请用户在 DSH 会话里执行 /anti rotate（或 /anti status 确认桥接正常），让两边重新对齐，然后重跑 `dsh-bridge status`。",
                "不要手工猜测或复用旧 token，也不要降级 headless。",
            ]
        )

    if status == 503 and code == "bridge/disposed":
        return "\n".join(
            [
                "DSH 侧桥接插件正在关闭（HTTP 503 · bridge/disposed）。",
                "处理：等 DSH 桌面版重启 / 插件重载完成后重试；期间不要改用 headless 兜底。",
            ]
        )

    if status == 404:
        text = message or ""
        lowered = text.lower()
        session_missing = code == "session/not-found" or any(
            hint in text or hint in lowered
            for hint in (
                "会话不存在",
                "会话已被删除",
                "session not found",
                "session does not exist",
                "no such session",
                "unknown session",
            )
        )
        if session_missing:
            return "\n".join(
                [
                    "会话 ID 不存在或已被删除，请核对完整 UUID 或执行 sessions 查询。",
                    f"DSH 侧原始说明：{text or '（无）'}",
                ]
            )
        return "\n".join(
            [
                f"DSH 侧没有这个路由（HTTP 404 · {code or 'not-found'}）。",
                f"DSH 侧原始说明：{text or '（无）'}",
                "常见原因：DSH 侧装的是旧版插件（缺少该能力）。请在插件管理里把 anti-to-dsh-bridge 升级到 v3.3.0 后重载。",
            ]
        )

    return f"HTTP {status} [{code or 'error'}]: {message}"


def connection_error_text(base_url: str, reason) -> str:
    return "\n".join(
        [
            f"无法连接 DSH 桌面版桥接插件（{base_url}）：{reason}",
            "可能原因：DSH 桌面版没启动 / anti-to-dsh-bridge 插件被禁用或加载失败 / 端口被改。",
            "处理：如实向用户汇报「DSH 未开或插件已禁用」，并请其在桌面版插件管理里确认 anti-to-dsh-bridge 已启用；",
            "      确认后重跑 `dsh-bridge status` 复核。",
            "注意：默认**禁止**静默降级到 `dsh headless`！只有当用户明确指示「用 headless 跑」时才可切换。",
        ]
    )


# ---------------------------------------------------------------------------
# HTTP 层
# ---------------------------------------------------------------------------

def read_token() -> str:
    env_tok = os.environ.get("DSH_BRIDGE_TOKEN", "").strip()
    if env_tok:
        return env_tok
    if not TOKEN_FILE.exists():
        raise BridgeError(
            "\n".join(
                [
                    f"未找到桥接密钥文件 {TOKEN_FILE}。",
                    "请确认 DSH 桌面版已加载 anti-to-dsh-bridge 插件并至少重启过一次（插件启动时会自动生成该文件）。",
                    "若插件已启用仍没有该文件，请检查 DSH_HOME 环境变量是否指向了别的目录。",
                ]
            )
        )
    try:
        tok = TOKEN_FILE.read_text(encoding="utf-8").strip()
    except (PermissionError, OSError):
        raise BridgeError(
            "无法读取 token 文件（Windows 下运行 CLI 需开启 BypassSandbox: true）"
            f"：{TOKEN_FILE}"
        ) from None
    if not tok:
        raise BridgeError(f"密钥文件 {TOKEN_FILE} 为空。请在 DSH 会话里执行 /anti rotate 重新生成。")
    return tok


def api_request(base_url: str, method: str, path: str, body: dict | None = None, timeout: int = 120) -> dict:
    token = read_token()
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    if data is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(f"{base_url}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            parsed = json.loads(resp.read().decode("utf-8"))
        if isinstance(parsed, dict) and path.split("?", 1)[0] == "/health":
            efforts = parsed.get("supportedEfforts")
            if isinstance(efforts, list):
                _HEALTH_EFFORTS[base_url] = [x for x in efforts if isinstance(x, str)]
        return parsed
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        code = None
        message = raw[:300]
        payload = None
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                payload = parsed
                err = parsed.get("error") or {}
                if isinstance(err, dict):
                    code = err.get("code") or parsed.get("code")
                    message = err.get("message") or message
                else:
                    code = parsed.get("code")
        except (json.JSONDecodeError, ValueError):
            pass
        raise BridgeError(describe_http_error(e.code, code, message), status=e.code, code=code, payload=payload) from None
    except urllib.error.URLError as e:
        raise BridgeError(connection_error_text(base_url, e.reason)) from None
    except TimeoutError:
        raise BridgeError(f"请求 DSH 桥接超时（{base_url}{path}，{timeout}s）。若 DSH 正在长时间思考，可加大超时或改用 watch 监听。") from None


def read_text_arg(value: str | None, file_path: str | None = None) -> str:
    if file_path:
        if value is not None and value != "-":
            raise BridgeError("--file 与位置文本不能同时提供（位置文本传 - 表示从 stdin 读取）")
        try:
            return Path(file_path).expanduser().read_text(encoding="utf-8-sig")
        except OSError as e:
            raise BridgeError(f"读取文件失败 {file_path}: {e}") from None
        except UnicodeDecodeError as e:
            raise BridgeError(f"文件不是有效的 UTF-8 文本 {file_path}: {e}") from None
    if value is None or value == "-":
        return sys.stdin.read()
    return value


def apply_tag(text: str, tag: str) -> str:
    prefix = TAG_MAP.get(tag, tag)
    if not prefix:
        return text
    if text.lstrip().startswith(prefix):
        return text
    return f"{prefix}\n{text}"


def extract_title(item: dict) -> str:
    if item.get("title"):
        return str(item["title"])
    vals = (item.get("projections") or {}).get("values") or {}
    if vals.get("title"):
        return str(vals["title"])
    return "-"


def parse_json_maybe(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (json.JSONDecodeError, ValueError):
            return value
    return value


WRITE_TOOL_NAMES = {"write", "write_file", "create_file", "ops_write_file", "ops_create_file", "tools.write"}
EDIT_TOOL_NAMES = {"edit", "edit_file", "ops_edit_file", "tools.edit"}
PATCH_TOOL_NAMES = {"apply_patch", "ops_apply_patch", "tools.apply_patch"}
RUN_CODE_TOOL_NAMES = {"run_code", "ops_run_code"}
RUN_CODE_WRITE_CALL_RE = re.compile(
    r"\b(?:ops_edit_file|ops_write_file|ops_create_file|ops_delete_file|ops_apply_patch|tools\.edit|tools\.write|tools\.apply_patch)\s*\("
)
RUN_CODE_PATH_RE = re.compile(r"(?<![\w])(?:file_path|filePath|path)\s*:\s*[\"'`]([^\"'`\n]+)")
PATCH_FILE_RE = re.compile(r"^\*\*\*\s+(?:Add|Update|Delete)\s+File:\s*(.+?)\s*$", re.M)
PATCH_MOVE_RE = re.compile(r"^\*\*\*\s+Move\s+to:\s*(.+?)\s*$", re.M)


def _dedupe_paths(paths: list[str]) -> list[str]:
    unique: list[str] = []
    for p in paths:
        p = p.strip()
        if p and p not in unique:
            unique.append(p)
    return unique


def _run_code_write_windows(code: str) -> list[str]:
    windows: list[str] = []
    for m in RUN_CODE_WRITE_CALL_RE.finditer(code):
        open_idx = code.find("(", m.start(), m.end())
        if open_idx < 0:
            continue
        depth = 0
        quote = None
        escaped = False
        i = open_idx
        while i < len(code):
            ch = code[i]
            if quote:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == quote:
                    quote = None
            else:
                if ch in ("'", '"', "`"):
                    quote = ch
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        break
            i += 1
        windows.append(code[m.start():i + 1] if i < len(code) else code[m.start():])
    return windows


def _extract_run_code_paths(code: str) -> list[str]:
    paths: list[str] = []
    for window in _run_code_write_windows(code):
        for m in RUN_CODE_PATH_RE.finditer(window):
            paths.append(m.group(1).strip())
        patch_view = window.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\r", "\n")
        for m in PATCH_FILE_RE.finditer(patch_view):
            paths.append(m.group(1).strip())
        for m in PATCH_MOVE_RE.finditer(patch_view):
            paths.append(m.group(1).strip())
    return _dedupe_paths(paths)


def extract_modified_paths(tool_name: str | None, arguments) -> list[str]:
    name = (tool_name or "").lower()
    parsed = parse_json_maybe(arguments)
    paths: list[str] = []

    if name in RUN_CODE_TOOL_NAMES:
        code = ""
        if isinstance(parsed, dict) and isinstance(parsed.get("code"), str):
            code = parsed["code"]
        elif isinstance(parsed, str):
            code = parsed
        return _extract_run_code_paths(code) if code else []

    if name in WRITE_TOOL_NAMES or name in EDIT_TOOL_NAMES:
        if isinstance(parsed, dict):
            for key in ("path", "file_path", "filePath", "file", "filename", "target_file", "targetFile", "target"):
                val = parsed.get(key)
                if isinstance(val, str) and val.strip():
                    paths.append(val.strip())
                    break
        elif isinstance(parsed, str) and parsed.strip() and "\n" not in parsed and len(parsed) < 512:
            paths.append(parsed.strip())
        return _dedupe_paths(paths)

    if name not in PATCH_TOOL_NAMES:
        return []

    patch_text = ""
    if isinstance(parsed, dict):
        for key in ("patch", "input", "content", "diff", "text"):
            val = parsed.get(key)
            if isinstance(val, str) and val:
                patch_text = val
                break
    elif isinstance(parsed, str):
        patch_text = parsed
    if not patch_text:
        return []
    for m in PATCH_FILE_RE.finditer(patch_text):
        paths.append(m.group(1).strip())
    for m in PATCH_MOVE_RE.finditer(patch_text):
        paths.append(m.group(1).strip())
    for m in re.finditer(r"^\+\+\+\s+(?:b/)?(.+?)\s*$", patch_text, re.M):
        p = m.group(1).strip()
        if p and p != "/dev/null":
            paths.append(p)
    return _dedupe_paths(paths)


READ_TOOL_NAMES = {"read", "ops_read_files", "ops_inspect_local_file"}


def extract_read_paths(tool_name: str | None, arguments) -> list[str]:
    name = (tool_name or "").lower()
    if name not in READ_TOOL_NAMES:
        return []
    parsed = parse_json_maybe(arguments)
    paths: list[str] = []

    def collect(obj) -> None:
        if isinstance(obj, dict):
            for key in ("path", "file_path", "filePath", "file", "filename", "target_file", "targetFile", "target"):
                val = obj.get(key)
                if isinstance(val, str) and val.strip():
                    paths.append(val.strip())
            for key in ("files", "paths", "items"):
                val = obj.get(key)
                if isinstance(val, list):
                    for item in val:
                        if isinstance(item, str):
                            s = item.strip()
                            if s:
                                paths.append(s)
                        else:
                            collect(item)
        elif isinstance(obj, str):
            s = obj.strip()
            if s and "\n" not in s and len(s) < 512:
                paths.append(s)

    collect(parsed)
    return _dedupe_paths(paths)


def format_usage(usage) -> str:
    if not isinstance(usage, dict):
        return str(usage)
    groups = [
        ("input", ("inputTokens", "input_tokens", "promptTokens", "prompt_tokens")),
        ("output", ("outputTokens", "output_tokens", "completionTokens", "completion_tokens")),
        ("total", ("totalTokens", "total_tokens")),
        ("cacheRead", ("cacheReadTokens", "cache_read_tokens", "cachedInputTokens", "cached_input_tokens")),
    ]
    parts: list[str] = []
    used: set[str] = set()
    for label, keys in groups:
        for key in keys:
            if key in usage and usage[key] is not None:
                parts.append(f"{label}={usage[key]}")
                used.add(key)
                break
    for key, val in usage.items():
        if key not in used and not isinstance(val, (dict, list)) and val is not None:
            parts.append(f"{key}={val}")
    return ", ".join(parts) if parts else json.dumps(usage, ensure_ascii=False)


def render_question(questions, call_id: str | None = None) -> str:
    lines = [f"❓ [Agent 提问] callId={call_id or '?'}"]
    items = questions if isinstance(questions, list) else []
    if not items:
        lines.append("  （问题内容为空或无法解析，请到 DSH 桌面版查看）")
    for i, q in enumerate(items, 1):
        if not isinstance(q, dict):
            lines.append(f"  问题 {i}: {q}")
            continue
        title = q.get("header") or q.get("title") or f"问题 {i}"
        text = q.get("question") or q.get("text") or q.get("prompt") or ""
        lines.append(f"  问题 {i}: {title}")
        if text:
            lines.append(f"    正文: {text}")
        options = q.get("options") or q.get("choices") or []
        if isinstance(options, list) and options:
            lines.append("    选项:")
            for j, opt in enumerate(options, 1):
                if isinstance(opt, dict):
                    label = opt.get("label") or opt.get("text") or opt.get("value") or ""
                    desc = opt.get("description") or opt.get("detail") or ""
                    suffix = f" — {desc}" if desc else ""
                    lines.append(f"      {j}. {label}{suffix}")
                else:
                    lines.append(f"      {j}. {opt}")
    lines.append("  ⚠️ 请在 DSH 桌面版中回答，或把以上问题与选项转告用户。")
    return "\n".join(lines)


def build_summary_log_path(sid: str, log_file: str | None) -> Path:
    if log_file:
        return Path(log_file).expanduser()
    short = re.sub(r"[^A-Za-z0-9._-]", "_", sid)[-8:] or "session"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return Path(tempfile.gettempdir()) / f"dsh-bridge-{short}-{stamp}.log"


def truncate_reply(text: str, max_chars: int) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    head_len = int(max_chars * 0.72)
    tail_len = max_chars - head_len
    omitted = len(text) - head_len - tail_len
    if omitted <= 0:
        return text
    head = text[:head_len]
    tail = text[-tail_len:] if tail_len > 0 else ""
    return f"{head}… [已省略 {omitted} 字，完整内容见摘要日志] …{tail}"


class DiffStatTracker:
    def __init__(self, base_url: str, sid: str, scope: str = "session", modified_provider=None):
        self.base_url = base_url
        self.sid = sid
        self.scope = scope if scope in ("session", "repo") else "session"
        self.modified_provider = modified_provider
        self.cwd: str | None = None
        self.git_root: str | None = None
        self.baseline: set[str] = set()
        self.baseline_untracked: set[str] = set()
        self.regex_paths: list[str] = []
        self.available = False
        self.checked = False
        self.has_head = False
        self.turn_snapshots: dict[str, bytes | str | None] = {}
        self._snapshot_bytes = 0
        self._tmp_files: list[str] = []
        self.snap_file_max = 2 * 1024 * 1024
        self.snap_total_max = 32 * 1024 * 1024
        self.new_file_text_max = 2 * 1024 * 1024
        self._new_untracked_count = 0

    def _unavailable(self, reason: str) -> None:
        msg = " ".join(str(reason).split()) or "未知原因"
        print(f"（diff-stat 不可用：{msg}）", flush=True)
        self.available = False

    def _run_git(self, args: list[str]):
        try:
            return subprocess.run(
                ["git", "-C", self.cwd or ".", *args],
                shell=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3,
            )
        except FileNotFoundError:
            self._unavailable("未找到 git 可执行文件")
        except subprocess.TimeoutExpired:
            self._unavailable("git 命令超时")
        except (OSError, subprocess.SubprocessError) as e:
            self._unavailable(str(e))
        return None

    @staticmethod
    def _parse_status_lines(text: str) -> set[str]:
        return {line for line in text.splitlines() if line.strip()}

    @staticmethod
    def _porcelain_path(line: str) -> tuple[str, bool]:
        untracked = line.startswith("??")
        raw = line[3:] if len(line) > 3 else ""
        if " -> " in raw:
            raw = raw.split(" -> ")[-1]
        return raw.strip().strip('"'), untracked

    def _rel_in_cwd(self, p: str, base_dir: str | None = None) -> str | None:
        if not self.cwd:
            return None
        p = (p or "").strip()
        if not p:
            return None
        anchor = base_dir or self.cwd
        if os.path.isabs(p):
            abs_p = os.path.normpath(p)
        else:
            abs_p = os.path.normpath(os.path.join(anchor, p))
        try:
            cwd_n = os.path.normcase(os.path.abspath(self.cwd))
            abs_n = os.path.normcase(os.path.abspath(abs_p))
            if os.path.commonpath([cwd_n, abs_n]) != cwd_n:
                return None
        except ValueError:
            return None
        rel = os.path.relpath(abs_p, self.cwd)
        return rel.replace(os.sep, "/")

    def start(self) -> None:
        if self.checked:
            return
        self.checked = True
        try:
            res = api_request(self.base_url, "GET", "/sessions")
        except BridgeError as e:
            self._unavailable(str(e).splitlines()[0] if str(e) else "GET /sessions 失败")
            return
        except Exception as e:
            self._unavailable(str(e))
            return
        items = res.get("items") if isinstance(res, dict) else None
        cwd = None
        if isinstance(items, list):
            for it in items:
                if isinstance(it, dict) and it.get("sessionId") == self.sid:
                    cwd = it.get("cwd")
                    break
        if not cwd:
            self._unavailable("未找到会话 cwd")
            return
        self.cwd = os.path.abspath(str(cwd))
        cp = self._run_git(["rev-parse", "--show-toplevel"])
        if cp is None:
            return
        if cp.returncode != 0 or not cp.stdout.strip():
            self._unavailable("cwd 不在 git 工作区内")
            return
        self.git_root = os.path.abspath(cp.stdout.strip())
        head = self._run_git(["rev-parse", "--verify", "HEAD"])
        if head is None:
            return
        self.has_head = head.returncode == 0
        cp = self._run_git(["-c", "core.quotepath=false", "status", "--porcelain=v1", "-uall"])
        if cp is None:
            return
        if cp.returncode != 0:
            self._unavailable((cp.stderr or cp.stdout or "git status 失败").strip())
            return
        self.baseline = self._parse_status_lines(cp.stdout)
        self.baseline_untracked = self._untracked_rels(self.baseline)
        self.available = True

    def _untracked_rels(self, lines: set[str]) -> set[str]:
        found: set[str] = set()
        anchor = self.git_root or self.cwd
        for line in lines:
            path, is_untracked = self._porcelain_path(line)
            if path and is_untracked:
                rel = self._rel_in_cwd(path, base_dir=anchor)
                if rel:
                    found.add(rel)
        return found

    def _fallback_files(self, modified_files) -> None:
        files: list[str] = []
        if self.modified_provider is not None:
            try:
                files = [str(p) for p in (self.modified_provider() or []) if str(p).strip()]
            except Exception:
                files = []
        if not files and modified_files:
            files = [str(p) for p in modified_files if str(p).strip()]
        print("📁 修改文件（无 Git 兜底）:", flush=True)
        if not files:
            print("   （本轮未记录到修改文件）", flush=True)
            return
        for rel in files:
            abs_p = rel
            if self.cwd and not os.path.isabs(rel):
                abs_p = os.path.join(self.cwd, rel)
            size = ""
            try:
                if os.path.isfile(abs_p):
                    size = f" ({os.path.getsize(abs_p)} bytes)"
            except OSError:
                size = ""
            print(f"   - {rel}{size}", flush=True)

    def _is_truly_new(self, rel: str, delta_untracked: set[str], previous_untracked: set[str]) -> bool:
        if rel in previous_untracked:
            return False
        if not self.has_head:
            return rel in delta_untracked
        return True

    def _abs_rel(self, rel: str) -> str:
        return os.path.join(self.cwd or ".", rel.replace("/", os.sep))

    def _read_bytes(self, abs_p: str) -> bytes | None:
        try:
            with open(abs_p, "rb") as fh:
                return fh.read()
        except OSError:
            return None

    def _hash_file(self, abs_p: str) -> str | None:
        digest = hashlib.sha256()
        try:
            with open(abs_p, "rb") as fh:
                while True:
                    chunk = fh.read(1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
        except OSError:
            return None
        return digest.hexdigest()

    def _capture_snapshot(self, rel: str) -> None:
        if rel in self.turn_snapshots or not self.cwd:
            return
        abs_p = self._abs_rel(rel)
        if not os.path.isfile(abs_p):
            self.turn_snapshots[rel] = None
            return
        try:
            size = os.path.getsize(abs_p)
        except OSError:
            self.turn_snapshots[rel] = None
            return
        if size > self.snap_file_max or self._snapshot_bytes + size > self.snap_total_max:
            digest = self._hash_file(abs_p)
            self.turn_snapshots[rel] = "sha256:" + (digest or "unavailable")
            return
        data = self._read_bytes(abs_p)
        if data is None:
            self.turn_snapshots[rel] = None
            return
        self.turn_snapshots[rel] = data
        self._snapshot_bytes += len(data)

    def _release_snapshots(self) -> None:
        self.turn_snapshots.clear()
        self._snapshot_bytes = 0
        self._new_untracked_count = 0
        temps = list(self._tmp_files)
        self._tmp_files.clear()
        for path in temps:
            try:
                os.remove(path)
            except OSError:
                pass

    def _rewrite_diff_paths(self, text: str, tmp: str, actual: str, rel: str) -> str:
        reps: list[str] = []
        for path in (tmp, actual):
            if not path:
                continue
            reps.append(path)
            reps.append(os.path.abspath(path))
            reps.append(path.replace("\\", "/"))
            reps.append(os.path.abspath(path).replace("\\", "/"))
        for path in sorted(set(reps), key=len, reverse=True):
            if path:
                text = text.replace(path, rel)
        return text

    def _no_index_stat(self, before: bytes, actual: str, rel: str) -> list[str]:
        fd, tmp = tempfile.mkstemp(prefix="dsh-snap-")
        os.close(fd)
        self._tmp_files.append(tmp)
        try:
            with open(tmp, "wb") as fh:
                fh.write(before)
        except OSError:
            return [rel]
        cp = self._run_git(["diff", "--no-index", "--stat", "--", tmp, actual])
        if cp is None:
            return []
        if cp.returncode not in (0, 1):
            self._unavailable((cp.stderr or cp.stdout or "git diff --no-index 失败").strip())
            return []
        text = self._rewrite_diff_paths(cp.stdout or "", tmp, actual, rel)
        lines = [ln for ln in text.splitlines() if ln.strip()]
        return lines or [rel]

    def _index_stat(self, rel: str) -> list[str]:
        cp = self._run_git(["diff", "--stat", "--", rel])
        if cp is None:
            return [rel]
        if cp.returncode != 0:
            self._unavailable((cp.stderr or cp.stdout or "git diff 失败").strip())
            return [rel]
        lines = [ln for ln in (cp.stdout or "").splitlines() if ln.strip()]
        return lines or [rel]

    def _maybe_warn_hidden(self, rel: str, warned: set[str]) -> None:
        name = rel.replace("\\", "/").rsplit("/", 1)[-1]
        if not name.startswith(".") or rel in warned:
            return
        warned.add(rel)
        print(f"⚠️ [隐藏文件] 检测到未跟踪点文件: {rel}（审校清单，勿误提交）", flush=True)

    def _new_file_note(self, rel: str) -> str:
        abs_p = self._abs_rel(rel)
        try:
            size = os.path.getsize(abs_p)
        except OSError:
            return ""
        if size > self.new_file_text_max:
            return f" ({size} bytes)"
        data = self._read_bytes(abs_p)
        if data is None:
            return ""
        if b"\x00" in data:
            return f" ({len(data)} bytes)"
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return f" ({len(data)} bytes)"
        return f" ({len(text.splitlines())} lines)"

    def _print_new_file(self, rel: str) -> None:
        self._new_untracked_count += 1
        print(f"+ 新增: {rel}{self._new_file_note(rel)}", flush=True)

    def _emit_turn_snapshots(self, hidden_warned: set[str]) -> None:
        stat_lines: list[str] = []
        index_lines: list[str] = []
        for rel in list(self.turn_snapshots):
            snap = self.turn_snapshots[rel]
            abs_p = self._abs_rel(rel)
            exists = os.path.isfile(abs_p)
            if snap is None:
                if exists:
                    self._print_new_file(rel)
                    self._maybe_warn_hidden(rel, hidden_warned)
                continue
            if isinstance(snap, bytes):
                if not exists:
                    print(f"- 删除: {rel}", flush=True)
                    continue
                current = self._read_bytes(abs_p)
                if current is not None and current == snap:
                    continue
                stat_lines.extend(self._no_index_stat(snap, abs_p, rel))
                continue
            if isinstance(snap, str) and snap.startswith("sha256:"):
                if exists:
                    digest = self._hash_file(abs_p)
                    if digest and snap == "sha256:" + digest:
                        continue
                index_lines.extend(self._index_stat(rel))
        if stat_lines:
            print("📊 改动统计（git diff --stat）:", flush=True)
            for ln in stat_lines[:25]:
                print(f"   {ln}", flush=True)
        if index_lines:
            print("📊 改动统计（git diff --stat）:", flush=True)
            for ln in index_lines[:25]:
                print(f"   {ln} (相对index)", flush=True)

    def on_turn_start(self) -> None:
        self.regex_paths = []
        self._release_snapshots()

    def note_tool_call(self, name, arguments) -> None:
        if not self.available:
            return
        for p in extract_modified_paths(name, arguments):
            if p not in self.regex_paths:
                self.regex_paths.append(p)
            rel = self._rel_in_cwd(p, base_dir=self.cwd)
            if rel:
                self._capture_snapshot(rel)

    def on_turn_end(self, modified_files=None) -> None:
        try:
            self._on_turn_end_body(modified_files)
            if self._new_untracked_count > 0:
                print(
                    f"⚠️ [新增未跟踪文件] 共 {self._new_untracked_count} 个（请审校确认无临时脚本/探针残留）",
                    flush=True,
                )
        finally:
            self.regex_paths = []
            self._release_snapshots()

    def _on_turn_end_body(self, modified_files=None) -> None:
        if not self.available or not self.cwd:
            self._fallback_files(modified_files)
            return
        cp = self._run_git(["-c", "core.quotepath=false", "status", "--porcelain=v1", "-uall"])
        if cp is None:
            self._emit_turn_snapshots(set())
            self._fallback_files(modified_files)
            return
        if cp.returncode != 0:
            self._unavailable((cp.stderr or cp.stdout or "git status 失败").strip())
            self._emit_turn_snapshots(set())
            self._fallback_files(modified_files)
            return
        current_lines = self._parse_status_lines(cp.stdout)
        delta_lines = current_lines - self.baseline
        self.baseline = current_lines
        porcelain_anchor = self.git_root or self.cwd
        current_untracked = self._untracked_rels(current_lines)
        delta_untracked = self._untracked_rels(delta_lines)
        porcelain_paths: list[str] = []
        for line in delta_lines:
            p, _ = self._porcelain_path(line)
            if p:
                rel = self._rel_in_cwd(p, base_dir=porcelain_anchor)
                if rel and rel not in porcelain_paths:
                    porcelain_paths.append(rel)
        session_rels: list[str] = []
        for p in self.regex_paths:
            rel = self._rel_in_cwd(p, base_dir=self.cwd)
            if rel and rel not in session_rels:
                session_rels.append(rel)
        if self.scope == "repo":
            target: list[str] = []
            for rel in session_rels + porcelain_paths:
                if rel not in target:
                    target.append(rel)
        else:
            target = session_rels
        previous_untracked = set(self.baseline_untracked)
        self.baseline_untracked = set(current_untracked)
        hidden_warned: set[str] = set()
        self._emit_turn_snapshots(hidden_warned)
        if target:
            tracked: list[str] = []
            untracked: list[str] = []
            for rel in target:
                if rel in current_untracked:
                    untracked.append(rel)
                else:
                    tracked.append(rel)
            tracked = [rel for rel in tracked if rel not in self.turn_snapshots]
            diff_failed = False
            if tracked and self.has_head:
                cp = self._run_git(["diff", "--stat", "--", *tracked])
                if cp is None:
                    diff_failed = True
                elif cp.returncode != 0:
                    self._unavailable((cp.stderr or cp.stdout or "git diff 失败").strip())
                    diff_failed = True
                else:
                    lines = [ln for ln in cp.stdout.splitlines() if ln.strip()]
                    if lines:
                        print("📊 改动统计（git diff --stat）:", flush=True)
                        for ln in lines[:25]:
                            print(f"   {ln}", flush=True)
            if not diff_failed:
                for rel in untracked:
                    if rel in self.turn_snapshots:
                        continue
                    if self._is_truly_new(rel, delta_untracked, previous_untracked):
                        self._print_new_file(rel)
        for rel in sorted(delta_untracked):
            self._maybe_warn_hidden(rel, hidden_warned)


def clip_text(value, limit: int = 300) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        try:
            value = json.dumps(value, ensure_ascii=False)
        except TypeError:
            value = str(value)
    value = value.replace("\r", " ").replace("\n", " ").strip()
    if len(value) > limit:
        return value[:limit] + "…"
    return value


def normalize_modified_path(path: str, cwd: str | None = None) -> str:
    text = (path or "").strip().replace("\\", "/")
    while "//" in text:
        text = text.replace("//", "/")
    if text.startswith("./"):
        text = text[2:]
    root = (cwd or "").strip().replace("\\", "/").rstrip("/")
    if root and text:
        cmp_text = text.lower() if os.name == "nt" else text
        cmp_root = root.lower() if os.name == "nt" else root
        if cmp_text == cmp_root:
            return ""
        prefix = cmp_root + "/"
        if cmp_text.startswith(prefix):
            text = text[len(root) + 1 :]
    return text


def paths_are_alias(a: str, b: str) -> bool:
    if os.name == "nt":
        left, right = a.lower(), b.lower()
    else:
        left, right = a, b
    if left == right:
        return True
    return left.endswith("/" + right) or right.endswith("/" + left)


def format_approval_line(ev: dict) -> str:
    seq = ev.get("seq", "?")
    command = ev.get("command")
    if command is None and isinstance(ev.get("arguments"), dict):
        command = ev["arguments"].get("command")
    if command is None and isinstance(ev.get("data"), dict):
        command = ev["data"].get("command")
    shown = clip_text(command if command is not None else "", 300)
    return (
        f"⚠️ [#{seq} 待审批] id={ev.get('id')} tool={ev.get('toolName')} "
        f"reason={ev.get('reason') or ''} command={shown}"
    )


def format_tool_dist(counts: dict) -> str:
    if not counts:
        return "工具分布: （无）"
    parts = [f"{name}={count}" for name, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
    return "工具分布: " + ", ".join(parts)


def resume_watch_command(sid: str, cursor) -> str:
    has_cursor = isinstance(cursor, int) and cursor >= 0
    if os.name == "nt":
        cur = str(cursor) if has_cursor else "auto"
        return f"dsh-bridge.cmd watch {sid} --from-cursor {cur} --exit-on-idle --summary --max-tools 0"
    inv = bridge_invocation()
    if has_cursor:
        return f"{inv} watch {sid} --from-cursor {cursor} --exit-on-idle --summary --max-tools 0"
    return f"{inv} watch {sid} --from-cursor --exit-on-idle --summary --max-tools 0"


EXIT_CODE_REASONS = {
    2: "max-errors/sandbox",
    3: "max-tools",
    4: "approval-required",
    5: "question-required",
    6: "turn-error",
    7: "aborted",
    8: "idle-timeout",
}


class SummaryState:
    def __init__(
        self,
        max_errors: int = 0,
        max_tools: int = 0,
        verbose: bool = False,
        max_reply_chars: int = 0,
        sid: str = "<sid>",
        cwd: str | None = None,
        base_url: str | None = None,
        exit_on_approval: bool = True,
        pause_on_max_tools: bool = False,
        heartbeat_tools: int = 15,
        heartbeat_secs: int = 30,
        summary_heartbeat: bool = False,
        reattached_from_cursor: int | None = None,
        idle_timeout_secs: int = 0,
        whitelist: list[str] | None = None,
    ):
        self.max_errors = max_errors
        self.max_tools = max_tools
        self.verbose = verbose
        self.max_reply_chars = max_reply_chars
        self.sid = sid
        self.cwd = cwd
        self.base_url = base_url
        self.exit_on_approval = exit_on_approval
        self.pause_on_max_tools = pause_on_max_tools
        self.heartbeat_tools = heartbeat_tools
        self.heartbeat_secs = heartbeat_secs
        self.summary_heartbeat = summary_heartbeat
        self.reattached_from_cursor = reattached_from_cursor
        self.idle_timeout_secs = idle_timeout_secs
        self.whitelist = list(whitelist) if whitelist else None
        self.saw_compress_in_turn = False
        self.post_compress_reads: dict[str, int] = {}
        self.consecutive_errors = 0
        self.consecutive_soft_errors = 0
        self.tool_calls_in_turn = 0
        self.modified_files: list[str] = []
        self._file_keys: list[str] = []
        self.last_usage = None
        self.pending_message: dict | None = None
        self.step = 0
        self.cursor = None
        self.tool_counts: dict[str, int] = {}
        self.turn_tool_counts: dict[str, int] = {}
        self.last_output_time = time.monotonic()
        self.tools_since_output = 0
        self.last_heartbeat_time = None
        self.heartbeat_interval = self.heartbeat_secs
        self.idle_since = self.last_output_time
        self._hb_sig = None
        self._batch_open = False
        self._batch_pending = 0
        self._batch_had_error = False
        self._batch_had_soft = False
        self._batch_step_id = None
        self._cancel_sent = False

    def _warn(self, message: str) -> None:
        print(f"⚠️ [早退告警] {message}", flush=True)
        self.note_output()

    def _resume_hint(self) -> str:
        return f"续接：{resume_watch_command(self.sid, self.cursor)}"

    def _warn_max_tools(self, message: str) -> None:
        dist = format_tool_dist(self.turn_tool_counts)
        self._warn(f"{message} {dist} 已改文件数: {len(self.modified_files)} {self._resume_hint()}")

    def note_output(self) -> None:
        self.last_output_time = time.monotonic()
        self.tools_since_output = 0
        self.heartbeat_interval = self.heartbeat_secs
        self.idle_since = self.last_output_time

    def note_cursor(self, value) -> None:
        if isinstance(value, int):
            self.cursor = value
            return
        if isinstance(value, str) and value.strip().lstrip("-").isdigit():
            self.cursor = int(value.strip())

    def _out(self, text: str) -> None:
        print(text, flush=True)
        self.note_output()

    def _heartbeat_sig(self):
        total = sum(self.tool_counts.values())
        dist = tuple(sorted(self.tool_counts.items()))
        return (self.step, total, dist, self.cursor)

    def maybe_heartbeat(self) -> int | None:
        now = time.monotonic()
        total_now = sum(self.tool_counts.values())
        if self.idle_timeout_secs > 0:
            idle_base = self.idle_since if self.idle_since is not None else now
            idle_now = int(now - idle_base)
            if idle_now < 0:
                idle_now = 0
            if idle_now >= self.idle_timeout_secs:
                cursor_now = self.cursor if self.cursor is not None else "?"
                self._warn(
                    f"已连续静止 {idle_now}s（达到 --idle-timeout-secs {self.idle_timeout_secs}s） "
                    f"step={self.step} tools={total_now} cursor={cursor_now} {self._resume_hint()}"
                )
                return 8
        if not self.summary_heartbeat:
            return None
        if self.heartbeat_tools <= 0 and self.heartbeat_secs <= 0:
            return None
        sig = self._heartbeat_sig()
        total = sig[1]
        dist = format_tool_dist(self.tool_counts).replace("工具分布: ", "", 1)
        cursor = self.cursor if self.cursor is not None else "?"
        changed = sig != self._hb_sig
        if self.last_heartbeat_time is None:
            due_time = self.heartbeat_secs > 0 and (now - self.last_output_time) >= self.heartbeat_secs
        else:
            due_time = self.heartbeat_interval > 0 and (now - self.last_heartbeat_time) >= self.heartbeat_interval
        due_tools = self.heartbeat_tools > 0 and self.tools_since_output >= self.heartbeat_tools
        if changed:
            if not (due_tools or due_time):
                return None
            self.heartbeat_interval = self.heartbeat_secs
            self.idle_since = now
            self._hb_sig = sig
            self.last_heartbeat_time = now
            self.tools_since_output = 0
            print(f"⏱️ [进度] step={self.step} tools={total} ({dist}) cursor={cursor}", flush=True)
            return None
        if self.heartbeat_interval <= 0 or self.last_heartbeat_time is None:
            return None
        if (now - self.last_heartbeat_time) < self.heartbeat_interval:
            return None
        idle_base = self.idle_since if self.idle_since is not None else now
        idle = int(now - idle_base)
        if idle < 0:
            idle = 0
        self._hb_sig = sig
        self.last_heartbeat_time = now
        cap = max(120, self.heartbeat_secs)
        self.heartbeat_interval = min(self.heartbeat_interval * 2, cap)
        suffix = "（长思考预警：建议核查是否过度推演或改用 effort=low）" if idle >= 300 else ""
        print(f"⏱️ [等待模型] idle={idle}s step={self.step} tools={total} cursor={cursor}{suffix}", flush=True)
        return None

    def reset_turn(self) -> None:
        self.tool_calls_in_turn = 0
        self.saw_compress_in_turn = False
        self.post_compress_reads = {}
        self.consecutive_errors = 0
        self.consecutive_soft_errors = 0
        self._batch_had_soft = False
        self.turn_tool_counts = {}
        self.modified_files = []
        self._file_keys = []
        self.last_usage = None
        self._batch_open = False
        self._batch_pending = 0
        self._batch_had_error = False
        self._batch_step_id = None

    def _in_whitelist(self, norm: str) -> bool:
        if not self.whitelist:
            return True
        cwd = self.cwd or os.getcwd()
        abs_norm = os.path.abspath(os.path.join(cwd, norm.replace("/", os.sep)))
        fold = (lambda s: s.lower()) if os.name == "nt" else (lambda s: s)
        cmp_norm = fold(abs_norm.replace("\\", "/"))
        for entry in self.whitelist:
            raw = str(entry).strip()
            if not raw:
                continue
            e = raw
            if not os.path.isabs(e):
                e = os.path.join(cwd, e)
            abs_e = os.path.abspath(e).replace("\\", "/").rstrip("/")
            cmp_e = fold(abs_e)
            if any(ch in cmp_e for ch in "*?["):
                if fnmatch.fnmatch(cmp_norm, cmp_e):
                    return True
            elif cmp_norm == cmp_e or cmp_norm.startswith(cmp_e + "/"):
                return True
        return False

    def _note_post_compress_read(self, raw_path: str) -> None:
        norm = normalize_modified_path(raw_path, self.cwd)
        if not norm:
            return
        key = norm.lower() if os.name == "nt" else norm
        count = self.post_compress_reads.get(key, 0) + 1
        self.post_compress_reads[key] = count
        if count == 3:
            self._out(f"⚠️ [重复读取] 压缩后已重复读取 {norm} 3 次，建议收窄上下文")

    def remember_modified(self, path: str) -> str | None:
        norm = normalize_modified_path(path, self.cwd)
        if not norm:
            return None
        key = norm.lower() if os.name == "nt" else norm
        for idx, existing in enumerate(self._file_keys):
            existing_disp = self.modified_files[idx]
            if paths_are_alias(key, existing) or paths_are_alias(norm, existing_disp):
                if len(norm) < len(existing_disp):
                    self._file_keys[idx] = key
                    self.modified_files[idx] = norm
                return None
        self._file_keys.append(key)
        self.modified_files.append(norm)
        if not self._in_whitelist(norm):
            print(f"⚠️ [白名单越界] 修改了白名单外文件: {norm}", flush=True)
        return norm

    def _open_batch(self, ev: dict) -> None:
        step_id = ev.get("step")
        if step_id is None:
            step_id = ev.get("stepId")
        if self._batch_open and self._batch_pending > 0 and (not isinstance(step_id, int) or step_id == self._batch_step_id):
            self._batch_pending += 1
            return
        if isinstance(step_id, int):
            self.step = step_id
            self._batch_step_id = step_id
        else:
            self.step += 1
            self._batch_step_id = None
        self._batch_open = True
        self._batch_had_error = False
        self._batch_had_soft = False
        self._batch_pending = 1

    def observe_tool_call(self, ev: dict, count_guard: bool) -> int | None:
        if not count_guard:
            return None
        name = str(ev.get("name") or "?")
        lname = name.lower()
        if lname == "compress":
            self.saw_compress_in_turn = True
        elif self.saw_compress_in_turn and lname in READ_TOOL_NAMES:
            for rp in extract_read_paths(name, ev.get("arguments")):
                self._note_post_compress_read(rp)
        self.tool_calls_in_turn += 1
        self.tool_counts[name] = self.tool_counts.get(name, 0) + 1
        self.turn_tool_counts[name] = self.turn_tool_counts.get(name, 0) + 1
        self.tools_since_output += 1
        self._open_batch(ev)
        if self.max_tools > 0 and self.tool_calls_in_turn > self.max_tools:
            self._warn_max_tools(
                f"单轮工具调用次数已达 {self.tool_calls_in_turn} 次（超过 --max-tools {self.max_tools}），"
                "可能陷入循环或范围失控；请立即用 --steer 介入或收紧任务边界。"
            )
            self._cancel_for_max_tools()
            return 3
        return None

    def observe_tool_result(self, ev: dict, count_guard: bool) -> int | None:
        err = ev.get("error")
        out = ev.get("output") or ""
        err_text = err if isinstance(err, str) else (json.dumps(err, ensure_ascii=False) if err else "")
        combined = err_text
        if isinstance(out, str) and out:
            combined += ("\n" if combined else "") + out
        sandbox_failed = "SANDBOX_PREPARATION_FAILED" in combined
        is_soft = "FS_AMBIGUOUS_EDIT" in combined and not sandbox_failed
        is_error = (bool(err) or sandbox_failed) and not is_soft
        if not count_guard:
            return None
        if sandbox_failed:
            self._warn(
                "检测到 SANDBOX_PREPARATION_FAILED（沙盒准备失败），本轮已立即早退。"
                "请通知 Antigravity 用 --steer 介入，或检查沙箱/权限配置后重试。"
            )
            return 2
        if not self._batch_open or self._batch_pending <= 0:
            self.step += 1
            self._batch_open = True
            self._batch_pending = 1
            self._batch_had_error = False
            self._batch_had_soft = False
        if is_soft:
            self._batch_had_soft = True
        elif is_error:
            self._batch_had_error = True
        self._batch_pending = max(0, self._batch_pending - 1)
        if self._batch_pending > 0:
            return None
        had_error = self._batch_had_error
        had_soft = self._batch_had_soft
        self._batch_open = False
        self._batch_had_error = False
        self._batch_had_soft = False
        if had_error:
            self.consecutive_errors += 1
            if self.max_errors > 0 and self.consecutive_errors >= self.max_errors:
                self._warn(
                    f"已连续 {self.consecutive_errors} 个出错步骤（达到 --max-errors {self.max_errors}），"
                    "本轮已早退。请先用 state 确认是否已自愈，确认卡住再用 --steer 介入纠偏。 "
                    + self._resume_hint()
                )
                return 2
        elif had_soft:
            self.consecutive_soft_errors += 1
            self._out(
                f"ℹ️ [可自愈重试] 局部编辑未唯一匹配 (FS_AMBIGUOUS_EDIT)，不计入 --max-errors（连续软错误 {self.consecutive_soft_errors} 次）"
            )
            limit = max(self.max_errors * 2, 4)
            if self.max_errors > 0 and self.consecutive_soft_errors >= limit:
                self._warn(
                    f"连续软错误已达 {self.consecutive_soft_errors} 次（阈值 {limit}），本轮已早退。"
                    "请先用 state 确认是否已自愈，确认卡住再用 --steer 介入纠偏。 "
                    + self._resume_hint()
                )
                return 2
        else:
            self.consecutive_errors = 0
            self.consecutive_soft_errors = 0
        return None

    def observe_approval(self, ev: dict, count_guard: bool) -> int | None:
        if count_guard and self.exit_on_approval:
            return 4
        return None

    def _cancel_for_max_tools(self) -> None:
        if not self.pause_on_max_tools or not self.base_url or self._cancel_sent:
            return
        self._cancel_sent = True
        path = f"/sessions/{urllib.parse.quote(self.sid, safe='')}/cancel"
        try:
            api_request(self.base_url, "POST", path, {})
            self._out("⏸️ 已请求中止后端 turn（--pause-on-max-tools）")
        except BridgeError as e:
            first = str(e).splitlines()[0] if str(e) else "未知错误"
            self._out(f"⚠️ --pause-on-max-tools 取消失败: {first}")

    def flush_intermediate(self) -> None:
        if self.pending_message is None:
            return
        msg = self.pending_message
        self.pending_message = None
        text = msg.get("text") or ""
        first = text.splitlines()[0] if text else ""
        if len(first) > 200:
            first = first[:199] + "…"
        self._out(f"[#{msg.get('seq')} DSH·中间消息] {first}")

    def flush_final(self) -> None:
        if self.pending_message is None:
            return
        msg = self.pending_message
        self.pending_message = None
        text = msg.get("text") or ""
        self._out(f"[#{msg.get('seq')} DSH] {truncate_reply(text, self.max_reply_chars)}")

    def handle_event(self, ev: dict, count_guard: bool = True) -> int | None:
        t = ev.get("type", "?")
        seq = ev.get("seq", "?")
        self.note_cursor(seq)

        if t == "turn/start":
            self.flush_final()
            self.reset_turn()
            self._out(f"── Turn {ev.get('turn')} 开始 ──")
            return None

        if t == "assistant/message":
            text = (ev.get("text") or "").strip()
            if ev.get("usage"):
                self.last_usage = ev.get("usage")
            if self.verbose:
                if text:
                    self._out(f"[#{seq} DSH] {text}")
                reasoning = (ev.get("reasoning") or "").strip()
                if reasoning:
                    self._out(f"[#{seq} 思考] {reasoning[:400]}{'…' if len(reasoning) > 400 else ''}")
                return None
            if text:
                if self.pending_message is not None:
                    self.flush_final()
                self.pending_message = {"seq": seq, "text": text}
            return None

        if ("question" in t or t.startswith("approval/")) and t != "tool/call":
            self.flush_final()

        if t == "tool/call":
            self.flush_intermediate()
            name = ev.get("name") or ""
            if name == "compress":
                self._out(f"🗜️ [上下文压缩] seq=#{seq}")
            if self.verbose:
                args_str = ev.get("arguments")
                if not isinstance(args_str, str):
                    args_str = json.dumps(args_str, ensure_ascii=False)
                if len(args_str) > 300:
                    args_str = args_str[:300] + "…"
                self._out(f"[#{seq} 工具调用] {name} {args_str}")
            is_ptc = name.lower() in RUN_CODE_TOOL_NAMES
            for p in extract_modified_paths(name, ev.get("arguments")):
                shown = self.remember_modified(p)
                if shown:
                    label = "修改文件·PTC推断" if is_ptc else "修改文件"
                    self._out(f"📝 [{label}] {shown}")
            code = self.observe_tool_call(ev, count_guard)
            if code is None:
                code = self.maybe_heartbeat()
            return code

        if t == "tool/result":
            err = ev.get("error")
            out = ev.get("output") or ""
            err_text = ""
            if err:
                err_text = err if isinstance(err, str) else json.dumps(err, ensure_ascii=False)
            combined = err_text
            if isinstance(out, str) and out:
                combined += ("\n" if combined else "") + out
            sandbox_failed = "SANDBOX_PREPARATION_FAILED" in combined
            if err or sandbox_failed:
                detail = (err_text or combined or "").strip()
                if len(detail) > 600:
                    detail = detail[:600] + "…"
                self._out(f"❌ [#{seq} 工具报错] {ev.get('name') or ''} {detail}")
            elif self.verbose:
                self._out(f"[#{seq} 工具结果] ✅ {str(out)[:300]}")
            code = self.observe_tool_result(ev, count_guard)
            if code is None:
                code = self.maybe_heartbeat()
            return code

        if t == "approval/asked":
            self._out(format_approval_line(ev))
            return self.observe_approval(ev, count_guard)

        if t == "approval/decided":
            if self.verbose:
                self._out(f"✔ [#{seq} 审批结果] id={ev.get('id')} outcome={ev.get('outcome')}")
            return None

        if t == "turn/end":
            self.flush_final()
            reason = ev.get("reason")
            if isinstance(reason, dict):
                kind = reason.get("kind") or "?"
                extra = {k: v for k, v in reason.items() if k != "kind"}
                detail = f" {json.dumps(extra, ensure_ascii=False)}" if extra else ""
            else:
                kind, detail = str(reason or "?"), ""
            self._out(f"── Turn {ev.get('turn')} 结束 ({kind}){detail} ──")
            usage = ev.get("usage") or self.last_usage
            if usage:
                self._out(f"📊 Token 统计: {format_usage(usage)}")
            if self.modified_files:
                if isinstance(self.reattached_from_cursor, int) and self.reattached_from_cursor >= 0:
                    title = f"📝 断点后修改文件 ({len(self.modified_files)}, cursor>{self.reattached_from_cursor}):"
                else:
                    title = f"📝 本轮修改文件 ({len(self.modified_files)}):"
                self._out(title)
                for p in self.modified_files:
                    self._out(f"   - {p}")
            return None

        if self.verbose:
            line = format_event_line(ev, verbose=True)
            if line:
                self._out(line)
        return self.maybe_heartbeat()


# ---------------------------------------------------------------------------
# 事件渲染
# ---------------------------------------------------------------------------

def format_event_line(ev: dict, verbose: bool = False) -> str | None:
    t = ev.get("type", "?")
    seq = ev.get("seq", "?")
    if t == "user/message":
        src = ev.get("source") or "user"
        if src != "user" and not verbose:
            return None
        txt = (ev.get("text") or "").strip()
        if not txt and not verbose:
            return None
        preview = txt if verbose or len(txt) <= 500 else txt[:500] + "…"
        return f"[#{seq} {src}] {preview}"
    if t == "assistant/message":
        parts = []
        r = (ev.get("reasoning") or "").strip()
        if verbose and r:
            parts.append(f"[#{seq} 思考] {r[:400]}{'…' if len(r) > 400 else ''}")
        txt = (ev.get("text") or "").strip()
        if txt:
            parts.append(f"[#{seq} DSH] {txt}")
        return "\n".join(parts) if parts else None
    if t == "tool/call":
        if ev.get("name") == "ask_user_question" and ev.get("questions"):
            return render_question(ev.get("questions"), ev.get("callId"))
        args_str = ev.get("arguments")
        if not isinstance(args_str, str):
            args_str = json.dumps(args_str, ensure_ascii=False)
        lim = 500 if verbose else 180
        if len(args_str) > lim:
            args_str = args_str[:lim] + "…"
        return f"[#{seq} 工具调用] {ev.get('name')} {args_str}"
    if t == "tool/result":
        if ev.get("error"):
            return f"[#{seq} 工具报错] {ev.get('name') or ''} {ev.get('error')}"
        if verbose:
            out = (ev.get("output") or "").strip()
            return f"[#{seq} 工具结果] ✅ {out[:300]}"
        return None
    if t == "turn/start":
        return f"── Turn {ev.get('turn')} 开始 ──"
    if t == "turn/end":
        reason = ev.get("reason")
        if isinstance(reason, dict):
            kind = reason.get("kind") or "?"
            extra = {k: v for k, v in reason.items() if k != "kind"}
            detail = f" {json.dumps(extra, ensure_ascii=False)}" if extra else ""
        else:
            kind, detail = str(reason or "?"), ""
        return f"── Turn {ev.get('turn')} 结束 ({kind}){detail} ──"
    if t == "approval/asked":
        return format_approval_line(ev)
    if t == "approval/decided":
        return f"✔ [#{seq} 审批结果] id={ev.get('id')} outcome={ev.get('outcome')}"
    if t == "command/run":
        return f"[#{seq} 命令] /{ev.get('name')} {ev.get('args') or ''}".strip()
    if t == "command/done":
        return f"[#{seq} 命令完成] ({ev.get('kind')}) {ev.get('text') or ''}".strip()
    if verbose:
        return f"[#{seq} {t}] {json.dumps(ev.get('data'), ensure_ascii=False)[:200]}"
    return None


def stream_session(
    base_url: str,
    sid: str,
    exit_on_idle: bool,
    since: int,
    verbose: bool,
    as_json: bool,
    summary: bool = False,
    log_file: str | None = None,
    max_errors: int = 0,
    max_tools: int = 0,
    max_reply_chars: int = 0,
    diff_stat: bool | None = None,
    diff_scope: str = "session",
    exit_on_approval: bool = True,
    pause_on_max_tools: bool = False,
    heartbeat_tools: int = 15,
    heartbeat_secs: int = 30,
    reattached_from_cursor: int | None = None,
    idle_timeout_secs: int = 0,
    whitelist: list[str] | None = None,
) -> int:
    if diff_stat is None:
        diff_stat = summary
    token = read_token()
    qs = urllib.parse.urlencode({"exitOnIdle": "1" if exit_on_idle else "0", "since": str(since)})
    url = f"{base_url}/sessions/{urllib.parse.quote(sid, safe='')}/stream?{qs}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})

    log_handle = None
    summary_state = SummaryState(
        max_errors=max_errors,
        max_tools=max_tools,
        verbose=verbose,
        max_reply_chars=max_reply_chars,
        sid=sid,
        base_url=base_url,
        exit_on_approval=exit_on_approval,
        pause_on_max_tools=pause_on_max_tools,
        heartbeat_tools=heartbeat_tools,
        heartbeat_secs=heartbeat_secs,
        summary_heartbeat=bool(summary),
        reattached_from_cursor=reattached_from_cursor,
        idle_timeout_secs=idle_timeout_secs,
        whitelist=whitelist,
    )
    if summary:
        log_path = build_summary_log_path(sid, log_file)
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_handle = open(log_path, "w", encoding="utf-8")
        except OSError as e:
            raise BridgeError(f"无法创建摘要日志文件 {log_path}: {e}") from None
        print(f"[摘要模式] 完整 NDJSON 日志: {log_path}", flush=True)

    tracker = None
    if diff_stat:
        tracker = DiffStatTracker(
            base_url,
            sid,
            scope=diff_scope,
            modified_provider=lambda: list(summary_state.modified_files),
        )
        tracker.start()
        if tracker.cwd:
            summary_state.cwd = tracker.cwd

    replay_cursor: int | None = None
    last_turn_kind: str | None = None

    def finish_code(code: int | None) -> int:
        if code not in (None, 0):
            return int(code)
        if last_turn_kind == "error":
            return 6
        if last_turn_kind == "aborted":
            return 7
        return 0

    def note_turn_end(ev: dict) -> None:
        nonlocal last_turn_kind
        if ev.get("type") != "turn/end":
            return
        reason = ev.get("reason")
        if isinstance(reason, dict) and isinstance(reason.get("kind"), str):
            last_turn_kind = reason.get("kind")
        elif isinstance(reason, str) and reason:
            last_turn_kind = reason

    def check_guard_non_summary(ev: dict, count_guard: bool = True) -> int | None:
        t = ev.get("type", "")
        summary_state.note_cursor(ev.get("seq"))
        if t == "turn/start":
            summary_state.reset_turn()
            return None
        if t == "tool/call":
            if ev.get("name") == "compress":
                summary_state._out(f"🗜️ [上下文压缩] seq=#{ev.get('seq', '?')}")
            code = summary_state.observe_tool_call(ev, count_guard)
            if code is None:
                code = summary_state.maybe_heartbeat()
            return code
        if t == "tool/result":
            code = summary_state.observe_tool_result(ev, count_guard)
            if code is None:
                code = summary_state.maybe_heartbeat()
            return code
        if t == "approval/asked":
            return summary_state.observe_approval(ev, count_guard)
        return summary_state.maybe_heartbeat()

    def handle_message(msg: dict) -> int | None:
        nonlocal replay_cursor
        mtype = msg.get("type")
        if mtype == "bridge/ping":
            return summary_state.maybe_heartbeat()
        if mtype == "bridge/ready":
            st = msg.get("state") or {}
            c = st.get("cursor")
            if isinstance(c, int):
                replay_cursor = c
            elif isinstance(c, str) and c.strip().lstrip("-").isdigit():
                replay_cursor = int(c.strip())
            elif isinstance(msg.get("cursor"), int):
                replay_cursor = msg.get("cursor")
            ready = f"[已连接桌面版实时流] session={sid} running={st.get('running')} cursor={st.get('cursor')}"
            if isinstance(reattached_from_cursor, int) and reattached_from_cursor >= 0:
                ready += f"（重挂：仅统计 cursor>{reattached_from_cursor} 之后）"
            print(ready, flush=True)
            if msg.get("mode") and msg.get("mode") != "full":
                print(f"⚠️ 桥接当前模式: {MODE_LABELS.get(msg.get('mode'), msg.get('mode'))}", flush=True)
            if msg.get("pendingInputs"):
                print(f"⚠️ 当前有待处理输入/审批: {msg['pendingInputs']}", flush=True)
            return None
        if mtype == "bridge/question":
            if summary and summary_state is not None:
                summary_state.flush_final()
            print(render_question(msg.get("questions"), msg.get("callId")), flush=True)
            return None
        if mtype == "session/event":
            ev = msg.get("event") or {}
            seq = ev.get("seq")
            is_replay = replay_cursor is not None and isinstance(seq, int) and seq <= replay_cursor
            note_turn_end(ev)
            if tracker is not None:
                et = ev.get("type")
                if et == "turn/start":
                    tracker.on_turn_start()
                elif et == "tool/call":
                    tracker.note_tool_call(ev.get("name"), ev.get("arguments"))
            if summary:
                code = summary_state.handle_event(ev, count_guard=not is_replay)
            else:
                rendered = format_event_line(ev, verbose=verbose)
                if rendered:
                    print(rendered, flush=True)
                    summary_state.note_output()
                code = check_guard_non_summary(ev, count_guard=not is_replay)
            if tracker is not None and ev.get("type") == "turn/end":
                tracker.on_turn_end(summary_state.modified_files)
            return code
        if mtype == "agent/status":
            if verbose:
                print(f"[状态变更] {msg.get('status')}", flush=True)
            return None
        if mtype == "agent/error":
            print(f"❌ [Agent 报错] {msg.get('error')}", flush=True)
            return None
        if mtype == "bridge/done":
            if summary and summary_state is not None:
                summary_state.flush_final()
            reason = msg.get("reason")
            print(f"[监听结束] reason={reason}", flush=True)
            if reason == "dispose":
                print("（DSH 侧插件正在热关闭，连接被主动断开；这是正常退出，不是故障）", flush=True)
            elif reason == "approval-required":
                print("（有待审批操作，回答或拒绝后可继续 watch）", flush=True)
                return 4
            elif reason == "question-required":
                print("（Agent 正在提问，等待用户/桌面版回答；回答后可继续 watch 或 send --steer）", flush=True)
                return 5
            return finish_code(0)
        return None

    try:
        with urllib.request.urlopen(req, timeout=3600) as resp:
            for raw_line in resp:
                line = raw_line.decode("utf-8", "replace").strip()
                if not line:
                    continue
                if log_handle is not None:
                    log_handle.write(line + "\n")
                    log_handle.flush()
                if as_json:
                    print(line, flush=True)
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                code = handle_message(msg)
                if code is not None:
                    return code
        if summary and summary_state is not None:
            summary_state.flush_final()
        return finish_code(0)
    except KeyboardInterrupt:
        return 0
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        code = None
        message = raw[:300]
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                err = parsed.get("error") or {}
                code = err.get("code")
                message = err.get("message") or message
        except (json.JSONDecodeError, ValueError):
            pass
        raise BridgeError(describe_http_error(e.code, code, message)) from None
    except urllib.error.URLError as e:
        raise BridgeError(connection_error_text(base_url, e.reason)) from None
    finally:
        if log_handle is not None:
            log_handle.close()
    return finish_code(0)


# ---------------------------------------------------------------------------
# 子命令
# ---------------------------------------------------------------------------

def cmd_status(args) -> None:
    res = api_request(args.url, "GET", "/health", timeout=10)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    mode = res.get("mode")
    allowed = res.get("allowedWorkspaces")
    last_req = res.get("lastRequestAt")

    remote_ver = str(res.get("version") or "?")
    dm = res.get("defaultModel")
    dm_label = None
    efforts = res.get("supportedEfforts")
    if isinstance(dm, dict):
        prov = dm.get("provider") or ""
        mod = dm.get("model") or ""
        if prov or mod:
            dm_label = f"{prov}/{mod}".strip("/")
            if dm.get("reasoningEffort"):
                dm_label += f" ({dm['reasoningEffort']})"
        if efforts is None and isinstance(dm.get("supportedEfforts"), list):
            efforts = dm.get("supportedEfforts")
    elif dm is not None:
        dm_label = str(dm)
    efforts_str = "/".join(str(x) for x in efforts) if isinstance(efforts, list) and efforts else (str(efforts) if efforts else None)

    if getattr(args, "compact", False):
        if isinstance(allowed, list) and allowed:
            whitelist = str(len(allowed))
        else:
            whitelist = "none"
        raw_pending = res.get("pendingInputs")
        pending_count = len(raw_pending) if isinstance(raw_pending, list) else (raw_pending or 0)
        parts = [
            "online",
            f"bridge v{remote_ver} / cli v{CLI_VERSION}",
            f"host {res.get('hostVersion') or '-'}",
            f"mode={mode or '-'}",
            f"whitelist={whitelist}",
            f"streams={res.get('activeStreams', '-')}",
            f"pending={pending_count}",
        ]
        if dm_label:
            parts.append(f"model={dm_label}")
        if efforts_str:
            parts.append(f"efforts={efforts_str}")
        print(" | ".join(parts))
        if remote_ver != "?" and remote_ver != CLI_VERSION:
            print(
                f"⚠️ 版本不一致：DSH 侧为 v{remote_ver}，Antigravity 侧 CLI 为 v{CLI_VERSION}，建议升级两端到同一版本。",
            )
        return

    print(f"DSH 桌面版桥接   在线 ({args.url}) [{res.get('plugin', 'anti-to-dsh-bridge')} v{remote_ver}]")
    print(f"本地 CLI 版本    v{CLI_VERSION}")
    if remote_ver != "?" and remote_ver.split(".")[0] != CLI_VERSION.split(".")[0]:
        print(
            f"                 ⚠️ 版本不一致：DSH 侧为 v{remote_ver}，Antigravity 侧 CLI 为 v{CLI_VERSION}，建议升级两端到同一版本。",
        )
    print(f"桌面版 PID       {res.get('pid')}")
    print(f"DSH 宿主版本     {res.get('hostVersion') or '（未上报）'}")
    if dm_label:
        print(f"默认模型         {dm_label}")
    if efforts_str:
        print(f"支持思考档位     {efforts_str}")

    if mode:
        label = MODE_LABELS.get(str(mode), str(mode))
        print(f"闸门模式         {label}")
        if mode == "paused":
            print("                 ⛔ 已熔断：除 GET /health 外，所有桥接路由都会返回 HTTP 423 (bridge/paused)。")
            print("                 需要写入请让用户在 DSH 会话里执行 /anti resume。")
        elif mode == "readonly":
            print("                 🔒 只读：查询与事件流可用，新建/发指令/纠偏/命令/改名/中止都会被 403 (bridge/read-only) 拒绝。")
            print("                 需要写入请让用户在 DSH 会话里执行 /anti full。")
        else:
            print("                 ✅ 写入通道开放。")
    else:
        print("闸门模式         （未上报 —— DSH 侧可能是旧版插件，缺少三态闸门；建议升级到 anti-to-dsh-bridge v3.1.0）")

    if isinstance(allowed, list) and allowed:
        print(f"工作区白名单     {len(allowed)} 条（白名单外的会话一律 403 bridge/workspace-denied）")
        for root in allowed:
            print(f"                 · {root}")
    elif isinstance(allowed, list):
        print("工作区白名单     未限制（allowedWorkspaces 为空，所有会话可见可写）")
    else:
        print("工作区白名单     （未上报）")

    print(f"最近一次请求     {last_req or '（本次启动后暂无）'}")
    print(f"可见会话数       {res.get('sessionsCount')}")
    print(f"已连接事件流     {res.get('activeStreams', '-')}")
    caps = res.get("capabilities") or {}
    if caps:
        print("可用能力:")
        for k, v in caps.items():
            if k == "modes":
                continue
            mark = "✅" if v is True else "❌"
            print(f"                 {mark} {k}")
        if caps.get("modes"):
            print(f"                 · modes: {', '.join(str(x) for x in caps['modes'])}")
    else:
        print("可用能力         -")
    if res.get("auditLog"):
        print(f"审计日志         {res.get('auditLog')}")
    if res.get("pendingInputs"):
        print(f"待处理审批/提问  {res['pendingInputs']}")


def cmd_sessions(args) -> None:
    params = {}
    if args.cwd:
        params["cwd"] = os.path.abspath(args.cwd)
    if args.all:
        params["all"] = "1"
    qs = ("?" + urllib.parse.urlencode(params)) if params else ""
    res = api_request(args.url, "GET", f"/sessions{qs}")
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    items = res.get("items") or []
    if not items:
        print("（暂无匹配会话）")
        allowed = res.get("allowedWorkspaces")
        if isinstance(allowed, list) and allowed:
            print("提示：当前工作区白名单已生效，白名单外的会话不会出现在这里：")
            for root in allowed:
                print(f"  · {root}")
        return
    print(f"{'SESSION ID':<46} {'状态':<6} {'标题':<24} 工作目录")
    for it in items:
        sid = it.get("sessionId", "?")
        st = "运行中" if it.get("running") else ("空白" if it.get("blank") else "空闲")
        title = extract_title(it).replace("\n", " ")[:22]
        cwd = it.get("cwd") or "-"
        print(f"{sid:<46} {st:<6} {title:<24} {cwd}")


def _extract_supported_efforts(payload) -> list[str]:
    found: list[str] = []

    def collect(obj) -> None:
        if isinstance(obj, dict):
            for key in ("supportedEfforts", "supported_efforts", "supportedReasoningEfforts"):
                val = obj.get(key)
                if isinstance(val, list):
                    for x in val:
                        if isinstance(x, str) and x not in found:
                            found.append(x)
            for key in ("error", "data", "details", "detail", "payload", "cause"):
                if key in obj:
                    collect(obj[key])
        elif isinstance(obj, list):
            for x in obj:
                collect(x)

    collect(payload)
    return found


def _pick_fallback_effort(current: str, supported: list[str]) -> str | None:
    if current not in EFFORT_CHOICES:
        return None
    cur_idx = EFFORT_CHOICES.index(current)
    valid = [s for s in supported if s in EFFORT_CHOICES]
    lower = [s for s in valid if EFFORT_CHOICES.index(s) < cur_idx]
    if lower:
        return max(lower, key=lambda s: EFFORT_CHOICES.index(s))
    higher = [s for s in valid if EFFORT_CHOICES.index(s) > cur_idx]
    if higher:
        return min(higher, key=lambda s: EFFORT_CHOICES.index(s))
    return None


def apply_effort_with_fallback(base_url: str, sid: str, effort: str, *, return_response: bool = False):
    path = f"/sessions/{urllib.parse.quote(sid, safe='')}/model"
    cached = _HEALTH_EFFORTS.get(base_url)
    if cached and effort not in cached:
        fallback = _pick_fallback_effort(effort, cached)
        if fallback and fallback != effort:
            print(f"⚠️ 模型不支持 effort={effort}，已自动降级为 {fallback}", flush=True)
            effort = fallback
    try:
        model_res = api_request(base_url, "POST", path, {"reasoningEffort": effort})
        return (effort, model_res) if return_response else effort
    except BridgeError as e:
        msg = str(e)
        code = getattr(e, "code", None)
        unsupported = (
            "UNSUPPORTED_REASONING_EFFORT" in msg
            or code == "bridge/unsupported-effort"
            or "bridge/unsupported-effort" in msg
        )
        if not unsupported:
            raise
        supported = _extract_supported_efforts(getattr(e, "payload", None))
        if supported:
            fallback = _pick_fallback_effort(effort, supported)
        else:
            fallback = {"medium": "low", "max": "high"}.get(effort)
        if fallback is None or fallback == effort:
            raise
        print(f"⚠️ 模型不支持 effort={effort}，已自动降级为 {fallback}", flush=True)
        model_res = api_request(base_url, "POST", path, {"reasoningEffort": fallback})
        return (fallback, model_res) if return_response else fallback


def delete_input_file(path: str | None) -> None:
    if not path:
        return
    try:
        Path(path).expanduser().unlink()
    except OSError as e:
        print(f"⚠️ 已发送，但删除输入文件失败 {path}: {e}", file=sys.stderr)


def permission_applied_text(res: dict) -> str | None:
    perm = res.get("permission") if isinstance(res, dict) else None
    if not isinstance(perm, dict):
        return None
    outcome = perm.get("outcome")
    if not isinstance(outcome, dict):
        return None
    result = outcome.get("result")
    if not isinstance(result, dict):
        return None
    text = result.get("text")
    if not isinstance(text, str):
        return None
    text = text.strip()
    return text or None


def cmd_new(args) -> None:
    body: dict = {"cwd": os.path.abspath(args.cwd or os.getcwd())}
    if args.preset:
        body["agentPreset"] = args.preset
    if args.title:
        body["title"] = args.title
    if args.permission:
        body["permission"] = args.permission
    res = api_request(args.url, "POST", "/sessions", body)
    sid = res.get("sessionId")
    if args.effort and sid:
        _, model_res = apply_effort_with_fallback(args.url, sid, args.effort, return_response=True)
        if isinstance(model_res, dict):
            res["model"] = model_res
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    print(f"sessionId: {sid}")
    print(f"workspaceId: {res.get('workspaceId')}")
    print(f"cwd: {res.get('cwd')}")
    if getattr(args, "preset", None):
        print(f"presetRequested: {args.preset}")
    if res.get("agentPreset"):
        print(f"presetApplied(host): {res.get('agentPreset')}")
    model_info = (res.get("model") or {}).get("selected") if isinstance(res.get("model"), dict) else None
    if isinstance(model_info, dict):
        prov = model_info.get("provider") or "?"
        mod = model_info.get("model") or "?"
        eff = model_info.get("reasoningEffort")
        eff_str = f" (effort={eff})" if eff is not None else ""
        print(f"model: {prov}/{mod}{eff_str}")
    if getattr(args, "permission", None):
        print(f"permissionRequested: {args.permission}")
    applied = permission_applied_text(res)
    if applied:
        print(f"permissionApplied: {applied}")
    note = res.get("permissionNote")
    if note:
        print(f"（注：{str(note).strip()}）")
    elif str(getattr(args, "permission", None) or "") == "read-only" and "unrestricted" in str(res.get("agentPreset") or ""):
        print("（注：unrestricted-child-* 为宿主内部预设名；实际只读门禁由 permissionRequested 控制）")


def listen_kwargs(args) -> dict:
    return {
        "exit_on_approval": bool(getattr(args, "exit_on_approval", True)),
        "pause_on_max_tools": bool(getattr(args, "pause_on_max_tools", False)),
        "heartbeat_tools": int(getattr(args, "heartbeat_tools", 15)),
        "heartbeat_secs": int(getattr(args, "heartbeat_secs", 30)),
        "diff_scope": getattr(args, "diff_scope", "session") or "session",
        "idle_timeout_secs": int(getattr(args, "idle_timeout_secs", 0) or 0),
        "whitelist": getattr(args, "whitelist", None),
    }


def cmd_send(args) -> int:
    file_path = getattr(args, "file", None)
    raw_text = read_text_arg(args.text, file_path)
    if not raw_text.strip():
        raise BridgeError("发送文本不能为空")
    tag = args.tag
    if tag is None:
        tag = "steer" if args.steer else "dispatch"
    text = apply_tag(raw_text, tag)
    mode = "steer" if args.steer else "queue"
    if args.effort:
        apply_effort_with_fallback(args.url, args.sid, args.effort)
    prompt_body: dict = {"text": text, "mode": mode}
    if args.queue:
        prompt_body["allowBusy"] = True
    res = api_request(
        args.url,
        "POST",
        f"/sessions/{urllib.parse.quote(args.sid, safe='')}/prompt",
        prompt_body,
    )
    if getattr(args, "delete_file", False) and file_path:
        delete_input_file(file_path)
    watch = bool(args.watch or getattr(args, "exit_on_idle", False))
    if args.json and not watch:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if not args.json:
        print(f"已发送到桌面版会话 {args.sid} (mode={mode}, requestId={res.get('requestId')})", flush=True)
    if watch:
        since = int(res.get("beforeCursor", -1))
        return stream_session(
            args.url,
            args.sid,
            exit_on_idle=True,
            since=since,
            verbose=args.verbose,
            as_json=args.json,
            summary=args.summary,
            log_file=args.log_file,
            max_errors=args.max_errors,
            max_tools=args.max_tools,
            max_reply_chars=getattr(args, "max_reply_chars", 0),
            diff_stat=getattr(args, "diff_stat", None),
            **listen_kwargs(args),
        )
    return 0


def cmd_run(args) -> int:
    file_path = getattr(args, "file", None)
    raw_text = read_text_arg(args.text, file_path)
    if not raw_text.strip():
        raise BridgeError("任务文本不能为空")
    sid = args.sid
    if not sid:
        create_body: dict = {"cwd": os.path.abspath(args.cwd or os.getcwd())}
        if args.preset:
            create_body["agentPreset"] = args.preset
        if args.title:
            create_body["title"] = args.title
        if args.permission:
            create_body["permission"] = args.permission
        created = api_request(args.url, "POST", "/sessions", create_body)
        sid = created["sessionId"]
        if args.effort:
            apply_effort_with_fallback(args.url, sid, args.effort)
        if args.json:
            print(json.dumps({"type": "bridge/session", **created}, ensure_ascii=False), flush=True)
        else:
            print(f"[桌面版已新建会话] sessionId={sid} cwd={created.get('cwd')}", flush=True)
    else:
        if args.permission:
            api_request(
                args.url,
                "POST",
                f"/sessions/{urllib.parse.quote(sid, safe='')}/command",
                {"line": f"/permission {args.permission}"},
            )
        if args.effort:
            apply_effort_with_fallback(args.url, sid, args.effort)

    tag = args.tag if args.tag is not None else ("steer" if args.steer else "dispatch")
    text = apply_tag(raw_text, tag)
    mode = "steer" if args.steer else "queue"
    prompt_body: dict = {"text": text, "mode": mode}
    if getattr(args, "queue", False):
        prompt_body["allowBusy"] = True
    sent = api_request(
        args.url,
        "POST",
        f"/sessions/{urllib.parse.quote(sid, safe='')}/prompt",
        prompt_body,
    )
    if getattr(args, "delete_file", False) and file_path:
        delete_input_file(file_path)
    since = int(sent.get("beforeCursor", -1))
    return stream_session(
        args.url,
        sid,
        exit_on_idle=True,
        since=since,
        verbose=args.verbose,
        as_json=args.json,
        summary=args.summary,
        log_file=args.log_file,
        max_errors=args.max_errors,
        max_tools=args.max_tools,
        max_reply_chars=getattr(args, "max_reply_chars", 0),
        diff_stat=getattr(args, "diff_stat", None),
        **listen_kwargs(args),
    )


def cmd_watch(args) -> int:
    since = args.since
    fc = getattr(args, "from_cursor", None)
    used_from_cursor = fc not in (None, False)
    if used_from_cursor and not (isinstance(fc, str) and fc.isdigit()):
        res = api_request(args.url, "GET", f"/sessions/{urllib.parse.quote(args.sid, safe='')}/state")
        st = res.get("state") if isinstance(res, dict) and isinstance(res.get("state"), dict) else (res if isinstance(res, dict) else {})
        cursor = st.get("cursor")
        if cursor is None and isinstance(res, dict):
            cursor = res.get("cursor")
        try:
            since = int(cursor)
        except (TypeError, ValueError):
            since = -1
        if args.exit_on_idle and st.get("running") is False and not st.get("queue"):
            pending = st.get("pendingInput") or (res.get("pendingInputs") if isinstance(res, dict) else None)
            if args.json:
                print(json.dumps({"type": "bridge/done", "sessionId": args.sid, "reason": "idle", "cursor": since}, ensure_ascii=False), flush=True)
            else:
                print(f"[会话已处于空闲状态] session={args.sid} cursor={since}", flush=True)
                if pending:
                    print(f"⚠️ 当前有待处理输入/审批: {pending}", flush=True)
                print("[监听结束] reason=idle", flush=True)
            return 0
    elif used_from_cursor:
        since = int(fc)
    reattached = since if used_from_cursor and isinstance(since, int) and since >= 0 else None
    return stream_session(
        args.url,
        args.sid,
        exit_on_idle=args.exit_on_idle,
        since=since,
        verbose=args.verbose,
        as_json=args.json,
        summary=args.summary,
        log_file=args.log_file,
        max_errors=args.max_errors,
        max_tools=args.max_tools,
        max_reply_chars=getattr(args, "max_reply_chars", 0),
        diff_stat=getattr(args, "diff_stat", None),
        reattached_from_cursor=reattached,
        **listen_kwargs(args),
    )


def cmd_state(args) -> None:
    res = api_request(args.url, "GET", f"/sessions/{urllib.parse.quote(args.sid, safe='')}/state")
    print(json.dumps(res, ensure_ascii=False, indent=2))


def cmd_log(args) -> None:
    qs = urllib.parse.urlencode({"maxMessages": str(args.limit), "raw": "1" if args.json else "0"})
    res = api_request(args.url, "GET", f"/sessions/{urllib.parse.quote(args.sid, safe='')}/events?{qs}")
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    for ev in res.get("events") or []:
        line = format_event_line(ev, verbose=args.verbose)
        if line:
            print(line)


def cmd_cmd(args) -> int:
    line = " ".join(args.command_parts).strip()
    if not line.startswith("/"):
        line = "/" + line
    res = api_request(
        args.url,
        "POST",
        f"/sessions/{urllib.parse.quote(args.sid, safe='')}/command",
        {"line": line},
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    outcome = res.get("outcome") if isinstance(res, dict) else None
    result = outcome.get("result") if isinstance(outcome, dict) else None
    if isinstance(result, dict) and result.get("kind") == "error":
        return 1
    return 0


def cmd_rename(args) -> None:
    res = api_request(
        args.url,
        "POST",
        f"/sessions/{urllib.parse.quote(args.sid, safe='')}/rename",
        {"title": args.title},
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))


def cmd_cancel(args) -> None:
    res = api_request(args.url, "POST", f"/sessions/{urllib.parse.quote(args.sid, safe='')}/cancel", {})
    print(json.dumps(res, ensure_ascii=False, indent=2))


def cmd_model(args) -> None:
    if not args.effort and not (args.provider and args.model):
        raise BridgeError("model 需要至少指定 --effort，或同时指定 --provider 与 --model")
    if bool(args.provider) != bool(args.model):
        raise BridgeError("--provider 与 --model 需要同时提供")
    body: dict = {}
    if args.effort:
        body["reasoningEffort"] = args.effort
    if args.provider:
        body["provider"] = args.provider
    if args.model:
        body["model"] = args.model
    if args.save_default:
        body["saveDefault"] = True
    res = api_request(
        args.url,
        "POST",
        f"/sessions/{urllib.parse.quote(args.sid, safe='')}/model",
        body,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))


def _state_row(sid: str, payload: dict) -> tuple:
    st = payload.get("state") if isinstance(payload.get("state"), dict) else payload
    if not isinstance(st, dict):
        st = {}
    running = st.get("running")
    if running is None:
        running = payload.get("running")
    if running:
        status = "运行中"
    elif st.get("blank") or payload.get("blank"):
        status = "空白"
    else:
        status = "空闲"
    cursor = st.get("cursor")
    if cursor is None:
        cursor = payload.get("cursor", "-")
    pending = st.get("pendingInput")
    if pending is None:
        pending = st.get("pendingInputs")
    if pending is None:
        pending = payload.get("pendingInputs")
    if isinstance(pending, list):
        pending = len(pending) if pending else "-"
    if not pending:
        pending = "-"
    phase = st.get("phase")
    if phase is None:
        phase = payload.get("phase")
    phase = str(phase).strip() if phase not in (None, "") else ""
    last_event = st.get("lastEventType")
    if last_event is None:
        last_event = payload.get("lastEventType")
    last_event = str(last_event).strip() if last_event not in (None, "") else ""
    if phase and last_event and last_event != phase:
        tag = f"{phase}·{last_event}"
    else:
        tag = phase or last_event
    if tag:
        status = f"{status}({tag})"
    title = extract_title(payload if isinstance(payload, dict) else {})
    if title == "-":
        title = extract_title(st)
    title = (title or "-").replace("\n", " ")[:22]
    return sid, status, cursor, pending, title


def _print_state_table(rows: list) -> None:
    print(f"{'SESSION ID':<46} {'状态':<6} {'CURSOR':<8} {'待处理':<8} 标题")
    for sid, status, cursor, pending, title in rows:
        print(f"{sid:<46} {status:<6} {str(cursor):<8} {str(pending):<8} {title}")


def cmd_states(args) -> int:
    sids = [s for s in (getattr(args, "sids", None) or []) if s]
    body: dict = {}
    if sids:
        body["sessionIds"] = sids
    if getattr(args, "active", False):
        body["activeOnly"] = True
    res = None
    try:
        res = api_request(args.url, "POST", "/sessions/states", body or None)
    except BridgeError as e:
        if getattr(e, "status", None) != 404:
            raise
    rows = []
    if isinstance(res, dict):
        items = res.get("items") or res.get("sessions") or res.get("states") or []
        if isinstance(items, dict):
            items = [
                {"sessionId": key, **(val if isinstance(val, dict) else {})}
                for key, val in items.items()
            ]
        for it in items:
            if isinstance(it, dict):
                rows.append(_state_row(str(it.get("sessionId") or it.get("sid") or "?"), it))
    else:
        if not sids:
            listed = api_request(args.url, "GET", "/sessions")
            for it in listed.get("items") or []:
                if not isinstance(it, dict):
                    continue
                if getattr(args, "active", False) and not it.get("running"):
                    continue
                sid = it.get("sessionId")
                if sid:
                    sids.append(sid)
        for sid in sids:
            one = api_request(args.url, "GET", f"/sessions/{urllib.parse.quote(sid, safe='')}/state")
            rows.append(_state_row(sid, one if isinstance(one, dict) else {}))
    if getattr(args, "json", False):
        print(json.dumps({
            "items": [
                {"sessionId": a, "status": b, "cursor": c, "pending": d, "title": e}
                for a, b, c, d, e in rows
            ]
        }, ensure_ascii=False, indent=2))
        return 0
    _print_state_table(rows)
    return 0


def cmd_preflight(args) -> int:
    directory = os.path.abspath(getattr(args, "cwd", None) or os.getcwd())
    lines: list[tuple[str, str]] = []
    try:
        health = api_request(args.url, "GET", "/health", timeout=10)
        lines.append(("桥接", "在线"))
        lines.append(("闸门", str(health.get("mode") or "-")))
        allowed = health.get("allowedWorkspaces")
        if isinstance(allowed, list) and allowed:
            whitelist = f"{len(allowed)} 条"
        elif isinstance(allowed, list):
            whitelist = "未限制"
        else:
            whitelist = "未上报"
        lines.append(("白名单", whitelist))
    except BridgeError as e:
        lines.append(("桥接", "离线"))
        lines.append(("闸门", "-"))
        lines.append(("白名单", "-"))
        first = str(e).splitlines()[0] if str(e) else "未知错误"
        lines.append(("说明", first[:80]))
    exists = os.path.isdir(directory)
    lines.append(("目录", "存在" if exists else "不存在"))
    lines.append(("可写", "是" if exists and os.access(directory, os.W_OK) else "否"))
    git_ok = False
    has_head = False
    try:
        inside = subprocess.run(
            ["git", "-C", directory, "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        git_ok = inside.returncode == 0 and (inside.stdout or "").strip() == "true"
        if git_ok:
            head = subprocess.run(
                ["git", "-C", directory, "rev-parse", "--verify", "HEAD"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            has_head = head.returncode == 0
    except (OSError, subprocess.SubprocessError):
        git_ok = False
        has_head = False
    lines.append(("Git", "是" if git_ok else "否"))
    lines.append(("HEAD", "有" if has_head else "无"))
    if getattr(args, "json", False):
        print(json.dumps({key: value for key, value in lines}, ensure_ascii=False, indent=2))
        return 0
    print(f"{'检查项':<8} 结果")
    for key, value in lines:
        print(f"{key:<8} {value}")
    return 0


def add_supervision_args(sp: argparse.ArgumentParser) -> None:
    sp.add_argument(
        "--summary",
        action="store_true",
        help="精简摘要模式：完整 NDJSON 写入日志文件，stdout 仅输出高信噪比摘要",
    )
    sp.add_argument(
        "--log-file",
        default=None,
        help="摘要模式下覆盖完整事件流日志路径（默认位于系统 TEMP 目录：dsh-bridge-<sid>-<时间戳>.log）",
    )
    sp.add_argument(
        "--max-errors",
        type=int,
        default=0,
        help="连续 N 次工具报错或出现 SANDBOX_PREPARATION_FAILED 时早退（退出码 2；0=不限）",
    )
    sp.add_argument(
        "--max-tools",
        type=int,
        default=0,
        help="单轮工具调用超过 N 次时早退（退出码 3；0=不限）",
    )
    sp.add_argument(
        "--max-reply-chars",
        type=int,
        default=0,
        help="摘要模式下最终回复最多保留的字符数（头 72%% + 尾 28%%；0=不截断，默认 0）",
    )
    sp.add_argument(
        "--idle-timeout-secs",
        type=int,
        default=0,
        help="连续静止超过 N 秒时早退（退出码 8；0=不超时）",
    )
    sp.add_argument(
        "--whitelist",
        nargs="+",
        default=None,
        help="允许修改的路径白名单（相对 cwd 或绝对路径）；越界仅打印非阻塞告警",
    )
    sp.add_argument(
        "--diff-stat",
        dest="diff_stat",
        action="store_true",
        default=None,
        help="turn/end 时输出 git diff --stat 与新增文件（--summary 下默认开启）",
    )
    sp.add_argument(
        "--no-diff-stat",
        dest="diff_stat",
        action="store_false",
        help="关闭 diff-stat 输出",
    )
    sp.add_argument(
        "--diff-scope",
        choices=("session", "repo"),
        default="session",
        help="diff-stat 范围：session 只统计本会话写过的路径，repo 用全仓 porcelain 差值",
    )
    sp.add_argument(
        "--exit-on-approval",
        dest="exit_on_approval",
        action="store_true",
        default=True,
        help="收到 approval/asked 时以退出码 4 早退（默认开启）",
    )
    sp.add_argument(
        "--no-exit-on-approval",
        dest="exit_on_approval",
        action="store_false",
        help="审批提问时不早退，继续监听",
    )
    sp.add_argument(
        "--pause-on-max-tools",
        action="store_true",
        help="触发 --max-tools 时 POST /sessions/<sid>/cancel",
    )
    sp.add_argument(
        "--heartbeat-tools",
        type=int,
        default=15,
        help="摘要模式每累计 N 次工具调用打印一行进度（0=关闭）",
    )
    sp.add_argument(
        "--heartbeat-secs",
        type=int,
        default=30,
        help="摘要模式距上次输出超过 N 秒打印一行进度（0=关闭）",
    )
    sp.set_defaults(exit_on_approval=True)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dsh-bridge", description="连接 DSH 桌面版实时桥接插件的轻量 CLI")
    p.add_argument("--url", default=DEFAULT_URL, help=f"桥接地址（默认 {DEFAULT_URL}）")
    p.add_argument("--json", action="store_true", help="以 JSON / NDJSON 格式输出")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--url", default=argparse.SUPPRESS, help=f"桥接地址（默认 {DEFAULT_URL}）")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="以 JSON / NDJSON 格式输出")
    sub = p.add_subparsers(dest="subcmd", required=True)

    sp = sub.add_parser("status", parents=[common], help="检查桥接状态：闸门模式(full/readonly/paused)、白名单、最近请求时间")
    sp.add_argument("--compact", action="store_true", help="单行紧凑输出")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("sessions", parents=[common], help="列出桌面版可见会话（白名单生效时自动过滤）")
    sp.add_argument("--cwd", help="按工作目录筛选")
    sp.add_argument("-a", "--all", action="store_true", help="包含子代理会话")
    sp.set_defaults(func=cmd_sessions)

    sp = sub.add_parser("new", parents=[common], help="在桌面版侧边栏实时新建会话")
    sp.add_argument("-C", "--cwd", help="工作目录（默认当前目录）")
    sp.add_argument("-p", "--preset", help="Agent preset（如 standard/code/minimal）")
    sp.add_argument("--title", help="初始会话标题")
    sp.add_argument("--permission", help="权限预设（如 read-only/workspace-write）")
    sp.add_argument("--effort", choices=EFFORT_CHOICES, help="会话级思考强度（off|low|medium|high|max）")
    sp.set_defaults(func=cmd_new)

    sp = sub.add_parser("send", parents=[common], help="向会话发送指令（支持 --steer 中途无损纠偏）")
    sp.add_argument("sid", help="完整 sessionId")
    sp.add_argument("text", nargs="?", default="-", help="消息文本，传 - 或省略从 stdin 读取")
    sp.add_argument("-F", "--file", default=None, help="从文件读取消息文本（UTF-8，兼容 BOM）")
    sp.add_argument("--delete-file", action="store_true", help="POST /prompt 成功后删除 --file 指定的文件")
    sp.add_argument("--exit-on-idle", action="store_true", help="发送后监听直到本轮空闲（等价于隐含 --watch）")
    sp.add_argument("--steer", action="store_true", help="中途无损打断并转向当前 turn")
    sp.add_argument("--effort", choices=EFFORT_CHOICES, help="发送前设置本会话思考强度（off|low|medium|high|max）")
    sp.add_argument("--queue", action="store_true", help="会话运行中时强制排队（向服务端传 allowBusy: true）")
    sp.add_argument("--tag", default=None, help="消息前缀标签: dispatch|steer|review|takeover|none 或自定义文本")
    sp.add_argument("-w", "--watch", action="store_true", help="发送后实时监听事件流直到本轮空闲")
    sp.add_argument("-v", "--verbose", action="store_true", help="显示思考与工具结果详情")
    add_supervision_args(sp)
    sp.set_defaults(func=cmd_send)

    sp = sub.add_parser("run", parents=[common], help="一条龙：新建/复用桌面版会话 + 发指令 + 实时监听直到本轮完成")
    sp.add_argument("-C", "--cwd", help="工作目录（新建会话时生效，默认当前目录）")
    sp.add_argument("--sid", help="复用已有 sessionId（省略则新建）")
    sp.add_argument("-p", "--preset", help="Agent preset")
    sp.add_argument("--title", help="新建会话时的标题")
    sp.add_argument("--permission", help="权限预设（如 read-only/workspace-write）")
    sp.add_argument("-F", "--file", default=None, help="从文件读取任务文本（UTF-8，兼容 BOM）")
    sp.add_argument("--delete-file", action="store_true", help="POST /prompt 成功后删除 --file 指定的文件")
    sp.add_argument("--exit-on-idle", action="store_true", help="本轮结束后自动退出（run 默认行为，兼容保留）")
    sp.add_argument("--steer", action="store_true", help="使用 steer 模式发送")
    sp.add_argument("--effort", choices=EFFORT_CHOICES, help="会话级思考强度（off|low|medium|high|max）")
    sp.add_argument("--queue", action="store_true", help="会话运行中时强制排队（向服务端传 allowBusy: true）")
    sp.add_argument("--tag", default=None, help="消息前缀标签: dispatch|steer|review|takeover|none")
    sp.add_argument("-v", "--verbose", action="store_true", help="显示详细输出")
    add_supervision_args(sp)
    sp.add_argument("text", nargs="?", default="-", help="任务文本，传 - 或省略从 stdin 读取")
    sp.set_defaults(func=cmd_run)

    sp = sub.add_parser("watch", parents=[common], help="实时订阅桌面版会话事件流")
    sp.add_argument("sid", help="完整 sessionId")
    sp.add_argument("--exit-on-idle", action="store_true", help="本轮结束后自动退出")
    sp.add_argument("--since", type=int, default=-1, help="只显示 seq 大于该值的事件")
    sp.add_argument("--from-cursor", nargs="?", const="auto", default=None, help="Resume from the state cursor, or pass a non-negative integer")
    sp.add_argument("-v", "--verbose", action="store_true", help="显示思考与工具结果详情")
    add_supervision_args(sp)
    sp.set_defaults(func=cmd_watch)

    sp = sub.add_parser("state", parents=[common], help="查看会话当前运行状态与待审批状态")
    sp.add_argument("sid", help="完整 sessionId")
    sp.set_defaults(func=cmd_state)

    sp = sub.add_parser("states", parents=[common], help="批量查看会话状态（旧桥接无 /sessions/states 时逐个回退）")
    sp.add_argument("sids", nargs="*", help="会话 ID，省略则查询可见会话")
    sp.add_argument("--active", action="store_true", help="只看运行中的会话")
    sp.set_defaults(func=cmd_states)

    sp = sub.add_parser("preflight", parents=[common], help="检查桥接、闸门、白名单、目录与 Git")
    sp.add_argument("-C", "--cwd", help="要体检的目录（默认当前目录）")
    sp.set_defaults(func=cmd_preflight)

    sp = sub.add_parser("log", parents=[common], help="查看会话历史记录")
    sp.add_argument("sid", help="完整 sessionId")
    sp.add_argument("-n", "--limit", "--tail", dest="limit", type=int, default=30, help="最多拉取消息数（--tail 为 -n/--limit 的别名）")
    sp.add_argument("-v", "--verbose", action="store_true", help="显示思考与工具结果详情")
    sp.set_defaults(func=cmd_log)

    sp = sub.add_parser("cmd", parents=[common], help="执行 slash 命令（如 /permission read-only）")
    sp.add_argument("sid", help="完整 sessionId")
    sp.add_argument("command_parts", nargs="+", help="slash 命令及参数")
    sp.set_defaults(func=cmd_cmd)

    sp = sub.add_parser("rename", parents=[common], help="重命名桌面版侧边栏会话标题")
    sp.add_argument("sid", help="完整 sessionId")
    sp.add_argument("title", help="新标题")
    sp.set_defaults(func=cmd_rename)

    sp = sub.add_parser("model", parents=[common], help="设置会话级思考强度与模型（默认仅当前会话生效）")
    sp.add_argument("sid", help="完整 sessionId")
    sp.add_argument("--effort", choices=EFFORT_CHOICES, help="思考强度（off|low|medium|high|max）")
    sp.add_argument("--provider", help="模型 provider（与 --model 同时提供）")
    sp.add_argument("--model", help="模型名（与 --provider 同时提供）")
    sp.add_argument("--save-default", action="store_true", help="同时保存为桌面版全局默认模型配置")
    sp.set_defaults(func=cmd_model)

    sp = sub.add_parser("cancel", parents=[common], help="中止会话当前运行中的 turn")
    sp.add_argument("sid", help="完整 sessionId")
    sp.set_defaults(func=cmd_cancel)

    return p


def normalize_watch_from_cursor(argv: list[str]) -> list[str]:
    """Keep a bare --from-cursor from swallowing the next token."""
    out: list[str] = []
    seen_watch = False
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "watch" and not seen_watch:
            seen_watch = True
            out.append(tok)
            i += 1
            continue
        if seen_watch and tok == "--from-cursor":
            nxt = argv[i + 1] if i + 1 < len(argv) else None
            if nxt is not None and nxt.isdigit():
                out.extend(["--from-cursor", nxt])
                i += 2
            else:
                out.extend(["--from-cursor", "auto"])
                i += 1
            continue
        if seen_watch and tok.startswith("--from-cursor="):
            val = tok.split("=", 1)[1]
            if val.isdigit() or val == "auto":
                out.extend(["--from-cursor", val])
            else:
                out.extend(["--from-cursor", "auto"])
            i += 1
            continue
        out.append(tok)
        i += 1
    return out


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    raw = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(normalize_watch_from_cursor(raw))
    try:
        rc = int(args.func(args) or 0)
    except BridgeError as e:
        lines = str(e).splitlines() or [""]
        print(f"dsh-bridge: {lines[0]}", file=sys.stderr)
        for extra in lines[1:]:
            print(f"  {extra}", file=sys.stderr)
        rc = 1
    except KeyboardInterrupt:
        rc = 130
    if rc in EXIT_CODE_REASONS:
        print(f"[退出码] code={rc} ({EXIT_CODE_REASONS[rc]})", flush=True)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
