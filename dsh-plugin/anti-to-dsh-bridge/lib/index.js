import http from "node:http";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import z from "@deepseek-ai/schemastery";

export const name = "anti-to-dsh-bridge";
export const inject = ["sessionController", "workspaceController"];

export const PLUGIN_ID = "anti-to-dsh-bridge";
export const PLUGIN_VERSION = "3.4.0";

export const Config = z.object({
  mode: z
    .union(["full", "readonly", "paused"])
    .default("full")
    .description("默认闸门模式：full(全权) / readonly(只读) / paused(熔断)，修改后立即生效")
    .volatile(),
  allowedWorkspaces: z
    .array(z.string())
    .default([])
    .description("允许 Antigravity 访问的工作区绝对路径白名单（空数组表示不限制，修改后立即生效）")
    .volatile(),
  auditLog: z
    .boolean()
    .default(true)
    .description("是否记录操作审计日志到 ~/.dsh/anti-to-dsh-audit.jsonl（修改后立即生效）")
    .volatile(),
  host: z
    .string()
    .default("127.0.0.1")
    .description("监听地址（强烈建议仅保留 127.0.0.1；修改后需重启桌面版生效）")
    .volatile(),
  port: z
    .natural()
    .min(1024)
    .max(65535)
    .default(3089)
    .description("本地桥接端口（修改后需重启桌面版生效）")
    .volatile(),
});

const DEFAULT_HOST = "127.0.0.1";
const DEFAULT_PORT = 3089;
const MAX_BODY_BYTES = 10 * 1024 * 1024;
const MAX_AUDIT_BYTES = 5 * 1024 * 1024;
const SUMMARY_LIMIT = 240;
const COMMAND_PREVIEW_LIMIT = 500;
const RECENT_CALLS_MAX = 256;
const CWD_CACHE_TTL_MS = 3000;
const CWD_CACHE_MAX = 512;

const MODE_FULL = "full";
const MODE_READONLY = "readonly";
const MODE_PAUSED = "paused";
const MODES = [MODE_FULL, MODE_READONLY, MODE_PAUSED];

const SESSION_ACTIVITY_MAX = 512;
const ACTIVITY_WRITE_TOOLS = new Set([
  "write",
  "edit",
  "apply_patch",
  "write_file",
  "edit_file",
  "create_file",
  "ops_write_file",
  "ops_edit_file",
  "ops_create_file",
  "ops_apply_patch",
]);
const ACTIVITY_COMMAND_TOOLS = new Set(["pwsh", "bash", "ops_bash", "run_code"]);

function activityPhaseForEvent(ev) {
  if (!ev || typeof ev !== "object") return null;
  switch (ev.type) {
    case "turn/start":
      return "thinking";
    case "assistant/message":
      return "summarizing";
    case "tool/call": {
      const toolName = ev.data?.name;
      if (toolName === "ask_user_question") return "waiting-question";
      if (ACTIVITY_WRITE_TOOLS.has(toolName)) return "editing";
      if (ACTIVITY_COMMAND_TOOLS.has(toolName)) return "verifying";
      return "thinking";
    }
    case "ask_user_question":
      return "waiting-question";
    case "approval/asked":
      return "waiting-approval";
    case "turn/end":
      return "idle";
    default:
      return null;
  }
}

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
  const out = {
    code: err.code || err.name || "internal",
    message: err.message || String(err),
  };
  if (Array.isArray(err.supportedEfforts)) {
    out.supportedEfforts = err.supportedEfforts;
  }
  return out;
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

function parseQuestionsArg(args) {
  let parsed = args;
  if (typeof parsed === "string") {
    try {
      parsed = JSON.parse(parsed);
    } catch {
      return null;
    }
  }
  if (!parsed || typeof parsed !== "object") return null;
  const questions = parsed.questions ?? parsed.arguments?.questions;
  return Array.isArray(questions) ? questions : null;
}

function pendingHasQuestion(pending) {
  if (!pending) return false;
  try {
    return JSON.stringify(pending).toLowerCase().includes("question");
  } catch {
    return false;
  }
}

function pendingHasApproval(pending) {
  if (!pending) return false;
  try {
    return JSON.stringify(pending).toLowerCase().includes("approval");
  } catch {
    return false;
  }
}

/** callId -> { name, command }，供 approval/asked 自身不带参数时回填 command。 */
const recentCalls = new Map();
/** sessionId -> 最近一条尚未 approval/decided 或 turn/end 的 approval/asked。 */
const pendingApprovals = new Map();

function firstPreviewSource(...values) {
  for (const value of values) {
    if (value === undefined || value === null) continue;
    if (typeof value === "string" && !value.trim()) continue;
    return value;
  }
  return undefined;
}

function previewCommand(value) {
  if (value === undefined || value === null) return null;
  let text;
  if (typeof value === "string") text = value;
  else {
    try {
      text = JSON.stringify(value);
    } catch {
      text = String(value);
    }
  }
  if (typeof text !== "string") return null;
  const flat = text.trim();
  if (!flat) return null;
  return flat.length > COMMAND_PREVIEW_LIMIT ? flat.slice(0, COMMAND_PREVIEW_LIMIT) : flat;
}

function rememberCall(callId, name, command) {
  if (callId === undefined || callId === null || callId === "") return;
  const key = String(callId);
  if (recentCalls.has(key)) recentCalls.delete(key);
  recentCalls.set(key, { name: name ?? null, command: command ?? null });
  while (recentCalls.size > RECENT_CALLS_MAX) {
    const oldest = recentCalls.keys().next().value;
    recentCalls.delete(oldest);
  }
}

function lookupRecentCommand(callId) {
  if (callId === undefined || callId === null || callId === "") return null;
  return recentCalls.get(String(callId))?.command ?? null;
}

function rememberApproval(sessionId, summary) {
  if (!sessionId) return;
  pendingApprovals.set(String(sessionId), {
    id: summary?.id ?? null,
    toolName: summary?.toolName ?? null,
    callId: summary?.callId ?? null,
    command: summary?.command ?? null,
    reason: summary?.reason ?? null,
  });
}

function clearApproval(sessionId) {
  if (!sessionId) return;
  pendingApprovals.delete(String(sessionId));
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
  if (!d || typeof d !== "object") {
    if (ev.type === "approval/asked") out.command = lookupRecentCommand(ev.callId ?? ev.id) ?? null;
    return out;
  }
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
      const usage = d.usage ?? d.message?.usage;
      if (usage) out.usage = usage;
      break;
    }
    case "tool/call": {
      out.callId = d.callId;
      out.name = d.name;
      out.arguments = d.arguments;
      const command = previewCommand(
        firstPreviewSource(d.arguments, d.command, d.input, d.toolInput, d.params),
      );
      rememberCall(d.callId, d.name, command);
      if (d.name === "ask_user_question") {
        const questions = parseQuestionsArg(d.arguments);
        if (questions) out.questions = questions;
      }
      break;
    }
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
    case "approval/asked": {
      out.id = d.id;
      out.toolName = d.toolName;
      out.callId = d.callId;
      out.reason = d.reason;
      let command = previewCommand(
        firstPreviewSource(d.command, d.arguments, d.input, d.toolInput, d.params),
      );
      if (!command) command = lookupRecentCommand(d.callId);
      out.command = command ?? null;
      break;
    }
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

function digPending(event, key) {
  if (!event || typeof event !== "object") return undefined;
  if (event[key] !== undefined && event[key] !== null) return event[key];
  const data = event.data;
  if (data && typeof data === "object" && data[key] !== undefined && data[key] !== null) return data[key];
  return undefined;
}

function classifyPendingType(event) {
  let blob = "";
  try {
    blob = typeof event === "string" ? event : JSON.stringify(event);
  } catch {
    blob = String(event ?? "");
  }
  const lower = blob.toLowerCase();
  if (lower.includes("approval")) return "approval";
  if (lower.includes("question")) return "question";
  return "other";
}

function structurePendingEntry(entry) {
  const event = entry && typeof entry === "object" && "event" in entry ? entry.event : entry;
  const sessionId = String(entry?.sessionId ?? entry?.agentId ?? "");
  const type = classifyPendingType(event);
  const out = { type, event, sessionId };
  const id = digPending(event, "id");
  const toolName = digPending(event, "toolName") ?? digPending(event, "name");
  const callId = digPending(event, "callId");
  const reason = digPending(event, "reason");
  let command = previewCommand(
    firstPreviewSource(
      digPending(event, "command"),
      digPending(event, "arguments"),
      digPending(event, "input"),
      digPending(event, "toolInput"),
      digPending(event, "params"),
    ),
  );
  if (!command && callId !== undefined) command = lookupRecentCommand(callId);
  if (id !== undefined) out.id = id;
  if (toolName !== undefined) out.toolName = toolName;
  if (callId !== undefined) out.callId = callId;
  if (command) out.command = command;
  if (reason !== undefined) out.reason = reason;
  const lacks =
    out.id === undefined &&
    out.toolName === undefined &&
    out.callId === undefined &&
    !out.command &&
    out.reason === undefined;
  if (sessionId && (type === "approval" || (type === "other" && lacks))) {
    const cached = pendingApprovals.get(sessionId);
    if (cached) {
      if (out.id === undefined && cached.id != null) out.id = cached.id;
      if (out.toolName === undefined && cached.toolName != null) out.toolName = cached.toolName;
      if (out.callId === undefined && cached.callId != null) out.callId = cached.callId;
      if (!out.command && cached.command) out.command = cached.command;
      if (out.reason === undefined && cached.reason != null) out.reason = cached.reason;
    }
  }
  return out;
}

function structurePendingInputs(entries) {
  if (!Array.isArray(entries)) return [];
  return entries.map((entry) => structurePendingEntry(entry && typeof entry === "object" ? entry : { event: entry }));
}

function entryHasPending(value) {
  if (value == null) return false;
  if (Array.isArray(value)) return value.length > 0;
  if (typeof value === "string") return value.trim().length > 0;
  if (typeof value === "object") return Object.keys(value).length > 0;
  return Boolean(value);
}

function normalizePendingInput(value) {
  if (Array.isArray(value)) return value;
  if (value == null || value === "") return [];
  return [value];
}

function sessionRecency(session) {
  const keys = ["updatedAt", "lastActiveAt", "lastActivityAt", "mtime", "createdAt"];
  for (const key of keys) {
    const value = session?.[key];
    if (typeof value === "number" && Number.isFinite(value)) return value;
    if (typeof value === "string") {
      const parsed = Date.parse(value);
      if (!Number.isNaN(parsed)) return parsed;
    }
  }
  return null;
}

function takeRecentSessions(list, limit) {
  const scored = list.map((session, index) => ({ session, index, at: sessionRecency(session) }));
  const anyTime = scored.some((row) => row.at !== null);
  if (!anyTime) return list.slice(0, limit);
  scored.sort((a, b) => {
    const av = a.at ?? -1;
    const bv = b.at ?? -1;
    if (bv !== av) return bv - av;
    return a.index - b.index;
  });
  return scored.slice(0, limit).map((row) => row.session);
}

/**
 * Routes that stay reachable while the gate is in `readonly`.
 * GET /health is handled before the gate and is always reachable.
 */
function isReadOnlyRoute(method, pathname) {
  // 批量状态是只读查询，readonly 下放行；paused 在闸门更早处仍返回 423。
  if (method === "POST" && pathname === "/sessions/states") return true;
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

function readCfg(val, fallback) {
  const raw = val && typeof val === "object" && typeof val.get === "function" ? val.get() : val;
  return raw === undefined ? fallback : raw;
}

export function apply(ctx, config = {}) {
  const host = String(readCfg(config.host, "") || process.env.DSH_BRIDGE_HOST || DEFAULT_HOST);
  const port = Number(readCfg(config.port, 0) || process.env.DSH_BRIDGE_PORT || DEFAULT_PORT);
  // Configured host/port (pending restart) vs. the values the HTTP server actually bound to.
  let pendingHost = host;
  let pendingPort = port;
  let restartRequired = false;
  const dshHome = process.env.DSH_HOME || path.join(os.homedir(), ".dsh");

  const tokenFile = readCfg(config.tokenFile, "") || path.join(dshHome, TOKEN_FILE_NAME);
  const controlFile = readCfg(config.controlFile, "") || path.join(dshHome, CONTROL_FILE_NAME);
  const auditFile = readCfg(config.auditFile, "") || path.join(dshHome, AUDIT_FILE_NAME);
  const stateFile = path.join(dshHome, STATE_FILE_NAME);

  let auditEnabled = readCfg(config.auditLog, true) !== false;
  let whitelist = normalizeWhitelist(readCfg(config.allowedWorkspaces, []));
  let whitelistActive = whitelist.length > 0;

  let currentToken = ensureToken(tokenFile);

  const rawConfiguredMode = readCfg(config.mode, "");
  const configuredMode = typeof rawConfiguredMode === "string" ? rawConfiguredMode.trim().toLowerCase() : "";
  let configuredEffective = MODES.includes(configuredMode) ? configuredMode : MODE_FULL;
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
  /** sessionId -> { lastEventType, lastActivityAt, lastToolName, phase } (LRU, max 512) */
  const sessionActivity = new Map();
  let disposeApprovalWatch = null;

  function touchSessionActivity(sessionId, ev) {
    const key = String(sessionId);
    const prev = sessionActivity.get(key) || {};
    const nextPhase = activityPhaseForEvent(ev);
    const next = {
      lastEventType: ev?.type ?? prev.lastEventType ?? null,
      lastActivityAt: new Date().toISOString(),
      lastToolName: ev?.type === "tool/call" ? (ev.data?.name ?? null) : (prev.lastToolName ?? null),
      phase: nextPhase ?? prev.phase ?? null,
    };
    if (sessionActivity.has(key)) sessionActivity.delete(key);
    sessionActivity.set(key, next);
    while (sessionActivity.size > SESSION_ACTIVITY_MAX) {
      const oldest = sessionActivity.keys().next().value;
      if (oldest === undefined) break;
      sessionActivity.delete(oldest);
    }
  }

  function sessionActivityFields(sessionId, running, pendingInput) {
    const act = sessionActivity.get(String(sessionId));
    let phase;
    if (running === false) phase = "idle";
    else if (pendingHasApproval(pendingInput)) phase = "waiting-approval";
    else if (pendingHasQuestion(pendingInput)) phase = "waiting-question";
    else phase = act?.phase || "thinking";
    return {
      phase,
      lastEventType: act?.lastEventType ?? null,
      lastActivityAt: act?.lastActivityAt ?? null,
      lastToolName: act?.lastToolName ?? null,
    };
  }

  const log = (level, msg) => {
    try {
      ctx.logger?.[level]?.(`[anti-to-dsh-bridge] ${msg}`);
    } catch {
      // ignore logger errors
    }
  };

  disposeApprovalWatch = ctx.on?.("session/event", (session, event) => {
    try {
      const sid = session?.id ?? session?.sessionId;
      if (!sid || !event) return;
      const ev = unwrapRecord(event);
      if (!ev || typeof ev !== "object" || !ev.type) return;
      touchSessionActivity(sid, ev);
      const summary = summarizeEvent(ev);
      if (ev.type === "approval/asked") rememberApproval(sid, summary);
      else if (ev.type === "approval/decided" || ev.type === "turn/end") clearApproval(sid);
    } catch {
      // cache updates must never break the bus
    }
  });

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
    if (m === MODE_READONLY) return `${MODE_READONLY}（只读：仅放行查询、事件流与 POST /sessions/states，其它写操作返回 403）`;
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

  /* ---------------- session model / reasoning effort ---------------- */

  async function resolveSessionAgent(sessionId) {
    const resolved = await ctx.sessionController.resolveAgent(sessionId);
    if (!resolved || (typeof resolved === "object" && "error" in resolved && resolved.error)) {
      throw resolved?.error || new Error(`cannot resolve agent for session "${sessionId}"`);
    }
    return resolved.agent ?? resolved;
  }

  async function readCurrentModelSelection(agent, sessionId, signal) {
    let provider = null;
    let model = null;
    let reasoningEffort;
    try {
      const current = await agent?.model?.current?.();
      if (current && typeof current === "object") {
        provider = current.provider ?? provider;
        model = current.model ?? model;
        if (current.reasoningEffort !== undefined) reasoningEffort = current.reasoningEffort;
      }
    } catch {
      // ignore and fall through to defaults
    }
    if (!provider || !model) {
      try {
        const defSvc = ctx.get?.("agentDefaultModel") ?? ctx.agentDefaultModel;
        const def = await (defSvc?.currentSelection?.() ?? defSvc?.getSelection?.());
        if (def && typeof def === "object") {
          provider = provider ?? def.provider ?? null;
          model = model ?? def.model ?? null;
          if (reasoningEffort === undefined && def.reasoningEffort !== undefined) {
            reasoningEffort = def.reasoningEffort;
          }
        }
      } catch {
        // ignore
      }
    }
    if (!provider || !model) {
      try {
        const listed = await ctx.sessionController.list({}, signal ?? new AbortController().signal);
        const item = (listed?.items ?? []).find((s) => String(s.sessionId) === String(sessionId));
        const sel = item?.projections?.values?.modelSelection;
        const picked = sel?.next ?? sel?.lastUsed ?? sel;
        if (picked && typeof picked === "object") {
          provider = provider ?? picked.provider ?? null;
          model = model ?? picked.model ?? null;
          if (reasoningEffort === undefined && picked.reasoningEffort !== undefined) {
            reasoningEffort = picked.reasoningEffort;
          }
        }
      } catch {
        // ignore
      }
    }
    return { provider, model, reasoningEffort };
  }

  async function resolveSupportedEfforts(provider, model, signal) {
    if (!provider || !model) return null;
    try {
      const llm = ctx.get?.("llm");
      if (!llm || typeof llm.resolveModelInfo !== "function") return null;
      const info = await llm.resolveModelInfo(provider, model, signal);
      const out = [];
      const add = (value) => {
        if (typeof value === "string" && value && !out.includes(value)) out.push(value);
      };
      const efforts = info?.reasoning?.efforts;
      if (Array.isArray(efforts)) {
        for (const e of efforts) {
          add(typeof e === "string" ? e : e?.id);
        }
      }
      if (out.length === 0 && info?.reasoningEfforts && typeof info.reasoningEfforts === "object") {
        for (const key of Object.keys(info.reasoningEfforts)) add(key);
      }
      return out;
    } catch {
      return null;
    }
  }

  async function setSessionModel(sessionId, body, signal) {
    const reasoningEffort = body.reasoningEffort;
    let provider = typeof body.provider === "string" ? body.provider.trim() : "";
    let model = typeof body.model === "string" ? body.model.trim() : "";
    if (reasoningEffort === undefined && !provider && !model) {
      throw Object.assign(new Error("reasoningEffort or provider+model is required"), {
        statusCode: 400,
        code: "bad-request",
      });
    }
    if ((provider && !model) || (!provider && model)) {
      throw Object.assign(new Error("provider and model must be provided together"), {
        statusCode: 400,
        code: "bad-request",
      });
    }
    const agent = await resolveSessionAgent(sessionId);
    if (!provider || !model) {
      const current = await readCurrentModelSelection(agent, sessionId, signal);
      if (!provider) provider = current.provider || "";
      if (!model) model = current.model || "";
    }
    if (!provider || !model) {
      throw Object.assign(new Error("cannot resolve current provider/model for this session"), {
        statusCode: 400,
        code: "bad-request",
      });
    }
    const selected = {
      provider,
      model,
      ...(reasoningEffort !== undefined ? { reasoningEffort } : {}),
    };
    const llm = ctx.get?.("llm");
    if (typeof llm?.resolveCallConfig === "function") {
      try {
        await llm.resolveCallConfig(selected);
      } catch (err) {
        const msg = String(err?.message || "");
        if (err?.code === "UNSUPPORTED_REASONING_EFFORT" || msg.includes("UNSUPPORTED_REASONING_EFFORT")) {
          const supported = (await resolveSupportedEfforts(provider, model, signal)) ?? [];
          const effortLabel = reasoningEffort !== undefined ? String(reasoningEffort) : "(default)";
          const options = supported.length > 0 ? supported.join(", ") : "（无可用档位信息）";
          throw Object.assign(
            new Error(`模型不支持 reasoningEffort=${effortLabel}；可选档位: ${options}`),
            { statusCode: 400, code: "bridge/unsupported-effort", supportedEfforts: supported },
          );
        }
        throw err;
      }
    }
    if (!agent?.model || typeof agent.model.select !== "function") {
      throw Object.assign(new Error("agent.model.select is unavailable"), { statusCode: 501 });
    }
    const result = await agent.model.select(selected);
    let savedDefault = false;
    if (body.saveDefault === true) {
      const defaultModel = ctx.get?.("agentDefaultModel");
      if (typeof defaultModel?.saveSelection === "function") {
        await defaultModel.saveSelection(selected);
        savedDefault = true;
      }
    }
    return { selected, result: result ?? null, savedDefault };
  }

  function syncLiveConfig() {
    try {
      const nextAudit = readCfg(config.auditLog, true) !== false;
      if (nextAudit !== auditEnabled) {
        auditEnabled = nextAudit;
        log("info", `live config: auditLog -> ${auditEnabled}`);
      }
      const nextWhitelist = normalizeWhitelist(readCfg(config.allowedWorkspaces, []));
      if (JSON.stringify(nextWhitelist) !== JSON.stringify(whitelist)) {
        whitelist = nextWhitelist;
        whitelistActive = whitelist.length > 0;
        log("info", `live config: allowedWorkspaces -> ${whitelist.length} entries`);
      }
      const rawNextMode = readCfg(config.mode, "");
      const nextModeStr = typeof rawNextMode === "string" ? rawNextMode.trim().toLowerCase() : "";
      if (MODES.includes(nextModeStr) && nextModeStr !== configuredEffective) {
        configuredEffective = nextModeStr;
        setMode(nextModeStr, "settings-ui");
      }
    } catch {
      // ignore live config sync errors
    }
  }

  ctx.on("settings/document-updated", (ns) => {
    if (!ns || ns === PLUGIN_ID) syncLiveConfig();
  });
  ctx.on("app-boot/config-reload", () => {
    syncLiveConfig();
  });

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

  /* ---------------- plugin-manager settings bridge ---------------- */

  const SETTINGS_BRIDGE_PREFIX = "/api/anti-to-dsh-bridge";

  function isSettingsBridgeRequestAllowed(req) {
    const hostHeader = req.headers?.host;
    if (typeof hostHeader !== "string" || !hostHeader) return false;
    if (req.headers["sec-fetch-site"] === "cross-site") return false;
    const origin = req.headers.origin;
    if (origin !== undefined) {
      try {
        if (new URL(origin).host !== hostHeader) return false;
      } catch {
        return false;
      }
    }
    const remote = req.socket?.remoteAddress || "";
    return remote === "127.0.0.1" || remote === "::1" || remote === "::ffff:127.0.0.1";
  }

  function settingsConfigPayload() {
    return {
      ok: true,
      plugin: PLUGIN_ID,
      version: PLUGIN_VERSION,
      hostVersion: detectHostVersion(),
      host: pendingHost,
      port: pendingPort,
      listeningHost: host,
      listeningPort: port,
      restartRequired,
      pid: process.pid,
      mode,
      modeUpdatedAt,
      modeUpdatedBy,
      allowedWorkspaces: [...whitelist],
      auditLog: auditEnabled,
      auditFile,
      lastRequestAt,
      activeStreams: streamResponses.size,
    };
  }

  async function persistSettingsPatch(patch, ops) {
    try {
      const settings = ctx.get?.("settings") ?? ctx.settings;
      if (settings && typeof settings.mutate === "function") {
        await settings.mutate(PLUGIN_ID, ops);
        return { persisted: true, persistedVia: "settings.mutate" };
      }
      if (settings && typeof settings.update === "function") {
        await settings.update(PLUGIN_ID, patch);
        return { persisted: true, persistedVia: "settings.update" };
      }
      return {
        persisted: false,
        persistedVia: null,
        message: "settings 服务不可用：改动已写入内存态，重启后会丢失",
      };
    } catch (err) {
      return {
        persisted: false,
        persistedVia: null,
        message: "写入 profile 配置失败：" + (err?.message || String(err)) + "（改动已在内存态生效）",
      };
    }
  }

  async function applySettingsPatch(body) {
    if (!body || typeof body !== "object" || Array.isArray(body)) {
      return { status: 400, data: { ok: false, error: { code: "bad-request", message: "invalid JSON body" } } };
    }
    const patch = {};
    const ops = [];
    if (body.mode !== undefined) {
      const nextMode = typeof body.mode === "string" ? body.mode.trim().toLowerCase() : "";
      if (!MODES.includes(nextMode)) {
        return {
          status: 400,
          data: { ok: false, error: { code: "bad-request", message: "mode must be one of: " + MODES.join(" | ") } },
        };
      }
      patch.mode = nextMode;
      ops.push({ op: "set", path: ["mode"], value: nextMode });
    }
    if (body.allowedWorkspaces !== undefined) {
      if (!Array.isArray(body.allowedWorkspaces) || body.allowedWorkspaces.some((item) => typeof item !== "string")) {
        return {
          status: 400,
          data: { ok: false, error: { code: "bad-request", message: "allowedWorkspaces must be an array of strings" } },
        };
      }
      const cleaned = body.allowedWorkspaces.map((item) => item.trim()).filter(Boolean);
      patch.allowedWorkspaces = cleaned;
      ops.push({ op: "set", path: ["allowedWorkspaces"], value: cleaned });
    }
    if (body.auditLog !== undefined) {
      if (typeof body.auditLog !== "boolean") {
        return { status: 400, data: { ok: false, error: { code: "bad-request", message: "auditLog must be a boolean" } } };
      }
      patch.auditLog = body.auditLog;
      ops.push({ op: "set", path: ["auditLog"], value: body.auditLog });
    }
    if (body.host !== undefined) {
      const nextHost = typeof body.host === "string" ? body.host.trim() : "";
      if (!nextHost || /\s/.test(nextHost)) {
        return { status: 400, data: { ok: false, error: { code: "bad-request", message: "host must be a non-empty string without whitespace" } } };
      }
      patch.host = nextHost;
      ops.push({ op: "set", path: ["host"], value: nextHost });
    }
    if (body.port !== undefined) {
      const nextPort = Number(body.port);
      if (!Number.isInteger(nextPort) || nextPort < 1024 || nextPort > 65535) {
        return { status: 400, data: { ok: false, error: { code: "bad-request", message: "port must be an integer within 1024-65535" } } };
      }
      patch.port = nextPort;
      ops.push({ op: "set", path: ["port"], value: nextPort });
    }
    if (ops.length === 0) {
      return { status: 400, data: { ok: false, error: { code: "bad-request", message: "no config field to update" } } };
    }

    // Hot-apply to memory state first so the change is effective even if persistence fails.
    const changed = Object.keys(patch);
    if (patch.mode !== undefined && (patch.mode !== configuredEffective || patch.mode !== mode)) {
      configuredEffective = patch.mode;
      setMode(patch.mode, "settings-ui");
    }
    if (patch.allowedWorkspaces !== undefined) {
      whitelist = normalizeWhitelist(patch.allowedWorkspaces);
      whitelistActive = whitelist.length > 0;
    }
    if (patch.auditLog !== undefined) auditEnabled = patch.auditLog;
    if (patch.host !== undefined) pendingHost = patch.host;
    if (patch.port !== undefined) pendingPort = patch.port;
    restartRequired = pendingHost !== host || pendingPort !== port;

    const persist = await persistSettingsPatch(patch, ops);
    return {
      status: 200,
      data: {
        ...settingsConfigPayload(),
        persisted: persist.persisted,
        persistedVia: persist.persistedVia,
        changed,
        message: persist.persisted ? "配置已保存" : persist.message,
      },
    };
  }

  ctx.inject(["webServer"], (sctx) => {
    try {
      const webServer = sctx.get?.("webServer") ?? sctx.webServer;
      if (!webServer || typeof webServer.register !== "function") {
        log("warn", "webServer service unavailable; plugin settings routes were not registered");
        return;
      }
      const guard = (req, res, method) => {
        if (!isSettingsBridgeRequestAllowed(req)) {
          sendJson(res, 403, { ok: false, error: { code: "forbidden", message: "requests must come from the local host and same origin" } });
          return false;
        }
        const actual = (req.method || "GET").toUpperCase();
        if (actual !== method) {
          sendJson(res, 405, { ok: false, error: { code: "method-not-allowed", message: "method not allowed: " + actual } });
          return false;
        }
        return true;
      };
      const routes = [
        {
          kind: "exact",
          path: SETTINGS_BRIDGE_PREFIX + "/config",
          handler: async (req, res) => {
            try {
              const method = (req.method || "GET").toUpperCase();
              if (method === "GET") {
                if (!guard(req, res, "GET")) return;
                return sendJson(res, 200, settingsConfigPayload());
              }
              if (method === "POST") {
                if (!guard(req, res, "POST")) return;
                const body = await readJsonBody(req);
                const result = await applySettingsPatch(body);
                return sendJson(res, result.status, result.data);
              }
              return sendJson(res, 405, { ok: false, error: { code: "method-not-allowed", message: "method not allowed: " + method } });
            } catch (err) {
              return sendJson(res, err?.statusCode || 500, { ok: false, error: formatError(err) });
            }
          },
        },
        {
          kind: "exact",
          path: SETTINGS_BRIDGE_PREFIX + "/rotate-token",
          handler: async (req, res) => {
            try {
              if (!guard(req, res, "POST")) return;
              return sendJson(res, 200, { ok: true, message: rotateToken() });
            } catch (err) {
              return sendJson(res, err?.statusCode || 500, { ok: false, error: formatError(err) });
            }
          },
        },
      ];
      for (const route of routes) {
        sctx.effect(() => webServer.register(route), "anti-to-dsh-bridge: " + route.path);
      }
      log("info", "plugin settings routes registered under " + SETTINGS_BRIDGE_PREFIX);
    } catch (err) {
      log("warn", "settings bridge registration failed: " + (err?.message || err));
    }
  });

  /* ---------------- HTTP server ---------------- */

  let cachedHostVersion;
  function detectHostVersion() {
    if (cachedHostVersion !== undefined) return cachedHostVersion;
    try {
      const runtimeVer = ctx.get?.("runtime")?.version;
      if (typeof runtimeVer === "string" && runtimeVer.trim()) {
        cachedHostVersion = runtimeVer.trim();
        return cachedHostVersion;
      }
    } catch {
      // ignore
    }
    try {
      const entries = ctx.get?.("pluginPackages")?.resolution?.entries;
      if (Array.isArray(entries)) {
        const boot = entries.find(
          (e) => e && e.scope === "installation" && e.name === "@deepseek-ai/dsh-app-boot",
        );
        if (boot?.version) {
          cachedHostVersion = String(boot.version);
          return cachedHostVersion;
        }
        if (boot?.packageDir) {
          const pkg = JSON.parse(fs.readFileSync(path.join(boot.packageDir, "package.json"), "utf8"));
          if (pkg?.version) {
            cachedHostVersion = String(pkg.version);
            return cachedHostVersion;
          }
        }
      }
    } catch {
      // ignore
    }
    cachedHostVersion = process.env.DSH_CLIENT_VERSION || null;
    return cachedHostVersion;
  }

  async function healthPayload() {
    let items = [];
    try {
      const listed = await ctx.sessionController.list({}, new AbortController().signal);
      items = listed?.items ?? [];
    } catch {
      items = [];
    }
    let defaultModel = null;
    let supportedEfforts = [];
    try {
      const defSvc = ctx.get?.("agentDefaultModel") ?? ctx.agentDefaultModel;
      const def = await (defSvc?.currentSelection?.() ?? defSvc?.getSelection?.());
      if (def && typeof def === "object" && def.provider && def.model) {
        try {
          const ac = new AbortController();
          let timer;
          try {
            const timeout = new Promise((resolve) => {
              timer = setTimeout(() => {
                try {
                  ac.abort();
                } catch {
                  // ignore abort errors
                }
                resolve(null);
              }, 1500);
            });
            const efforts = await Promise.race([
              resolveSupportedEfforts(def.provider, def.model, ac.signal),
              timeout,
            ]);
            supportedEfforts = Array.isArray(efforts) ? efforts : [];
          } finally {
            if (timer) clearTimeout(timer);
          }
        } catch {
          supportedEfforts = [];
        }
        defaultModel = {
          provider: def.provider,
          model: def.model,
          reasoningEffort: def.reasoningEffort ?? null,
          supportedEfforts,
        };
      }
    } catch {
      defaultModel = null;
      supportedEfforts = [];
    }
    return {
      ok: true,
      plugin: PLUGIN_ID,
      version: PLUGIN_VERSION,
      hostVersion: detectHostVersion(),
      host,
      port,
      pid: process.pid,
      mode,
      modeUpdatedAt,
      modeUpdatedBy,
      allowedWorkspaces: [...whitelist],
      allowedWorkspacesActive: whitelistActive,
      defaultModel,
      supportedEfforts,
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
        selectModel: Boolean(ctx.sessionController?.selectModel),
        workspaceCreate: Boolean(ctx.workspaceController?.create),
        commandsExecute: Boolean((ctx.get?.("commands") ?? ctx.commands)?.execute),
        configSchema: true,
        batchStates: true,
        activityPhase: true,
        dsh040: true,
        settingsForm: Boolean(
          (() => {
            try {
              const forms = ctx.get?.("settings")?.describe?.();
              return Array.isArray(forms) && forms.some((d) => d && d.ns === PLUGIN_ID);
            } catch {
              return false;
            }
          })(),
        ),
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
        let modelResult = null;
        let modelWarning = null;
        if (body.reasoningEffort !== undefined) {
          try {
            modelResult = await setSessionModel(sessionId, { reasoningEffort: body.reasoningEffort }, ac.signal);
          } catch (err) {
            modelWarning = formatError(err);
            log("warn", `setSessionModel failed after creating ${sessionId}: ${err?.message || err}`);
          }
        }
        const createdAgentPreset = created.agentPreset || null;
        const permissionNote =
          body.permission === "read-only" &&
          String(createdAgentPreset ?? "").includes("unrestricted")
            ? "宿主内部预设名为 unrestricted-child-*；实际只读门禁由 /permission read-only 控制"
            : null;
        return sendJson(res, 200, {
          ok: true,
          sessionId,
          workspaceId: workspaceId || null,
          cwd,
          agentPreset: createdAgentPreset,
          permission: permissionResult,
          ...(permissionNote ? { permissionNote } : {}),
          ...(body.permission ? { permissionMode: String(body.permission), permissionRequested: String(body.permission) } : {}),
          ...(body.agentPreset ? { presetRequested: String(body.agentPreset) } : {}),
          ...(modelWarning
            ? { model: null, modelWarning }
            : modelResult
              ? { model: modelResult }
              : {}),
        });
      }

      // POST /sessions/states — read-only batch snapshot (also allowed in readonly mode)
      if (method === "POST" && pathname === "/sessions/states") {
        const body = await readJsonBody(req);
        const payload = body && typeof body === "object" && !Array.isArray(body) ? body : {};
        const requested = Array.isArray(payload.sessionIds)
          ? [...new Set(payload.sessionIds.map((id) => String(id)).filter(Boolean))]
          : [];
        const activeOnly = payload.activeOnly === true || payload.active === true;
        auditEntry.action = "sessions:states";
        const listed = await ctx.sessionController.list({}, ac.signal);
        let pool = listed?.items ?? [];
        if (whitelistActive) pool = pool.filter((s) => workspaceAllowed(s.cwd));
        const byId = new Map(pool.map((s) => [String(s.sessionId), s]));
        const preloaded = new Map();
        let selected;
        if (requested.length > 0) {
          selected = requested.map((id) => byId.get(id)).filter(Boolean);
        } else {
          const visible = pool.filter((s) => s.origin !== "subagent");
          if (activeOnly) {
            const picked = [];
            for (const s of visible) {
              const sessionId = String(s.sessionId);
              if (s.running === true || entryHasPending(s.pendingInput) || getPendingInputs(ctx, sessionId).length > 0) {
                picked.push(s);
                continue;
              }
              try {
                const state = await ctx.sessionController.state({ sessionId }, ac.signal);
                preloaded.set(sessionId, state);
                if (state?.running === true || entryHasPending(state?.pendingInput)) picked.push(s);
              } catch {
                // 无法分类的会话不进入 activeOnly 集合，也不让整批失败
              }
            }
            selected = picked;
          } else {
            selected = takeRecentSessions(visible, 20);
          }
        }
        const items = [];
        for (const s of selected) {
          const sessionId = String(s.sessionId);
          try {
            const state = preloaded.get(sessionId) ?? (await ctx.sessionController.state({ sessionId }, ac.signal));
            const running = state?.running ?? s.running ?? false;
            const pendingInput = normalizePendingInput(state?.pendingInput);
            items.push({
              sessionId,
              title: state?.title ?? s.title ?? s.projections?.values?.title ?? null,
              cwd: state?.cwd ?? s.cwd ?? null,
              running,
              blank: state?.blank ?? s.blank ?? null,
              cursor: state?.cursor ?? s.cursor ?? null,
              pendingInput,
              pendingInputs: structurePendingInputs(getPendingInputs(ctx, sessionId)),
              ...sessionActivityFields(sessionId, running, pendingInput),
            });
          } catch (err) {
            items.push({ sessionId, error: formatError(err) });
          }
        }
        auditEntry.summary = `批量状态 ${items.length} 个`;
        return sendJson(res, 200, { ok: true, items });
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
          const pendingInput = normalizePendingInput(state?.pendingInput);
          auditEntry.summary = `running=${state?.running ?? "?"} cursor=${state?.cursor ?? "?"}`;
          return sendJson(res, 200, {
            ok: true,
            sessionId,
            state,
            pendingInputs: structurePendingInputs(getPendingInputs(ctx, sessionId)),
            ...sessionActivityFields(sessionId, state?.running, pendingInput),
          });
        }

        // POST /sessions/:id/model — session-scoped reasoning effort / model switch
        if (method === "POST" && action === "model") {
          const body = await readJsonBody(req);
          auditEntry.action = "session:model";
          auditEntry.summary = clampSummary(
            `model: ${body.provider || ""}/${body.model || ""} effort=${body.reasoningEffort ?? ""} saveDefault=${body.saveDefault === true}`,
          );
          const modelResult = await setSessionModel(sessionId, body, ac.signal);
          return sendJson(res, 200, { ok: true, sessionId, ...modelResult });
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
          if (promptMode === "queue" && !body.allowBusy && beforeState?.running === true) {
            auditEntry.action = "prompt:busy";
            auditEntry.summary = clampSummary(`busy-rejected: ${text}`);
            return sendJson(res, 409, {
              ok: false,
              error: {
                code: "bridge/session-busy",
                message:
                  "会话当前正在运行中（可能是用户在桌面版亲自操作）。如需中途纠偏请用 --steer，如需强制排队请传 --queue。",
              },
            });
          }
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
          // DSH 0.4.0-rc.1 cancel() 为同步方法；兼容旧版可能返回 Promise，不假设 thenable。
          const cancelResult = ctx.sessionController.cancel({ sessionId });
          const result = cancelResult && typeof cancelResult.then === "function" ? await cancelResult : cancelResult;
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

          const emittedSeqs = new Set();
          let sawRunning = false;
          let sawTurnEnd = false;
          let idleTimer = null;
          let finished = false;
          let replaying = false;

          // Keep-alive heartbeat so intermediaries/clients don't drop long streams
          const heartbeat = setInterval(() => {
            writeLine({ type: "bridge/ping", time: Date.now() });
          }, 15000);

          const cleanup = () => {
            clearInterval(heartbeat);
            if (idleTimer) {
              clearTimeout(idleTimer);
              idleTimer = null;
            }
            disposeSessionEv?.();
            disposeStatus?.();
            disposeError?.();
            streamResponses.delete(res);
          };

          const finish = (reason) => {
            if (finished) return;
            finished = true;
            cleanup();
            if (!ac.signal.aborted) ac.abort();
            writeLine({ type: "bridge/done", sessionId, reason });
            if (!res.writableEnded) res.end();
          };

          res.on("close", cleanup);

          const emitSessionEvent = (rawEvent, replayAnsweredSet = null) => {
            if (finished || res.writableEnded) return;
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
            if (event.type === "tool/call" && event.data?.name === "ask_user_question") {
              const callId = event.data?.callId;
              const alreadyAnswered = Boolean(replayAnsweredSet && callId && replayAnsweredSet.has(String(callId)));
              if (!alreadyAnswered) {
                const parsedQuestions = parseQuestionsArg(event.data?.arguments);
                if (parsedQuestions) {
                  writeLine({
                    type: "bridge/question",
                    sessionId,
                    callId,
                    questions: parsedQuestions,
                  });
                  if (exitOnIdle && !replaying) {
                    finish("question-required");
                    return;
                  }
                }
              }
            }
            if (exitOnIdle && !replaying && pendingHasQuestion(getPendingInputs(ctx, sessionId))) {
              finish("question-required");
              return;
            }
            if (event.type === "turn/start") sawRunning = true;
            if (event.type === "turn/end") sawTurnEnd = true;
            if (exitOnIdle && !replaying && event.type === "turn/end") {
              idleTimer = setTimeout(async () => {
                if (finished) return;
                try {
                  const st = await ctx.sessionController.state({ sessionId }, new AbortController().signal);
                  if (exitOnIdle && pendingHasQuestion(st?.pendingInput)) {
                    finish("question-required");
                    return;
                  }
                  if (!st.running && (!st.queue || st.queue.length === 0)) {
                    finish(event.data?.reason?.kind || "completed");
                  }
                } catch {
                  finish(event.data?.reason?.kind || "completed");
                }
              }, 600);
            }
            if (exitOnIdle && !replaying && event.type === "approval/asked") {
              finish("approval-required");
            }
          };

          // Listen to live session events directly on the Cordis bus for zero latency
          disposeSessionEv = ctx.on("session/event", (session, event) => {
            if (!session || session.id !== sessionId) return;
            emitSessionEvent(event);
          });

          disposeStatus = ctx.on("agent/status", ({ agent, status }) => {
            if (finished || !agent || agent.id !== sessionId) return;
            writeLine({ type: "agent/status", sessionId, status });
            if (status === "running") sawRunning = true;
            if (exitOnIdle && sawRunning && status === "idle") {
              if (idleTimer) clearTimeout(idleTimer);
              idleTimer = setTimeout(async () => {
                if (finished) return;
                try {
                  const st = await ctx.sessionController.state({ sessionId }, new AbortController().signal);
                  if (exitOnIdle && pendingHasQuestion(st?.pendingInput)) {
                    finish("question-required");
                    return;
                  }
                  if (!st.running && (!st.queue || st.queue.length === 0)) {
                    finish("idle");
                  }
                } catch {
                  finish("idle");
                }
              }, 800);
            }
          });

          disposeError = ctx.on("agent/error", ({ agent, error }) => {
            if (finished || !agent || agent.id !== sessionId) return;
            writeLine({ type: "agent/error", sessionId, error: error?.message || String(error) });
          });

          // Emit initial state snapshot and replay any events already committed after `since`
          const initState = await ctx.sessionController.state({ sessionId }, ac.signal).catch(() => null);
          const initialPending = getPendingInputs(ctx, sessionId);
          writeLine({
            type: "bridge/ready",
            sessionId,
            mode,
            state: initState,
            pendingInputs: initialPending,
          });
          if (initState?.running) sawRunning = true;
          if (since >= -1 && initState && typeof initState.cursor === "number" && initState.cursor > since) {
            try {
              const page = await ctx.sessionController.events(
                { address: { kind: "session", sessionId }, maxMessages: 50 },
                ac.signal,
              );
              const list = Array.isArray(page?.records) ? page.records : (page?.events ?? []);
              const answeredDuringReplay = new Set();
              for (const rawEv of list) {
                const ev = unwrapRecord(rawEv);
                if (ev?.type === "tool/result" && ev.data?.callId) {
                  answeredDuringReplay.add(String(ev.data.callId));
                }
              }
              replaying = true;
              for (const ev of list) {
                if (finished) break;
                emitSessionEvent(ev, answeredDuringReplay);
              }
              replaying = false;
            } catch {
              replaying = false;
              // ignore replay read error
            }
          }
          if (
            !finished &&
            exitOnIdle &&
            (pendingHasQuestion(initialPending) || pendingHasQuestion(initState?.pendingInput))
          ) {
            finish("question-required");
          } else if (!finished && exitOnIdle && pendingHasApproval(initState?.pendingInput)) {
            finish("approval-required");
          } else if (!finished && exitOnIdle && initState?.pendingInput?.length > 0) {
            finish("input-required");
          } else if (
            !finished &&
            exitOnIdle &&
            sawTurnEnd &&
            initState &&
            !initState.running &&
            (!initState.queue || initState.queue.length === 0)
          ) {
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
      if (typeof disposeApprovalWatch === "function") disposeApprovalWatch();
    } catch {
      // ignore
    }
    pendingApprovals.clear();
    recentCalls.clear();
    sessionActivity.clear();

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
