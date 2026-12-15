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
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DSH_HOME = Path(os.environ.get("DSH_HOME") or (Path.home() / ".dsh"))
CLI_VERSION = "3.1.1"
DEFAULT_URL = os.environ.get("DSH_BRIDGE_URL", "http://127.0.0.1:3089").rstrip("/")
TOKEN_FILE = Path(os.environ.get("DSH_BRIDGE_TOKEN_FILE") or (DSH_HOME / ".anti-to-dsh-token"))
EFFORT_CHOICES = ["off", "low", "medium", "high", "max"]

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
    pass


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
        return "\n".join(
            [
                f"DSH 侧没有这个路由（HTTP 404 · {code or 'not-found'}）。",
                f"DSH 侧原始说明：{message or '（无）'}",
                "常见原因：DSH 侧装的是旧版插件（缺少该能力）。请在插件管理里把 anti-to-dsh-bridge 升级到 v3.1.0 后重载。",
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
    tok = TOKEN_FILE.read_text(encoding="utf-8").strip()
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
            return json.loads(resp.read().decode("utf-8"))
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
    except TimeoutError:
        raise BridgeError(f"请求 DSH 桥接超时（{base_url}{path}，{timeout}s）。若 DSH 正在长时间思考，可加大超时或改用 watch 监听。") from None


def read_text_arg(value: str | None) -> str:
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


def extract_modified_paths(tool_name: str | None, arguments) -> list[str]:
    name = (tool_name or "").lower()
    if name not in ("write", "edit", "apply_patch", "write_file", "edit_file", "create_file"):
        return []
    parsed = parse_json_maybe(arguments)
    paths: list[str] = []
    if name in ("write", "edit", "write_file", "edit_file", "create_file"):
        if isinstance(parsed, dict):
            for key in ("path", "file_path", "filePath", "file", "filename", "target_file", "targetFile", "target"):
                val = parsed.get(key)
                if isinstance(val, str) and val.strip():
                    paths.append(val.strip())
                    break
        elif isinstance(parsed, str) and parsed.strip() and "\n" not in parsed and len(parsed) < 512:
            paths.append(parsed.strip())
        return paths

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
    for m in re.finditer(r"^\*\*\*\s+(?:Add|Update|Delete)\s+File:\s*(.+?)\s*$", patch_text, re.M):
        paths.append(m.group(1).strip())
    for m in re.finditer(r"^\*\*\*\s+Move\s+to:\s*(.+?)\s*$", patch_text, re.M):
        paths.append(m.group(1).strip())
    for m in re.finditer(r"^\+\+\+\s+(?:b/)?(.+?)\s*$", patch_text, re.M):
        p = m.group(1).strip()
        if p and p != "/dev/null":
            paths.append(p)
    unique: list[str] = []
    for p in paths:
        if p not in unique:
            unique.append(p)
    return unique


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


class SummaryState:
    def __init__(self, max_errors: int = 0, max_tools: int = 0, verbose: bool = False):
        self.max_errors = max_errors
        self.max_tools = max_tools
        self.verbose = verbose
        self.consecutive_errors = 0
        self.tool_calls_in_turn = 0
        self.modified_files: list[str] = []
        self.last_usage = None

    def _warn(self, message: str) -> None:
        print(f"⚠️ [早退告警] {message}", flush=True)

    def handle_event(self, ev: dict) -> int | None:
        t = ev.get("type", "?")
        seq = ev.get("seq", "?")

        if t == "turn/start":
            self.tool_calls_in_turn = 0
            self.consecutive_errors = 0
            self.modified_files = []
            self.last_usage = None
            print(f"── Turn {ev.get('turn')} 开始 ──", flush=True)
            return None

        if t == "assistant/message":
            text = (ev.get("text") or "").strip()
            if ev.get("usage"):
                self.last_usage = ev.get("usage")
            if text:
                print(f"[#{seq} DSH] {text}", flush=True)
            if self.verbose:
                reasoning = (ev.get("reasoning") or "").strip()
                if reasoning:
                    print(f"[#{seq} 思考] {reasoning[:400]}{'…' if len(reasoning) > 400 else ''}", flush=True)
            return None

        if t == "tool/call":
            name = ev.get("name") or ""
            self.tool_calls_in_turn += 1
            if self.verbose:
                args_str = ev.get("arguments")
                if not isinstance(args_str, str):
                    args_str = json.dumps(args_str, ensure_ascii=False)
                if len(args_str) > 300:
                    args_str = args_str[:300] + "…"
                print(f"[#{seq} 工具调用] {name} {args_str}", flush=True)
            for p in extract_modified_paths(name, ev.get("arguments")):
                if p not in self.modified_files:
                    self.modified_files.append(p)
                    print(f"📝 [修改文件] {p}", flush=True)
            if self.max_tools > 0 and self.tool_calls_in_turn > self.max_tools:
                self._warn(
                    f"单轮工具调用次数已达 {self.tool_calls_in_turn} 次（超过 --max-tools {self.max_tools}），"
                    "可能陷入循环或范围失控；请立即用 --steer 介入或收紧任务边界。"
                )
                return 3
            return None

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
                self.consecutive_errors += 1
                detail = (err_text or combined or "").strip()
                if len(detail) > 600:
                    detail = detail[:600] + "…"
                print(f"❌ [#{seq} 工具报错] {ev.get('name') or ''} {detail}", flush=True)
                if sandbox_failed:
                    self._warn(
                        "检测到 SANDBOX_PREPARATION_FAILED（沙盒准备失败），本轮已立即早退。"
                        "请通知 Antigravity 用 --steer 介入，或检查沙箱/权限配置后重试。"
                    )
                    return 2
                if self.max_errors > 0 and self.consecutive_errors >= self.max_errors:
                    self._warn(
                        f"已连续 {self.consecutive_errors} 次工具报错（达到 --max-errors {self.max_errors}），"
                        "本轮已早退。请立即用 --steer 介入纠偏。"
                    )
                    return 2
            else:
                self.consecutive_errors = 0
                if self.verbose:
                    print(f"[#{seq} 工具结果] ✅ {str(out)[:300]}", flush=True)
            return None

        if t == "approval/asked":
            print(
                f"⚠️ [#{seq} 待审批] id={ev.get('id')} tool={ev.get('toolName')} reason={ev.get('reason') or ''}",
                flush=True,
            )
            return None

        if t == "approval/decided":
            if self.verbose:
                print(f"✔ [#{seq} 审批结果] id={ev.get('id')} outcome={ev.get('outcome')}", flush=True)
            return None

        if t == "turn/end":
            reason = ev.get("reason")
            if isinstance(reason, dict):
                kind = reason.get("kind") or "?"
                extra = {k: v for k, v in reason.items() if k != "kind"}
                detail = f" {json.dumps(extra, ensure_ascii=False)}" if extra else ""
            else:
                kind, detail = str(reason or "?"), ""
            print(f"── Turn {ev.get('turn')} 结束 ({kind}){detail} ──", flush=True)
            usage = ev.get("usage") or self.last_usage
            if usage:
                print(f"📊 Token 统计: {format_usage(usage)}", flush=True)
            if self.modified_files:
                print(f"📝 本轮修改文件 ({len(self.modified_files)}):", flush=True)
                for p in self.modified_files:
                    print(f"   - {p}", flush=True)
            return None

        if self.verbose:
            line = format_event_line(ev, verbose=True)
            if line:
                print(line, flush=True)
        return None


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
        return f"⚠️ [#{seq} 待审批] id={ev.get('id')} tool={ev.get('toolName')} reason={ev.get('reason') or ''}"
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
) -> int:
    token = read_token()
    qs = urllib.parse.urlencode({"exitOnIdle": "1" if exit_on_idle else "0", "since": str(since)})
    url = f"{base_url}/sessions/{urllib.parse.quote(sid, safe='')}/stream?{qs}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})

    log_handle = None
    guard_active = summary or max_errors > 0 or max_tools > 0
    summary_state = SummaryState(max_errors=max_errors, max_tools=max_tools, verbose=verbose) if guard_active else None
    if summary:
        log_path = build_summary_log_path(sid, log_file)
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_handle = open(log_path, "w", encoding="utf-8")
        except OSError as e:
            raise BridgeError(f"无法创建摘要日志文件 {log_path}: {e}") from None
        print(f"[摘要模式] 完整 NDJSON 日志: {log_path}", flush=True)

    def check_guard_non_summary(ev: dict) -> int | None:
        if summary_state is None:
            return None
        t = ev.get("type", "")
        if t == "turn/start":
            summary_state.tool_calls_in_turn = 0
            summary_state.consecutive_errors = 0
            return None
        if t == "tool/call":
            summary_state.tool_calls_in_turn += 1
            if max_tools > 0 and summary_state.tool_calls_in_turn > max_tools:
                summary_state._warn(
                    f"单轮工具调用次数已达 {summary_state.tool_calls_in_turn} 次（超过 --max-tools {max_tools}），"
                    "可能陷入循环或范围失控；请立即用 --steer 介入或收紧任务边界。"
                )
                return 3
            return None
        if t == "tool/result":
            err = ev.get("error")
            out = ev.get("output") or ""
            err_text = err if isinstance(err, str) else (json.dumps(err, ensure_ascii=False) if err else "")
            combined = err_text + (("\n" + out) if isinstance(out, str) and out else "")
            sandbox_failed = "SANDBOX_PREPARATION_FAILED" in combined
            if err or sandbox_failed:
                summary_state.consecutive_errors += 1
                if sandbox_failed:
                    summary_state._warn(
                        "检测到 SANDBOX_PREPARATION_FAILED（沙盒准备失败），本轮已立即早退。"
                        "请通知 Antigravity 用 --steer 介入，或检查沙箱/权限配置后重试。"
                    )
                    return 2
                if max_errors > 0 and summary_state.consecutive_errors >= max_errors:
                    summary_state._warn(
                        f"已连续 {summary_state.consecutive_errors} 次工具报错（达到 --max-errors {max_errors}），"
                        "本轮已早退。请立即用 --steer 介入纠偏。"
                    )
                    return 2
            else:
                summary_state.consecutive_errors = 0
            return None
        return None

    def handle_message(msg: dict) -> int | None:
        mtype = msg.get("type")
        if mtype == "bridge/ping":
            return None
        if mtype == "bridge/ready":
            st = msg.get("state") or {}
            print(
                f"[已连接桌面版实时流] session={sid} running={st.get('running')} cursor={st.get('cursor')}",
                flush=True,
            )
            if msg.get("mode") and msg.get("mode") != "full":
                print(f"⚠️ 桥接当前模式: {MODE_LABELS.get(msg.get('mode'), msg.get('mode'))}", flush=True)
            if msg.get("pendingInputs"):
                print(f"⚠️ 当前有待处理输入/审批: {msg['pendingInputs']}", flush=True)
            return None
        if mtype == "bridge/question":
            print(render_question(msg.get("questions"), msg.get("callId")), flush=True)
            return None
        if mtype == "session/event":
            ev = msg.get("event") or {}
            if summary:
                return summary_state.handle_event(ev)
            rendered = format_event_line(ev, verbose=verbose)
            if rendered:
                print(rendered, flush=True)
            return check_guard_non_summary(ev)
        if mtype == "agent/status":
            if verbose:
                print(f"[状态变更] {msg.get('status')}", flush=True)
            return None
        if mtype == "agent/error":
            print(f"❌ [Agent 报错] {msg.get('error')}", flush=True)
            return None
        if mtype == "bridge/done":
            reason = msg.get("reason")
            print(f"[监听结束] reason={reason}", flush=True)
            if reason == "dispose":
                print("（DSH 侧插件正在热关闭，连接被主动断开；这是正常退出，不是故障）", flush=True)
            elif reason == "question-required":
                print("（Agent 正在提问，等待用户/桌面版回答；回答后可继续 watch 或 send --steer）", flush=True)
            return 0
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
        return 0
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
    return 0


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
    print(f"DSH 桌面版桥接   在线 ({args.url}) [{res.get('plugin', 'anti-to-dsh-bridge')} v{remote_ver}]")
    print(f"本地 CLI 版本    v{CLI_VERSION}")
    if remote_ver != "?" and remote_ver.split(".")[0] != CLI_VERSION.split(".")[0]:
        print(
            f"                 ⚠️ 版本不一致：DSH 侧为 v{remote_ver}，Antigravity 侧 CLI 为 v{CLI_VERSION}，建议升级两端到同一版本。",
        )
    print(f"桌面版 PID       {res.get('pid')}")
    print(f"DSH 宿主版本     {res.get('hostVersion') or '（未上报）'}")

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


def cmd_new(args) -> None:
    body: dict = {"cwd": os.path.abspath(args.cwd or os.getcwd())}
    if args.preset:
        body["agentPreset"] = args.preset
    if args.title:
        body["title"] = args.title
    if args.permission:
        body["permission"] = args.permission
    if args.effort:
        body["reasoningEffort"] = args.effort
    res = api_request(args.url, "POST", "/sessions", body)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    print(f"sessionId: {res.get('sessionId')}")
    print(f"workspaceId: {res.get('workspaceId')}")
    print(f"cwd: {res.get('cwd')}")
    if res.get("agentPreset"):
        print(f"preset: {res.get('agentPreset')}")
    model_info = (res.get("model") or {}).get("selected") if isinstance(res.get("model"), dict) else None
    if isinstance(model_info, dict):
        prov = model_info.get("provider") or "?"
        mod = model_info.get("model") or "?"
        eff = model_info.get("reasoningEffort")
        eff_str = f" (effort={eff})" if eff is not None else ""
        print(f"model: {prov}/{mod}{eff_str}")


def cmd_send(args) -> int:
    raw_text = read_text_arg(args.text)
    if not raw_text.strip():
        raise BridgeError("发送文本不能为空")
    tag = args.tag
    if tag is None:
        tag = "steer" if args.steer else "dispatch"
    text = apply_tag(raw_text, tag)
    mode = "steer" if args.steer else "queue"
    if args.effort:
        api_request(
            args.url,
            "POST",
            f"/sessions/{urllib.parse.quote(args.sid, safe='')}/model",
            {"reasoningEffort": args.effort},
        )
    prompt_body: dict = {"text": text, "mode": mode}
    if args.queue:
        prompt_body["allowBusy"] = True
    res = api_request(
        args.url,
        "POST",
        f"/sessions/{urllib.parse.quote(args.sid, safe='')}/prompt",
        prompt_body,
    )
    if args.json and not args.watch:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if not args.json:
        print(f"已发送到桌面版会话 {args.sid} (mode={mode}, requestId={res.get('requestId')})", flush=True)
    if args.watch:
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
        )
    return 0


def cmd_run(args) -> int:
    raw_text = read_text_arg(args.text)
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
        if args.effort:
            create_body["reasoningEffort"] = args.effort
        created = api_request(args.url, "POST", "/sessions", create_body)
        sid = created["sessionId"]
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
            api_request(
                args.url,
                "POST",
                f"/sessions/{urllib.parse.quote(sid, safe='')}/model",
                {"reasoningEffort": args.effort},
            )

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
    )


def cmd_watch(args) -> int:
    return stream_session(
        args.url,
        args.sid,
        exit_on_idle=args.exit_on_idle,
        since=args.since,
        verbose=args.verbose,
        as_json=args.json,
        summary=args.summary,
        log_file=args.log_file,
        max_errors=args.max_errors,
        max_tools=args.max_tools,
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


def cmd_cmd(args) -> None:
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


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dsh-bridge", description="连接 DSH 桌面版实时桥接插件的轻量 CLI")
    p.add_argument("--url", default=DEFAULT_URL, help=f"桥接地址（默认 {DEFAULT_URL}）")
    p.add_argument("--json", action="store_true", help="以 JSON / NDJSON 格式输出")
    sub = p.add_subparsers(dest="subcmd", required=True)

    sp = sub.add_parser("status", help="检查桥接状态：闸门模式(full/readonly/paused)、白名单、最近请求时间")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("sessions", help="列出桌面版可见会话（白名单生效时自动过滤）")
    sp.add_argument("--cwd", help="按工作目录筛选")
    sp.add_argument("-a", "--all", action="store_true", help="包含子代理会话")
    sp.set_defaults(func=cmd_sessions)

    sp = sub.add_parser("new", help="在桌面版侧边栏实时新建会话")
    sp.add_argument("-C", "--cwd", help="工作目录（默认当前目录）")
    sp.add_argument("-p", "--preset", help="Agent preset（如 standard/code/minimal）")
    sp.add_argument("--title", help="初始会话标题")
    sp.add_argument("--permission", help="权限预设（如 read-only/workspace-write）")
    sp.add_argument("--effort", choices=EFFORT_CHOICES, help="会话级思考强度（off|low|medium|high|max）")
    sp.set_defaults(func=cmd_new)

    sp = sub.add_parser("send", help="向会话发送指令（支持 --steer 中途无损纠偏）")
    sp.add_argument("sid", help="完整 sessionId")
    sp.add_argument("text", nargs="?", default="-", help="消息文本，传 - 或省略从 stdin 读取")
    sp.add_argument("--steer", action="store_true", help="中途无损打断并转向当前 turn")
    sp.add_argument("--effort", choices=EFFORT_CHOICES, help="发送前设置本会话思考强度（off|low|medium|high|max）")
    sp.add_argument("--queue", action="store_true", help="会话运行中时强制排队（向服务端传 allowBusy: true）")
    sp.add_argument("--tag", default=None, help="消息前缀标签: dispatch|steer|review|takeover|none 或自定义文本")
    sp.add_argument("-w", "--watch", action="store_true", help="发送后实时监听事件流直到本轮空闲")
    sp.add_argument("-v", "--verbose", action="store_true", help="显示思考与工具结果详情")
    add_supervision_args(sp)
    sp.set_defaults(func=cmd_send)

    sp = sub.add_parser("run", help="一条龙：新建/复用桌面版会话 + 发指令 + 实时监听直到本轮完成")
    sp.add_argument("-C", "--cwd", help="工作目录（新建会话时生效，默认当前目录）")
    sp.add_argument("--sid", help="复用已有 sessionId（省略则新建）")
    sp.add_argument("-p", "--preset", help="Agent preset")
    sp.add_argument("--title", help="新建会话时的标题")
    sp.add_argument("--permission", help="权限预设（如 read-only/workspace-write）")
    sp.add_argument("--steer", action="store_true", help="使用 steer 模式发送")
    sp.add_argument("--effort", choices=EFFORT_CHOICES, help="会话级思考强度（off|low|medium|high|max）")
    sp.add_argument("--queue", action="store_true", help="会话运行中时强制排队（向服务端传 allowBusy: true）")
    sp.add_argument("--tag", default=None, help="消息前缀标签: dispatch|steer|review|takeover|none")
    sp.add_argument("-v", "--verbose", action="store_true", help="显示详细输出")
    add_supervision_args(sp)
    sp.add_argument("text", nargs="?", default="-", help="任务文本，传 - 或省略从 stdin 读取")
    sp.set_defaults(func=cmd_run)

    sp = sub.add_parser("watch", help="实时订阅桌面版会话事件流")
    sp.add_argument("sid", help="完整 sessionId")
    sp.add_argument("--exit-on-idle", action="store_true", help="本轮结束后自动退出")
    sp.add_argument("--since", type=int, default=-1, help="只显示 seq 大于该值的事件")
    sp.add_argument("-v", "--verbose", action="store_true", help="显示思考与工具结果详情")
    add_supervision_args(sp)
    sp.set_defaults(func=cmd_watch)

    sp = sub.add_parser("state", help="查看会话当前运行状态与待审批状态")
    sp.add_argument("sid", help="完整 sessionId")
    sp.set_defaults(func=cmd_state)

    sp = sub.add_parser("log", help="查看会话历史记录")
    sp.add_argument("sid", help="完整 sessionId")
    sp.add_argument("-n", "--limit", type=int, default=30, help="最多拉取消息数")
    sp.add_argument("-v", "--verbose", action="store_true", help="显示思考与工具结果详情")
    sp.set_defaults(func=cmd_log)

    sp = sub.add_parser("cmd", help="执行 slash 命令（如 /permission read-only）")
    sp.add_argument("sid", help="完整 sessionId")
    sp.add_argument("command_parts", nargs="+", help="slash 命令及参数")
    sp.set_defaults(func=cmd_cmd)

    sp = sub.add_parser("rename", help="重命名桌面版侧边栏会话标题")
    sp.add_argument("sid", help="完整 sessionId")
    sp.add_argument("title", help="新标题")
    sp.set_defaults(func=cmd_rename)

    sp = sub.add_parser("model", help="设置会话级思考强度与模型（默认仅当前会话生效）")
    sp.add_argument("sid", help="完整 sessionId")
    sp.add_argument("--effort", choices=EFFORT_CHOICES, help="思考强度（off|low|medium|high|max）")
    sp.add_argument("--provider", help="模型 provider（与 --model 同时提供）")
    sp.add_argument("--model", help="模型名（与 --provider 同时提供）")
    sp.add_argument("--save-default", action="store_true", help="同时保存为桌面版全局默认模型配置")
    sp.set_defaults(func=cmd_model)

    sp = sub.add_parser("cancel", help="中止会话当前运行中的 turn")
    sp.add_argument("sid", help="完整 sessionId")
    sp.set_defaults(func=cmd_cancel)

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        ret = args.func(args)
        return int(ret or 0)
    except BridgeError as e:
        lines = str(e).splitlines() or [""]
        print(f"dsh-bridge: {lines[0]}", file=sys.stderr)
        for extra in lines[1:]:
            print(f"  {extra}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
