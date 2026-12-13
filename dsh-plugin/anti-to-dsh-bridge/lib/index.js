import http from "node:http";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

export const name = "anti-to-dsh-bridge";
export const inject = ["sessionController", "workspaceController"];

export const PLUGIN_ID = "anti-to-dsh-bridge";
export const PLUGIN_VERSION = "3.0.0";

const DEFAULT_HOST = "127.0.0.1";
const DEFAULT_PORT = 3089;
const MAX_BODY_BYTES = 10 * 1024 * 1024;
const MAX_AUDIT_BYTES = 5 * 1024 * 1024;
const SUMMARY_LIMIT = 240;
const CWD_CACHE_TTL_MS = 3000;
const CWD_CACHE_MAX = 512;

const MODE_FULL = "full";
const MODE_READONLY = "readonly";
const MODE_PAUSED = "paused";
const MODES = [MODE_FULL, MODE_READONLY, MODE_PAUSED];

const CONTROL_FILE_NAME = ".anti-to-dsh-control.json";
const TOKEN_FILE_NAME = ".anti-to-dsh-token";
const STATE_FILE_NAME = ".anti-to-dsh-state.json";
const AUDIT_FILE_NAME = "anti-to-dsh-audit.jsonl";

/* ------------------------------------------------------------------ */
/* small helpers                                                       */
/* ------------------------------------------------------------------ */

function ensureToken(tokenFile) {
  fs.mkdirSync(path.dirname(tokenFile), { recursive: true });
  try {
    const existing = fs.readFileSync(tokenFile, "utf8").trim();
    if (existing.length >= 32) return existing;
  } catch {
    // create a fresh token below
  }
  const token = crypto.randomBytes(32).toString("hex");
  fs.writeFileSync(tokenFile, token + "\n", { encoding: "utf8", mode: 0o600 });
  return token;
}

function sendJson(res, status, data) {
  if (res.writableEnded) return;
  const body = JSON.stringify(data);
  res.writeHead(status, {
    "content-type": "application/json; charset=utf-8",
    "cache-control": "no-store",
  });
  res.end(body);
}

function readJsonBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0;
    req.on("data", (chunk) => {
      total += chunk.length;
      if (total > MAX_BODY_BYTES) {
        reject(Object.assign(new Error("request body too large"), { statusCode: 413 }));
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on("end", () => {
      if (chunks.length === 0) return resolve({});
      try {
        resolve(JSON.parse(Buffer.concat(chunks).toString("utf8")));
      } catch (err) {
        reject(Object.assign(new Error("invalid JSON body: " + err.message), { statusCode: 400 }));
      }
    });
    req.on("error", reject);
  });
}

function normalizePathKey(p) {
  if (!p) return "";
  let resolved;
  try {
    resolved = path.resolve(String(p));
  } catch {
    return "";
  }
  return resolved.replace(/[\\/]+$/, "").toLowerCase();
}

function normalizeWhitelist(list) {
  if (!Array.isArray(list)) return [];
  const out = [];
  for (const item of list) {
    if (typeof item !== "string" || !item.trim()) continue;
    const key = normalizePathKey(item);
    if (key && !out.includes(key)) out.push(key);
  }
  return out;
}

function pathInside(parentKey, childKey) {
  if (!parentKey || !childKey) return false;
  if (childKey === parentKey) return true;
  const prefix = parentKey.endsWith(path.sep) ? parentKey : parentKey + path.sep;
  return childKey.startsWith(prefix);
}

function formatError(err) {
  if (!err) return { code: "unknown", message: "unknown error" };
  return {
    code: err.code || err.name || "internal",
    message: err.message || String(err),
  };
}

function unwrapRecord(rec) {
  if (!rec || typeof rec !== "object") return rec;
  if (rec.event && typeof rec.event === "object") {
    return { seq: rec.seq ?? rec.event.seq, time: rec.time ?? rec.event.time, ...rec.event };
  }
  return rec;
}

function clampSummary(text) {
  if (typeof text !== "string") {
    if (text === null || text === undefined) return null;
    try {
      text = JSON.stringify(text);
    } catch {
      text = String(text);
    }
  }
  const flat = text.replace(/\s+/g, " ").trim();
  if (!flat) return null;
  return flat.length > SUMMARY_LIMIT ? flat.slice(0, SUMMARY_LIMIT) + "…" : flat;
}

function readControlState(file) {
  try {
    const raw = JSON.parse(fs.readFileSync(file, "utf8"));
    const mode = typeof raw?.mode === "string" ? raw.mode.trim().toLowerCase() : "";
    if (MODES.includes(mode)) return { ...raw, mode };
  } catch {
    // missing or malformed control file: fall back to the configured default
  }
  return null;
}

function writeControlState(file, state) {
  try {
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, JSON.stringify(state, null, 2) + "\n", { encoding: "utf8", mode: 0o600 });
    return true;
  } catch {
    return false;
  }
}

function summarizeEvent(rawEv) {
  const ev = unwrapRecord(rawEv);
  if (!ev || typeof ev !== "object") return ev;
  const out = {
    seq: ev.seq,
    type: ev.type,
    time: ev.time,
  };
  const d = ev.data;
  if (!d || typeof d !== "object") return out;
  switch (ev.type) {
    case "user/message": {
      const content = Array.isArray(d.content) ? d.content : [];
      out.source = d.source?.kind;
      out.text = content
        .filter((b) => b && b.type === "text")
        .map((b) => b.text ?? "")
        .join("");
      break;
    }
    case "assistant/message": {
      const content = Array.isArray(d.message?.content) ? d.message.content : [];
      out.text = content
        .filter((b) => b && b.type === "text")
        .map((b) => b.text ?? "")
        .join("");
      out.reasoning = content
        .filter((b) => b && b.type === "reasoning")
        .map((b) => b.text ?? b.summary ?? "")
        .join("");
      if (d.message?.usage) out.usage = d.message.usage;
      break;
    }
    case "tool/call":
      out.callId = d.callId;
      out.name = d.name;
      out.arguments = d.arguments;
      break;
    case "tool/result":
      out.callId = d.callId;
      out.name = d.name;
      out.error = d.error || null;
      if (typeof d.output === "string") out.output = d.output.slice(0, 2000);
      else if (d.output !== undefined) {
        try {
          out.output = JSON.stringify(d.output).slice(0, 2000);
        } catch {
          out.output = String(d.output).slice(0, 2000);
        }
      }
      break;
    case "turn/start":
    case "turn/end":
      out.turn = d.turn;
      if (d.reason) out.reason = d.reason;
      break;
    case "approval/asked":
      out.id = d.id;
      out.toolName = d.toolName;
      out.callId = d.callId;
      out.reason = d.reason;
      break;
    case "approval/decided":
      out.id = d.id;
      out.outcome = d.outcome;
      break;
    case "command/run":
    case "command/done":
      out.commandId = d.commandId;
      out.name = d.name;
      out.args = d.args;
      out.kind = d.kind;
      out.text = d.text;
      break;
    default:
      out.data = d;
      break;
  }
  return out;
}

function getPendingInputs(ctx, sessionId) {
  const gw = ctx.get?.("typertGateway") ?? ctx.typertGateway;
  if (!gw || typeof gw.getPendingRemoteEvents !== "function") return [];
  try {
    return gw
      .getPendingRemoteEvents()
      .filter((e) => !sessionId || String(e.agentId) === sessionId)
      .map((e) => ({ event: e.event, sessionId: String(e.agentId) }));
  } catch {
    return [];
  }
}

/**
 * Routes that stay reachable while the gate is in `readonly`.
 * GET /health is handled before the gate and is always reachable.
 */
function isReadOnlyRoute(method, pathname) {
  if (method !== "GET") return false;
  if (pathname === "/sessions") return true;
  const m = pathname.match(/^\/sessions\/([^/]+)(?:\/([^/]+))?$/);
  if (!m) return false;
  const action = m[2] || "";
  return action === "" || action === "state" || action === "events" || action === "stream";
}

/* ------------------------------------------------------------------ */
/* plugin                                                              */
/* ------------------------------------------------------------------ */

export function apply(ctx, config = {}) {
  const host = config.host || process.env.DSH_BRIDGE_HOST || DEFAULT_HOST;
  const port = Number(config.port || process.env.DSH_BRIDGE_PORT || DEFAULT_PORT);
  const dshHome = process.env.DSH_HOME || path.join(os.homedir(), ".dsh");

  const tokenFile = config.tokenFile || path.join(dshHome, TOKEN_FILE_NAME);
  const controlFile = config.controlFile || path.join(dshHome, CONTROL_FILE_NAME);
  const auditFile = config.auditFile || path.join(dshHome, AUDIT_FILE_NAME);
  const stateFile = path.join(dshHome, STATE_FILE_NAME);

  const auditEnabled = config.auditLog !== false;
  const whitelist = normalizeWhitelist(config.allowedWorkspaces);
  const whitelistActive = whitelist.length > 0;

  let currentToken = ensureToken(tokenFile);

  const configuredMode = typeof config.mode === "string" ? config.mode.trim().toLowerCase() : "";
  const configuredEffective = MODES.includes(configuredMode) ? configuredMode : MODE_FULL;
  const persisted = readControlState(controlFile);
  // A persisted gate wins only when it was written under the same configured default;
  // otherwise the user just edited config.mode in the plugin settings and that wins.
  let mode =
    persisted && (!persisted.configuredMode || persisted.configuredMode === configuredEffective)
      ? persisted.mode
      : configuredEffective;
  let modeUpdatedAt = persisted?.updatedAt || new Date().toISOString();
  let modeUpdatedBy = persisted?.updatedBy || "config";

  const startedAt = Date.now();
  let lastRequestAt = null;
  let disposing = false;

  /** active NDJSON stream responses, closed immediately on dispose */
  const streamResponses = new Set();
  /** sessionId -> { cwd, at } short-lived cache used by the allow-list */
  const cwdCache = new Map();

  const log = (level, msg) => {
    try {
      ctx.logger?.[level]?.(`[anti-to-dsh-bridge] ${msg}`);
    } catch {
      // ignore logger errors
    }
  };

  /**
   * Close every active NDJSON stream right now.
   * Used on gate change (paused), token rotation and plugin dispose, so a client can
   * never keep consuming events through a connection that was established earlier.
   */
  function closeAllStreams(reason) {
    const active = [...streamResponses];
    streamResponses.clear();
    for (const res of active) {
      try {
        if (!res.writableEnded) {
          res.write(JSON.stringify({ type: "bridge/done", reason }) + "\n");
          res.end();
        }
      } catch {
        // ignore broken sockets
      }
    }
    if (active.length > 0) log("info", `closed ${active.length} active stream(s): ${reason}`);
    return active.length;
  }

  /* ---------------- mode / control state ---------------- */

  const modeLabel = (m) => {
    if (m === MODE_PAUSED) return `${MODE_PAUSED}（已熔断：除 GET /health 外一律返回 423）`;
    if (m === MODE_READONLY) return `${MODE_READONLY}（只读：仅放行查询与事件流，写操作返回 403）`;
    return `${MODE_FULL}（全部放行）`;
  };

  function persistControl(nextMode, source) {
    modeUpdatedAt = new Date().toISOString();
    modeUpdatedBy = source;
    return writeControlState(controlFile, {
      mode: nextMode,
      configuredMode: configuredEffective,
      updatedAt: modeUpdatedAt,
      updatedBy: source,
      plugin: PLUGIN_ID,
      version: PLUGIN_VERSION,
    });
  }

  function setMode(nextMode, source) {
    if (!MODES.includes(nextMode)) {
      return `未知模式 "${nextMode}"，可用: ${MODES.join(" | ")}`;
    }
    const ok = persistControl(nextMode, source);
    mode = nextMode;
    log("info", `mode -> ${nextMode} (by ${source}, persisted=${ok})`);
    const head = `桥接模式已切换为 ${modeLabel(nextMode)}`;
    let tail = ok
      ? `控制状态已写入 ${controlFile}，重启桌面版后仍然生效。`
      : `注意：控制状态未能写入 ${controlFile}，本次切换只对当前进程有效。`;
    if (nextMode === MODE_PAUSED) {
      const closed = closeAllStreams("paused");
      if (closed > 0) tail += `\n已立即断开 ${closed} 个活跃事件流（客户端会收到 bridge/done reason=paused）。`;
    }
    return `${head}。\n${tail}`;
  }

  function rotateToken() {
    const next = crypto.randomBytes(32).toString("hex");
    fs.mkdirSync(path.dirname(tokenFile), { recursive: true });
    fs.writeFileSync(tokenFile, next + "\n", { encoding: "utf8", mode: 0o600 });
    currentToken = next;
    log("info", "bearer token rotated");
    const closed = closeAllStreams("token-rotated");
    return [
      `已轮换桥接 token（新值前缀 ${next.slice(0, 8)}…，完整值见 ${tokenFile}）。`,
      "旧 token 与所有已建立的连接立即失效；Antigravity 侧下一次调用会重新读取该文件。",
      closed > 0 ? `已立即断开 ${closed} 个使用旧 token 的事件流（reason=token-rotated）。` : "",
    ]
      .filter(Boolean)
      .join("\n");
  }

  /* ---------------- workspace allow-list ---------------- */

  function workspaceAllowed(cwd) {
    if (!whitelistActive) return true;
    const key = normalizePathKey(cwd);
    if (!key) return false;
    return whitelist.some((root) => pathInside(root, key));
  }

  function workspaceDeniedPayload(cwd, reason) {
    return {
      ok: false,
      mode,
      error: {
        code: "bridge/workspace-denied",
        message: `目标工作区 ${cwd || "<未知>"} 不在 allowedWorkspaces 白名单内（${reason}）。请在 DSH 侧用 /anti status 查看白名单，调整后重试。`,
      },
    };
  }

  async function resolveSessionCwd(sessionId) {
    const cached = cwdCache.get(sessionId);
    const now = Date.now();
    if (cached && now - cached.at < CWD_CACHE_TTL_MS) return cached.cwd;
    try {
      const listed = await ctx.sessionController.list({}, new AbortController().signal);
      const item = (listed?.items ?? []).find((s) => String(s.sessionId) === String(sessionId));
      const cwd = item?.cwd ?? null;
      if (cwdCache.size > CWD_CACHE_MAX) cwdCache.clear();
      cwdCache.set(sessionId, { cwd, at: now });
      return cwd;
    } catch {
      return cached?.cwd ?? null;
    }
  }

  /* ---------------- audit log ---------------- */

  function writeAudit(entry) {
    if (!auditEnabled) return;
    try {
      let size = 0;
      try {
        size = fs.statSync(auditFile).size;
      } catch {
        size = 0;
      }
      if (size > MAX_AUDIT_BYTES) {
        try {
          fs.rmSync(auditFile + ".1", { force: true });
        } catch {
          // ignore rotation cleanup failure
        }
        fs.renameSync(auditFile, auditFile + ".1");
      }
      fs.appendFileSync(auditFile, JSON.stringify(entry) + "\n", "utf8");
    } catch {
      // auditing must never break the bridge
    }
  }

  /* ---------------- command registry bridge ---------------- */

  async function runSlashCommand(sessionId, line, signal) {
    const commands = ctx.get?.("commands") ?? ctx.commands;
    if (!commands || typeof commands.execute !== "function") {
      throw Object.assign(new Error("commands service is unavailable"), { statusCode: 501 });
    }
    const resolved = await ctx.sessionController.resolveAgent(sessionId);
    if (!resolved || "error" in resolved) {
      throw resolved?.error || new Error(`cannot resolve agent for session "${sessionId}"`);
    }
    const agent = resolved.agent ?? resolved;
    const outcome = await commands.execute(agent, line, [], signal);
    if (outcome === undefined) {
      throw Object.assign(new Error(`unknown command: ${line}`), { statusCode: 400 });
    }
    return outcome;
  }

  /* ---------------- /anti slash command ---------------- */

  function statusText() {
    const lines = [];
    lines.push(`🌉 ${PLUGIN_ID} v${PLUGIN_VERSION}`);
    lines.push(`监听地址        http://${host}:${port}（pid ${process.pid}）`);
    lines.push(`当前模式        ${modeLabel(mode)}`);
    lines.push(
      `工作区白名单    ${
        whitelistActive ? `${whitelist.length} 条（未列出的会话一律 403）` : "未限制（所有会话可见）"
      }`,
    );
    for (const root of whitelist) lines.push(`                · ${root}`);
    lines.push(`最近一次请求    ${lastRequestAt || "（本次启动后暂无）"}`);
    lines.push(`审计日志        ${auditEnabled ? auditFile : "已关闭（auditLog: false）"}`);
    lines.push(`控制状态文件    ${controlFile}（更新于 ${modeUpdatedAt} by ${modeUpdatedBy}）`);
    lines.push(`已连接事件流    ${streamResponses.size}`);
    return lines.join("\n");
  }

  function handleAntiCommand(rawInput) {
    const arg = String(rawInput ?? "").trim().toLowerCase();
    const source = "chat /anti";
    if (arg === "" || arg === "status" || arg === "st") {
      return { kind: "success", text: statusText() };
    }
    if (arg === "pause" || arg === "paused" || arg === "stop") {
      return { kind: "success", text: setMode(MODE_PAUSED, source) };
    }
    if (arg === "resume" || arg === "full" || arg === "start") {
      return { kind: "success", text: setMode(MODE_FULL, source) };
    }
    if (arg === "readonly" || arg === "read-only" || arg === "ro") {
      return { kind: "success", text: setMode(MODE_READONLY, source) };
    }
    if (arg === "rotate" || arg === "token") {
      try {
        return { kind: "success", text: rotateToken() };
      } catch (err) {
        return { kind: "error", text: `轮换 token 失败: ${err?.message || String(err)}` };
      }
    }
    return {
      kind: "error",
      text: `未知参数 "${arg}"。用法: /anti <status|pause|resume|readonly|full|rotate>\n当前状态:\n${statusText()}`,
    };
  }

  ctx.inject(["commands"], (commandCtx) => {
    const registry = commandCtx?.commands ?? ctx.commands;
    if (!registry || typeof registry.register !== "function") {
      log("warn", "commands service unavailable; /anti slash command was not registered");
      return () => {};
    }
    const unregister = registry.register({
      definitionId: PLUGIN_ID,
      name: "anti",
      description: "Antigravity 桥接控制台：查看状态、熔断/恢复、切换只读、轮换 token",
      input: { hint: "<status|pause|resume|readonly|full|rotate>" },
      handler: ({ rawInput }) => {
        try {
          return handleAntiCommand(rawInput);
        } catch (err) {
          return { kind: "error", text: `anti 命令执行失败: ${err?.message || String(err)}` };
        }
      },
    });
    log("info", "/anti slash command registered");
    return () => {
      try {
        unregister?.();
      } catch {
        // ignore
      }
    };
  });

  /* ---------------- HTTP server ---------------- */

  async function healthPayload() {
    let items = [];
    try {
      const listed = await ctx.sessionController.list({}, new AbortController().signal);
      items = listed?.items ?? [];
    } catch {
      items = [];
    }
    return {
      ok: true,
      plugin: PLUGIN_ID,
      version: PLUGIN_VERSION,
      host,
      port,
      pid: process.pid,
      mode,
      modeUpdatedAt,
      modeUpdatedBy,
      allowedWorkspaces: [...whitelist],
      allowedWorkspacesActive: whitelistActive,
      lastRequestAt,
      auditLog: auditEnabled ? auditFile : null,
      controlFile,
      startedAt: new Date(startedAt).toISOString(),
      uptimeMs: Date.now() - startedAt,
      activeStreams: streamResponses.size,
      sessionsCount: items.length,
      pendingInputs: getPendingInputs(ctx),
      capabilities: {
        sessionController: Boolean(ctx.sessionController),
        workspaceController: Boolean(ctx.workspaceController),
        commands: Boolean(ctx.get?.("commands") ?? ctx.commands),
        permissionPresets: Boolean(ctx.get?.("permissionPresets") ?? ctx.permissionPresets),
        modes: MODES,
      },
    };
  }

  const server = http.createServer(async (req, res) => {
    const ac = new AbortController();
    res.on("close", () => {
      if (!res.writableFinished) ac.abort();
    });

    const method = (req.method || "GET").toUpperCase();
    let url;
    let pathname = "/";
    try {
      url = new URL(req.url || "/", `http://${host}:${port}`);
      pathname = url.pathname.replace(/\/+$/, "") || "/";
    } catch {
      url = new URL("/", `http://${host}:${port}`);
      pathname = "/";
    }

    const isHealth = method === "GET" && pathname === "/health";
    const auditEntry = {
      time: new Date().toISOString(),
      method,
      path: pathname,
      mode,
      status: 0,
      sessionId: null,
      cwd: null,
      action: null,
      summary: null,
    };
    let audited = false;
    const flushAudit = () => {
      if (audited || isHealth || !auditEnabled) return;
      audited = true;
      auditEntry.status = res.statusCode;
      writeAudit(auditEntry);
    };
    res.on("finish", flushAudit);
    res.on("close", flushAudit);

    if (disposing) {
      return sendJson(res, 503, {
        ok: false,
        error: { code: "bridge/disposed", message: "bridge plugin is shutting down" },
      });
    }

    try {
      const auth = req.headers.authorization || "";
      const expected = `Bearer ${currentToken}`;
      if (
        auth.length !== expected.length ||
        !crypto.timingSafeEqual(Buffer.from(auth), Buffer.from(expected))
      ) {
        return sendJson(res, 401, {
          ok: false,
          error: { code: "unauthorized", message: "invalid or missing bearer token" },
        });
      }

      // GET /health — always reachable, exempt from the gate and from auditing
      if (isHealth) {
        return sendJson(res, 200, await healthPayload());
      }

      lastRequestAt = new Date().toISOString();
      auditEntry.mode = mode;

      // three-state gate
      if (mode === MODE_PAUSED) {
        auditEntry.action = "gate:paused";
        auditEntry.summary = `拒绝 ${method} ${pathname}（熔断）`;
        return sendJson(res, 423, {
          ok: false,
          mode,
          error: {
            code: "bridge/paused",
            message:
              "anti-to-dsh-bridge 已被 DSH 侧主动熔断（mode=paused）。请在 DSH 会话中执行 /anti resume 后重试，不要绕道调用其他引擎。",
          },
        });
      }
      if (mode === MODE_READONLY && !isReadOnlyRoute(method, pathname)) {
        auditEntry.action = "gate:read-only";
        auditEntry.summary = `拒绝 ${method} ${pathname}（只读）`;
        return sendJson(res, 403, {
          ok: false,
          mode,
          error: {
            code: "bridge/read-only",
            message:
              "anti-to-dsh-bridge 当前为只读模式（mode=readonly），写操作已被 DSH 侧拒绝。请由用户在 DSH 会话中执行 /anti full 后再重试。",
          },
        });
      }

      // GET /sessions
      if (method === "GET" && pathname === "/sessions") {
        const cwdFilter = url.searchParams.get("cwd");
        const includeSubagents = url.searchParams.get("all") === "1";
        const listed = await ctx.sessionController.list({}, ac.signal);
        let items = listed?.items ?? [];
        if (!includeSubagents) {
          items = items.filter((s) => s.origin !== "subagent");
        }
        if (whitelistActive) {
          items = items.filter((s) => workspaceAllowed(s.cwd));
        }
        if (cwdFilter) {
          const want = normalizePathKey(cwdFilter);
          items = items.filter((s) => normalizePathKey(s.cwd) === want);
        }
        auditEntry.action = "sessions:list";
        auditEntry.cwd = cwdFilter ? normalizePathKey(cwdFilter) : null;
        auditEntry.summary = `列出 ${items.length} 个会话${whitelistActive ? "（已按白名单过滤）" : ""}`;
        return sendJson(res, 200, {
          ok: true,
          items,
          mode,
          allowedWorkspaces: whitelistActive ? [...whitelist] : [],
        });
      }

      // POST /sessions
      if (method === "POST" && pathname === "/sessions") {
        const body = await readJsonBody(req);
        const cwd = body.cwd ? path.resolve(body.cwd) : process.cwd();
        auditEntry.action = "sessions:create";
        auditEntry.cwd = cwd;
        auditEntry.summary = clampSummary(body.title || body.permission || "");
        if (!workspaceAllowed(cwd)) {
          return sendJson(res, 403, workspaceDeniedPayload(cwd, "创建会话的目标目录越界"));
        }
        let workspaceId = body.workspaceId;
        if (!workspaceId) {
          const wsResult = await ctx.workspaceController.create({ path: cwd });
          workspaceId = wsResult?.workspace?.workspaceId ?? wsResult?.workspace?.id;
          if (!workspaceId) {
            throw Object.assign(
              new Error(`failed to resolve workspaceId for cwd "${cwd}" — refusing to create an unattached orphan session`),
              { statusCode: 500, code: "workspace/resolve-failed" },
            );
          }
        }
        const createReq = {
          workspaceId,
          ...(body.agentPreset ? { agentPreset: body.agentPreset } : {}),
          ...(body.sessionId ? { sessionId: body.sessionId } : {}),
        };
        const created = await ctx.sessionController.create(createReq);
        const sessionId = created.sessionId;
        auditEntry.sessionId = sessionId;

        if (body.title && String(body.title).trim()) {
          try {
            await ctx.sessionController.rename({ sessionId, title: String(body.title).trim() });
          } catch (e) {
            log("warn", `rename failed for ${sessionId}: ${e?.message || e}`);
          }
        }
        let permissionResult = null;
        if (body.permission) {
          permissionResult = await runSlashCommand(sessionId, `/permission ${body.permission}`, ac.signal);
        }
        return sendJson(res, 200, {
          ok: true,
          sessionId,
          workspaceId: workspaceId || null,
          cwd,
          agentPreset: created.agentPreset || null,
          permission: permissionResult,
        });
      }

      // Routes under /sessions/:id/...
      const m = pathname.match(/^\/sessions\/([^/]+)(?:\/([^/]+))?$/);
      if (m) {
        const sessionId = decodeURIComponent(m[1]);
        const action = m[2] || "";
        auditEntry.sessionId = sessionId;
        auditEntry.action = action || "state";

        if (whitelistActive) {
          const sessionCwd = await resolveSessionCwd(sessionId);
          auditEntry.cwd = sessionCwd;
          if (!workspaceAllowed(sessionCwd)) {
            return sendJson(
              res,
              403,
              workspaceDeniedPayload(sessionCwd || sessionId, sessionCwd ? "会话工作区越界" : "无法确认该会话的工作区"),
            );
          }
        }

        // GET /sessions/:id/state
        if (method === "GET" && (action === "state" || action === "")) {
          const state = await ctx.sessionController.state({ sessionId }, ac.signal);
          auditEntry.summary = `running=${state?.running ?? "?"} cursor=${state?.cursor ?? "?"}`;
          return sendJson(res, 200, {
            ok: true,
            sessionId,
            state,
            pendingInputs: getPendingInputs(ctx, sessionId),
          });
        }

        // POST /sessions/:id/prompt
        if (method === "POST" && action === "prompt") {
          const body = await readJsonBody(req);
          const text = typeof body.text === "string" ? body.text : "";
          if (!text.trim()) {
            return sendJson(res, 400, { ok: false, error: { code: "bad-request", message: "text is required" } });
          }
          const promptMode = body.mode === "steer" ? "steer" : "queue";
          const requestId = body.requestId || crypto.randomUUID();
          auditEntry.summary = clampSummary(`${promptMode}: ${text}`);
          const beforeState = await ctx.sessionController.state({ sessionId }, ac.signal).catch(() => null);
          const result = await ctx.sessionController.prompt(
            {
              sessionId,
              requestId,
              content: [{ type: "text", text }],
              mode: promptMode,
            },
            ac.signal,
          );
          return sendJson(res, 200, {
            ok: true,
            sessionId,
            requestId,
            mode: promptMode,
            beforeCursor: beforeState?.cursor ?? -1,
            result,
          });
        }

        // POST /sessions/:id/command
        if (method === "POST" && action === "command") {
          const body = await readJsonBody(req);
          const line = typeof body.line === "string" ? body.line.trim() : "";
          if (!line.startsWith("/")) {
            return sendJson(res, 400, { ok: false, error: { code: "bad-request", message: "line must start with '/'" } });
          }
          // /anti is the operator's own gate console: it must never be reachable from the wire.
          if (/^\/anti(\s|$)/i.test(line)) {
            auditEntry.action = "command:forbidden";
            auditEntry.summary = clampSummary(line);
            return sendJson(res, 403, {
              ok: false,
              error: {
                code: "bridge/forbidden-command",
                message: "/anti 仅允许由用户在 DSH 聊天框中手动执行，禁止远程调用。",
              },
            });
          }
          auditEntry.summary = clampSummary(line);
          const outcome = await runSlashCommand(sessionId, line, ac.signal);
          return sendJson(res, 200, { ok: true, sessionId, outcome });
        }

        // POST /sessions/:id/rename
        if (method === "POST" && action === "rename") {
          const body = await readJsonBody(req);
          const title = typeof body.title === "string" ? body.title.trim() : "";
          if (!title) {
            return sendJson(res, 400, { ok: false, error: { code: "bad-request", message: "title is required" } });
          }
          auditEntry.summary = clampSummary(title);
          const result = await ctx.sessionController.rename({ sessionId, title });
          return sendJson(res, 200, { ok: true, sessionId, result });
        }

        // POST /sessions/:id/cancel
        if (method === "POST" && action === "cancel") {
          auditEntry.summary = "取消当前 turn";
          const result = await ctx.sessionController.cancel({ sessionId });
          return sendJson(res, 200, { ok: true, sessionId, result });
        }

        // POST /sessions/:id/wait
        if (method === "POST" && action === "wait") {
          const body = await readJsonBody(req);
          const waitReq = {
            sessionId,
            ...(body.timeoutMs !== undefined ? { timeoutMs: Number(body.timeoutMs) } : { timeoutMs: 300000 }),
            ...(body.afterSeq !== undefined ? { afterSeq: Number(body.afterSeq) } : {}),
            ...(body.maxMessages !== undefined ? { maxMessages: Number(body.maxMessages) } : { maxMessages: 50 }),
          };
          auditEntry.summary = `等待 timeoutMs=${waitReq.timeoutMs}`;
          const result = await ctx.sessionController.wait(waitReq, ac.signal);
          return sendJson(res, 200, { ok: true, sessionId, ...result });
        }

        // GET /sessions/:id/events
        if (method === "GET" && action === "events") {
          const maxMessages = Number(url.searchParams.get("maxMessages") || 30);
          const beforeSeqRaw = url.searchParams.get("beforeSeq");
          const throughSeqRaw = url.searchParams.get("throughSeq");
          const rawMode = url.searchParams.get("raw") === "1";
          const evReq = {
            address: { kind: "session", sessionId },
            maxMessages,
            ...(beforeSeqRaw !== null ? { beforeSeq: Number(beforeSeqRaw) } : {}),
            ...(throughSeqRaw !== null ? { throughSeq: Number(throughSeqRaw) } : {}),
          };
          const page = await ctx.sessionController.events(evReq, ac.signal);
          const rawList = Array.isArray(page?.records)
            ? page.records
            : Array.isArray(page?.events)
              ? page.events
              : [];
          const events = rawMode ? rawList : rawList.map(summarizeEvent);
          auditEntry.summary = `读取 ${events.length} 条事件`;
          return sendJson(res, 200, {
            ok: true,
            sessionId,
            cursor: page?.cursor,
            hasMore: page?.hasMore,
            events,
          });
        }

        // GET /sessions/:id/stream (NDJSON real-time event stream)
        if (method === "GET" && action === "stream") {
          const exitOnIdle = url.searchParams.get("exitOnIdle") === "1";
          const since = Number(url.searchParams.get("since") ?? -1);
          auditEntry.summary = `订阅事件流 exitOnIdle=${exitOnIdle} since=${since}`;

          res.writeHead(200, {
            "content-type": "application/x-ndjson; charset=utf-8",
            "cache-control": "no-store",
            "x-accel-buffering": "no",
          });
          streamResponses.add(res);

          // declared up front so cleanup() never touches an uninitialised binding
          let disposeSessionEv = null;
          let disposeStatus = null;
          let disposeError = null;

          const writeLine = (obj) => {
            if (!res.writableEnded) res.write(JSON.stringify(obj) + "\n");
          };

          const finish = (reason) => {
            if (!ac.signal.aborted) ac.abort();
            writeLine({ type: "bridge/done", sessionId, reason });
            if (!res.writableEnded) res.end();
          };

          const emittedSeqs = new Set();
          let sawRunning = false;
          let sawTurnEnd = false;
          let idleTimer = null;

          // Keep-alive heartbeat so intermediaries/clients don't drop long streams
          const heartbeat = setInterval(() => {
            writeLine({ type: "bridge/ping", time: Date.now() });
          }, 15000);

          const cleanup = () => {
            clearInterval(heartbeat);
            if (idleTimer) clearTimeout(idleTimer);
            disposeSessionEv?.();
            disposeStatus?.();
            disposeError?.();
            streamResponses.delete(res);
          };

          res.on("close", cleanup);

          const emitSessionEvent = (rawEvent) => {
            const event = unwrapRecord(rawEvent);
            if (!event) return;
            if (typeof event.seq === "number") {
              if (event.seq <= since || emittedSeqs.has(event.seq)) return;
              emittedSeqs.add(event.seq);
            }
            if (idleTimer) {
              clearTimeout(idleTimer);
              idleTimer = null;
            }
            const summary = summarizeEvent(event);
            writeLine({ type: "session/event", sessionId, event: summary });
            if (event.type === "turn/start") sawRunning = true;
            if (event.type === "turn/end") sawTurnEnd = true;
            if (exitOnIdle && event.type === "turn/end") {
              idleTimer = setTimeout(async () => {
                try {
                  const st = await ctx.sessionController.state({ sessionId }, new AbortController().signal);
                  if (!st.running && (!st.queue || st.queue.length === 0)) {
                    cleanup();
                    finish(event.data?.reason?.kind || "completed");
                  }
                } catch {
                  cleanup();
                  finish(event.data?.reason?.kind || "completed");
                }
              }, 600);
            }
            if (exitOnIdle && event.type === "approval/asked") {
              cleanup();
              finish("approval-required");
            }
          };

          // Listen to live session events directly on the Cordis bus for zero latency
          disposeSessionEv = ctx.on("session/event", (session, event) => {
            if (!session || session.id !== sessionId) return;
            emitSessionEvent(event);
          });

          disposeStatus = ctx.on("agent/status", ({ agent, status }) => {
            if (!agent || agent.id !== sessionId) return;
            writeLine({ type: "agent/status", sessionId, status });
            if (status === "running") sawRunning = true;
            if (exitOnIdle && sawRunning && status === "idle") {
              if (idleTimer) clearTimeout(idleTimer);
              idleTimer = setTimeout(async () => {
                try {
                  const st = await ctx.sessionController.state({ sessionId }, new AbortController().signal);
                  if (!st.running && (!st.queue || st.queue.length === 0)) {
                    cleanup();
                    finish("idle");
                  }
                } catch {
                  cleanup();
                  finish("idle");
                }
              }, 800);
            }
          });

          disposeError = ctx.on("agent/error", ({ agent, error }) => {
            if (!agent || agent.id !== sessionId) return;
            writeLine({ type: "agent/error", sessionId, error: error?.message || String(error) });
          });

          // Emit initial state snapshot and replay any events already committed after `since`
          const initState = await ctx.sessionController.state({ sessionId }, ac.signal).catch(() => null);
          writeLine({
            type: "bridge/ready",
            sessionId,
            mode,
            state: initState,
            pendingInputs: getPendingInputs(ctx, sessionId),
          });
          if (initState?.running) sawRunning = true;
          if (since >= -1 && initState && typeof initState.cursor === "number" && initState.cursor > since) {
            try {
              const page = await ctx.sessionController.events(
                { address: { kind: "session", sessionId }, maxMessages: 50 },
                ac.signal,
              );
              const list = Array.isArray(page?.records) ? page.records : (page?.events ?? []);
              for (const ev of list) {
                emitSessionEvent(ev);
              }
            } catch {
              // ignore replay read error
            }
          }
          if (exitOnIdle && initState?.pendingInput?.length > 0) {
            cleanup();
            finish("input-required");
          } else if (
            exitOnIdle &&
            sawTurnEnd &&
            initState &&
            !initState.running &&
            (!initState.queue || initState.queue.length === 0)
          ) {
            cleanup();
            finish("completed");
          }
          return;
        }
      }

      return sendJson(res, 404, {
        ok: false,
        error: { code: "not-found", message: `unknown route: ${method} ${pathname}` },
      });
    } catch (err) {
      const statusCode = err?.statusCode || (err?.code === "session/not-found" ? 404 : 500);
      return sendJson(res, statusCode, { ok: false, error: formatError(err) });
    }
  });

  server.on("error", (err) => {
    log("error", `HTTP server error on ${host}:${port}: ${err?.message || err}`);
  });

  server.listen(port, host, () => {
    try {
      fs.writeFileSync(
        stateFile,
        JSON.stringify(
          {
            plugin: PLUGIN_ID,
            version: PLUGIN_VERSION,
            host,
            port,
            pid: process.pid,
            mode,
            allowedWorkspaces: [...whitelist],
            startedAt: new Date(startedAt).toISOString(),
          },
          null,
          2,
        ),
        "utf8",
      );
    } catch {
      // non-fatal
    }
    log("info", `listening on http://${host}:${port} (mode=${mode})`);
  });

  /* ---------------- dispose: close streams fast, drop sockets ---------------- */
  ctx.on("dispose", () => {
    if (disposing) return;
    disposing = true;
    log("info", "dispose: closing active streams and connections");

    closeAllStreams("dispose");

    try {
      server.closeAllConnections?.();
    } catch {
      // ignore
    }
    try {
      server.close();
    } catch {
      // ignore
    }

    try {
      if (fs.existsSync(stateFile)) {
        const st = JSON.parse(fs.readFileSync(stateFile, "utf8"));
        if (Number(st?.pid) === process.pid) fs.rmSync(stateFile, { force: true });
      }
    } catch {
      // ignore
    }
  });
}
