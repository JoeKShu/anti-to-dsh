window.__ModuleLoader__.load({
  id: "anti-to-dsh-bridge",
  factory: (require) => {
    var module = { exports: {} };
    var exports = module.exports;

    const React = require("react");
    const h = React.createElement;
    const { useState, useEffect, useCallback } = React;

    const CONFIG_PATH = "api/anti-to-dsh-bridge/config";
    const ROTATE_PATH = "api/anti-to-dsh-bridge/rotate-token";
    const MODES = [
      { id: "full", label: "全权放行", hint: "全部路由放行" },
      { id: "readonly", label: "只读", hint: "仅放行查询与事件流" },
      { id: "paused", label: "熔断", hint: "除 /health 外一律 423" },
    ];

    function buildUrl(path) {
      const base = typeof document !== "undefined" && document.baseURI ? document.baseURI : "http://localhost/";
      try {
        return new URL(path, base).toString();
      } catch {
        return "/" + path;
      }
    }

    async function requestJson(url, init) {
      const options = Object.assign({ credentials: "same-origin" }, init || {});
      options.headers = Object.assign({ "content-type": "application/json" }, (init && init.headers) || {});
      let response;
      try {
        response = await fetch(url, options);
      } catch (err) {
        throw new Error("无法连接插件配置接口：" + (err && err.message ? err.message : String(err)));
      }
      let payload = null;
      try {
        payload = await response.json();
      } catch {
        payload = null;
      }
      if (!response.ok || !payload || payload.ok === false) {
        const detail = payload && payload.error && payload.error.message ? payload.error.message : payload && payload.message ? payload.message : "HTTP " + response.status;
        throw new Error(detail);
      }
      return payload;
    }

    function loadConfig() {
      return requestJson(buildUrl(CONFIG_PATH), { method: "GET" });
    }

    function saveConfig(patch) {
      return requestJson(buildUrl(CONFIG_PATH), { method: "POST", body: JSON.stringify(patch) });
    }

    function rotateToken() {
      return requestJson(buildUrl(ROTATE_PATH), { method: "POST", body: "{}" });
    }

    function formatTime(value) {
      if (!value) return "暂无";
      try {
        return new Date(value).toLocaleString();
      } catch {
        return String(value);
      }
    }

    const theme = {
      card: {
        border: "1px solid var(--dsh-border, rgba(128,128,128,0.28))",
        borderRadius: "10px",
        padding: "14px 16px",
        background: "var(--dsh-surface, rgba(128,128,128,0.06))",
        display: "flex",
        flexDirection: "column",
        gap: "12px",
        fontSize: "13px",
        lineHeight: 1.5,
      },
      row: { display: "flex", flexWrap: "wrap", gap: "8px", alignItems: "center" },
      muted: { opacity: 0.72, fontSize: "12px" },
      label: { fontWeight: 600, marginBottom: "4px", display: "block" },
      input: {
        width: "100%",
        boxSizing: "border-box",
        padding: "6px 8px",
        borderRadius: "6px",
        border: "1px solid var(--dsh-border, rgba(128,128,128,0.32))",
        background: "var(--dsh-input-bg, transparent)",
        color: "inherit",
        fontFamily: "inherit",
        fontSize: "13px",
      },
      textarea: {
        width: "100%",
        boxSizing: "border-box",
        minHeight: "70px",
        resize: "vertical",
        padding: "6px 8px",
        borderRadius: "6px",
        border: "1px solid var(--dsh-border, rgba(128,128,128,0.32))",
        background: "var(--dsh-input-bg, transparent)",
        color: "inherit",
        fontFamily: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
        fontSize: "12px",
      },
      button: {
        padding: "5px 12px",
        borderRadius: "6px",
        border: "1px solid var(--dsh-border, rgba(128,128,128,0.35))",
        background: "transparent",
        color: "inherit",
        cursor: "pointer",
        fontSize: "12px",
      },
      buttonActive: {
        borderColor: "var(--dsh-accent, #3b82f6)",
        background: "var(--dsh-accent-soft, rgba(59,130,246,0.14))",
        fontWeight: 600,
      },
      badge: {
        display: "inline-flex",
        alignItems: "center",
        gap: "4px",
        padding: "1px 8px",
        borderRadius: "999px",
        border: "1px solid var(--dsh-border, rgba(128,128,128,0.32))",
        fontSize: "11px",
      },
    };

    function useBridgeConfig() {
      const [data, setData] = useState(null);
      const [error, setError] = useState("");
      const [loading, setLoading] = useState(true);
      const refresh = useCallback(async () => {
        setLoading(true);
        try {
          const next = await loadConfig();
          setData(next);
          setError("");
          return next;
        } catch (err) {
          setError(err && err.message ? err.message : String(err));
          return null;
        } finally {
          setLoading(false);
        }
      }, []);
      useEffect(() => {
        let active = true;
        loadConfig().then((next) => {
          if (!active) return;
          setData(next);
          setError("");
        }).catch((err) => {
          if (!active) return;
          setError(err && err.message ? err.message : String(err));
        }).finally(() => {
          if (active) setLoading(false);
        });
        return () => { active = false; };
      }, []);
      return { data, setData, error, loading, refresh };
    }

    function Summary(props) {
      const { data, error } = useBridgeConfig();
      if (error) {
        return h("div", { style: Object.assign({}, theme.row, theme.muted) }, "配置状态不可用：" + error);
      }
      if (!data) {
        return h("div", { style: theme.muted }, "正在读取 anti-to-dsh-bridge 状态...");
      }
      const wsCount = Array.isArray(data.allowedWorkspaces) ? data.allowedWorkspaces.length : 0;
      const modeLabel = (MODES.find((m) => m.id === data.mode) || { label: data.mode }).label;
      return h("div", { style: Object.assign({}, theme.row, { fontSize: "12px" }) },
        h("span", { style: theme.badge }, "模式：" + modeLabel),
        h("span", null, "http://" + data.host + ":" + data.port),
        h("span", { style: theme.muted }, wsCount > 0 ? "白名单 " + wsCount + " 条" : "白名单未限制"),
        data.restartRequired ? h("span", { style: theme.badge }, "有改动待重启生效") : null
      );
    }

    function ConfigCard(props) {
      const { data, setData, error, loading, refresh } = useBridgeConfig();
      const [mode, setMode] = useState("full");
      const [workspacesText, setWorkspacesText] = useState("");
      const [auditLog, setAuditLog] = useState(true);
      const [host, setHost] = useState("127.0.0.1");
      const [port, setPort] = useState("3089");
      const [busy, setBusy] = useState(false);
      const [feedback, setFeedback] = useState(null);
      const [confirmRotate, setConfirmRotate] = useState(false);

      const adopt = useCallback((next) => {
        if (!next) return;
        setMode(next.mode || "full");
        setWorkspacesText(Array.isArray(next.allowedWorkspaces) ? next.allowedWorkspaces.join("\n") : "");
        setAuditLog(next.auditLog !== false);
        setHost(next.host || "127.0.0.1");
        setPort(String(next.port || 3089));
      }, []);

      useEffect(() => {
        if (data) adopt(data);
      }, [data, adopt]);

      const runRefresh = useCallback(async () => {
        const next = await refresh();
        if (next) {
          adopt(next);
          setFeedback({ kind: "ok", text: "已刷新状态" });
        }
      }, [refresh, adopt]);

      const onSave = useCallback(async () => {
        if (busy) return;
        const parsedPort = Number(port);
        if (!host.trim() || /\s/.test(host.trim())) {
          setFeedback({ kind: "err", text: "监听地址不能为空，且不能包含空白字符" });
          return;
        }
        if (!Number.isInteger(parsedPort) || parsedPort < 1024 || parsedPort > 65535) {
          setFeedback({ kind: "err", text: "端口必须是 1024–65535 之间的整数" });
          return;
        }
        setBusy(true);
        setFeedback(null);
        try {
          const workspaces = workspacesText.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
          const next = await saveConfig({
            mode,
            allowedWorkspaces: workspaces,
            auditLog,
            host: host.trim(),
            port: parsedPort,
          });
          setData(next);
          adopt(next);
          let text = next.persisted === false ? (next.message || "已在内存中生效，未能持久化到 profile") : "配置已保存";
          if (next.restartRequired) text += "；监听地址/端口的改动需重启桌面版后生效";
          setFeedback({ kind: next.persisted === false ? "warn" : "ok", text });
        } catch (err) {
          setFeedback({ kind: "err", text: "保存失败：" + (err && err.message ? err.message : String(err)) });
        } finally {
          setBusy(false);
        }
      }, [busy, mode, workspacesText, auditLog, host, port, setData, adopt]);

      const onRotate = useCallback(async () => {
        if (busy) return;
        if (!confirmRotate) {
          setConfirmRotate(true);
          return;
        }
        setConfirmRotate(false);
        setBusy(true);
        setFeedback(null);
        try {
          const result = await rotateToken();
          setFeedback({ kind: "ok", text: result.message || "Token 已轮换" });
          await refresh();
        } catch (err) {
          setFeedback({ kind: "err", text: "轮换失败：" + (err && err.message ? err.message : String(err)) });
        } finally {
          setBusy(false);
        }
      }, [busy, confirmRotate, refresh]);

      const header = h("div", { style: theme.row },
        h("strong", null, "anti-to-dsh-bridge v" + (data && data.version ? data.version : "3.1.1")),
        h("span", { style: theme.badge }, "● 运行中"),
        data ? h("span", { style: theme.muted }, "http://" + (data.listeningHost || data.host) + ":" + (data.listeningPort || data.port)) : null,
        data ? h("span", { style: theme.muted }, "活跃流：" + (data.activeStreams || 0)) : null,
        data ? h("span", { style: theme.muted }, "最近请求：" + formatTime(data.lastRequestAt)) : null
      );

      if (error && !data) {
        return h("div", { style: theme.card }, header,
          h("div", { style: { color: "var(--dsh-danger, #e06c75)" } }, "读取配置失败：" + error),
          h("div", { style: theme.row },
            h("button", { type: "button", style: theme.button, onClick: runRefresh, disabled: busy }, "重试")
          )
        );
      }
      if (loading && !data) {
        return h("div", { style: theme.card }, header, h("div", { style: theme.muted }, "正在加载配置..."));
      }

      const modeButtons = h("div", { style: theme.row },
        MODES.map((m) => h("button", {
          key: m.id,
          type: "button",
          title: m.hint,
          style: Object.assign({}, theme.button, mode === m.id ? theme.buttonActive : {}),
          onClick: () => setMode(m.id),
        }, m.label + " (" + m.id + ")"))
      );

      return h("div", { style: theme.card },
        header,
        h("div", null,
          h("label", { style: theme.label }, "闸门模式"),
          modeButtons,
          h("div", { style: Object.assign({}, theme.muted, { marginTop: "4px" }) }, "全权放行 / 只读（仅查询与事件流）/ 熔断（除 /health 外一律 423）")
        ),
        h("div", null,
          h("label", { style: theme.label }, "工作区白名单（每行一个绝对路径，留空表示不限制）"),
          h("textarea", {
            style: theme.textarea,
            value: workspacesText,
            spellCheck: false,
            placeholder: "例如：\nD:\\Projects\\my-app",
            onChange: (event) => setWorkspacesText(event.target.value),
          })
        ),
        h("div", { style: theme.row },
          h("input", {
            type: "checkbox",
            checked: auditLog,
            onChange: (event) => setAuditLog(event.target.checked),
          }),
          h("span", null, "操作审计日志"),
        ),
        h("div", { style: theme.muted }, "日志路径：" + (data && data.auditFile ? data.auditFile : "~/.dsh/anti-to-dsh-audit.jsonl")),
        h("div", { style: Object.assign({}, theme.row, { alignItems: "flex-end" }) },
          h("div", { style: { flex: "1 1 180px" } },
            h("label", { style: theme.label }, "监听地址 (host)"),
            h("input", { style: theme.input, value: host, spellCheck: false, onChange: (event) => setHost(event.target.value) })
          ),
          h("div", { style: { flex: "0 0 110px" } },
            h("label", { style: theme.label }, "端口 (port)"),
            h("input", { style: theme.input, value: port, inputMode: "numeric", onChange: (event) => setPort(event.target.value) })
          )
        ),
        h("div", { style: theme.muted }, "修改地址/端口后需重启桌面版生效；其余项保存后立即生效。"),
        feedback ? h("div", {
          style: Object.assign({}, theme.muted, {
            color: feedback.kind === "err" ? "var(--dsh-danger, #e06c75)" : feedback.kind === "warn" ? "var(--dsh-warning, #d19a66)" : "inherit",
            whiteSpace: "pre-wrap",
          }),
        }, feedback.text) : null,
        h("div", { style: theme.row },
          h("button", { type: "button", style: Object.assign({}, theme.button, theme.buttonActive), onClick: onSave, disabled: busy }, busy ? "处理中..." : "保存配置"),
          h("button", { type: "button", style: theme.button, onClick: runRefresh, disabled: busy }, "刷新状态"),
          h("button", { type: "button", style: theme.button, onClick: onRotate, disabled: busy }, confirmRotate ? "再次点击确认轮换 Token" : "轮换 Token"),
          confirmRotate ? h("button", { type: "button", style: theme.button, onClick: () => setConfirmRotate(false), disabled: busy }, "取消") : null
        )
      );
    }

    const inject = ["slots"];

    function apply(ctx) {
      const render = (slotProps) =>
        slotProps && slotProps.view === "summary" ? h(Summary, slotProps) : h(ConfigCard, slotProps);
      ctx.slots.inject("plugins.bundle.config", () =>
        ctx.slots.register(
          { name: "plugins.bundle.config", key: "anti-to-dsh-bridge" },
          render
        )
      );
      ctx.slots.inject("plugins.row.config", () =>
        ctx.slots.register(
          { name: "plugins.row.config", key: "anti-to-dsh-bridge#anti-to-dsh-bridge" },
          render
        )
      );
    }

    exports.apply = apply;
    exports.inject = inject;
    return module.exports;
  },
});
