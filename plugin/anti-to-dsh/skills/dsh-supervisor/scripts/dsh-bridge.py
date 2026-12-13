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
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DSH_HOME = Path(os.environ.get("DSH_HOME") or (Path.home() / ".dsh"))
CLI_VERSION = "3.0.0"
DEFAULT_URL = os.environ.get("DSH_BRIDGE_URL", "http://127.0.0.1:3089").rstrip("/")
TOKEN_FILE = Path(os.environ.get("DSH_BRIDGE_TOKEN_FILE") or (DSH_HOME / ".anti-to-dsh-token"))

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
                "常见原因：DSH 侧装的是旧版插件（缺少该能力）。请在插件管理里把 anti-to-dsh-bridge 升级到 v3.0.0 后重载。",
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


def stream_session(base_url: str, sid: str, exit_on_idle: bool, since: int, verbose: bool, as_json: bool) -> int:
    token = read_token()
    qs = urllib.parse.urlencode({"exitOnIdle": "1" if exit_on_idle else "0", "since": str(since)})
    url = f"{base_url}/sessions/{urllib.parse.quote(sid, safe='')}/stream?{qs}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=3600) as resp:
            for raw_line in resp:
                line = raw_line.decode("utf-8", "replace").strip()
                if not line:
                    continue
                if as_json:
                    print(line, flush=True)
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                mtype = msg.get("type")
                if mtype == "bridge/ping":
                    continue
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
                elif mtype == "session/event":
                    rendered = format_event_line(msg.get("event") or {}, verbose=verbose)
                    if rendered:
                        print(rendered, flush=True)
                elif mtype == "agent/status":
                    if verbose:
                        print(f"[状态变更] {msg.get('status')}", flush=True)
                elif mtype == "agent/error":
                    print(f"❌ [Agent 报错] {msg.get('error')}", flush=True)
                elif mtype == "bridge/done":
                    reason = msg.get("reason")
                    print(f"[监听结束] reason={reason}", flush=True)
                    if reason == "dispose":
                        print("（DSH 侧插件正在热关闭，连接被主动断开；这是正常退出，不是故障）", flush=True)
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
        print("闸门模式         （未上报 —— DSH 侧可能是旧版插件，缺少三态闸门；建议升级到 anti-to-dsh-bridge v3.0.0）")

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
    caps = ", ".join(k for k, v in (res.get("capabilities") or {}).items() if v is True)
    print(f"可用能力         {caps or '-'}")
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
    res = api_request(args.url, "POST", "/sessions", body)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    print(f"sessionId: {res.get('sessionId')}")
    print(f"workspaceId: {res.get('workspaceId')}")
    print(f"cwd: {res.get('cwd')}")
    if res.get("agentPreset"):
        print(f"preset: {res.get('agentPreset')}")


def cmd_send(args) -> None:
    raw_text = read_text_arg(args.text)
    if not raw_text.strip():
        raise BridgeError("发送文本不能为空")
    tag = args.tag
    if tag is None:
        tag = "steer" if args.steer else "dispatch"
    text = apply_tag(raw_text, tag)
    mode = "steer" if args.steer else "queue"
    res = api_request(
        args.url,
        "POST",
        f"/sessions/{urllib.parse.quote(args.sid, safe='')}/prompt",
        {"text": text, "mode": mode},
    )
    if args.json and not args.watch:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    if not args.json:
        print(f"已发送到桌面版会话 {args.sid} (mode={mode}, requestId={res.get('requestId')})", flush=True)
    if args.watch:
        since = int(res.get("beforeCursor", -1))
        stream_session(args.url, args.sid, exit_on_idle=True, since=since, verbose=args.verbose, as_json=args.json)


def cmd_run(args) -> None:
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
        created = api_request(args.url, "POST", "/sessions", create_body)
        sid = created["sessionId"]
        if args.json:
            print(json.dumps({"type": "bridge/session", **created}, ensure_ascii=False), flush=True)
        else:
            print(f"[桌面版已新建会话] sessionId={sid} cwd={created.get('cwd')}", flush=True)
    elif args.permission:
        api_request(
            args.url,
            "POST",
            f"/sessions/{urllib.parse.quote(sid, safe='')}/command",
            {"line": f"/permission {args.permission}"},
        )

    tag = args.tag if args.tag is not None else ("steer" if args.steer else "dispatch")
    text = apply_tag(raw_text, tag)
    mode = "steer" if args.steer else "queue"
    sent = api_request(
        args.url,
        "POST",
        f"/sessions/{urllib.parse.quote(sid, safe='')}/prompt",
        {"text": text, "mode": mode},
    )
    since = int(sent.get("beforeCursor", -1))
    stream_session(args.url, sid, exit_on_idle=True, since=since, verbose=args.verbose, as_json=args.json)


def cmd_watch(args) -> None:
    stream_session(
        args.url,
        args.sid,
        exit_on_idle=args.exit_on_idle,
        since=args.since,
        verbose=args.verbose,
        as_json=args.json,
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
    sp.set_defaults(func=cmd_new)

    sp = sub.add_parser("send", help="向会话发送指令（支持 --steer 中途无损纠偏）")
    sp.add_argument("sid", help="完整 sessionId")
    sp.add_argument("text", nargs="?", default="-", help="消息文本，传 - 或省略从 stdin 读取")
    sp.add_argument("--steer", action="store_true", help="中途无损打断并转向当前 turn")
    sp.add_argument("--tag", default=None, help="消息前缀标签: dispatch|steer|review|takeover|none 或自定义文本")
    sp.add_argument("-w", "--watch", action="store_true", help="发送后实时监听事件流直到本轮空闲")
    sp.add_argument("-v", "--verbose", action="store_true", help="显示思考与工具结果详情")
    sp.set_defaults(func=cmd_send)

    sp = sub.add_parser("run", help="一条龙：新建/复用桌面版会话 + 发指令 + 实时监听直到本轮完成")
    sp.add_argument("-C", "--cwd", help="工作目录（新建会话时生效，默认当前目录）")
    sp.add_argument("--sid", help="复用已有 sessionId（省略则新建）")
    sp.add_argument("-p", "--preset", help="Agent preset")
    sp.add_argument("--title", help="新建会话时的标题")
    sp.add_argument("--permission", help="权限预设（如 read-only/workspace-write）")
    sp.add_argument("--steer", action="store_true", help="使用 steer 模式发送")
    sp.add_argument("--tag", default=None, help="消息前缀标签: dispatch|steer|review|takeover|none")
    sp.add_argument("-v", "--verbose", action="store_true", help="显示详细输出")
    sp.add_argument("text", nargs="?", default="-", help="任务文本，传 - 或省略从 stdin 读取")
    sp.set_defaults(func=cmd_run)

    sp = sub.add_parser("watch", help="实时订阅桌面版会话事件流")
    sp.add_argument("sid", help="完整 sessionId")
    sp.add_argument("--exit-on-idle", action="store_true", help="本轮结束后自动退出")
    sp.add_argument("--since", type=int, default=-1, help="只显示 seq 大于该值的事件")
    sp.add_argument("-v", "--verbose", action="store_true", help="显示思考与工具结果详情")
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

    sp = sub.add_parser("cancel", help="中止会话当前运行中的 turn")
    sp.add_argument("sid", help="完整 sessionId")
    sp.set_defaults(func=cmd_cancel)

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        args.func(args)
        return 0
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
