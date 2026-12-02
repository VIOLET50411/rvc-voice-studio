/* ==========================================================================
   变声台 · RVC Voice Studio (Apple Liquid Glass Edition)
   - 本地访问 (http://127.0.0.1:7898)：同源直连
   - GitHub Pages (https://violet50411.github.io/rvc-voice-studio/)：自动探测并直连本机 127.0.0.1:7898
   - 本地引擎未启动时进入预览模式，并自动轮询等待本地引擎上线
   ========================================================================== */
(() => {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  const LOCAL_HTTP = "http://127.0.0.1:7898";
  const LOCAL_WS = "ws://127.0.0.1:7898/ws";
  const HOT_KEYS = [
    "pitch", "formant", "index_rate", "protect", "intonation", "denasal",
    "rms_mix_rate", "threhold", "vad_threshold", "out_gain_db", "denoise_strength",
  ];
  const PERF_KEYS = ["block_time", "crossfade_length", "extra_time"];

  const state = {
    apiBase: "",
    wsUrl: "",
    isRemoteOrigin: false,
    boot: null,
    demo: false,
    params: {},
    running: false,
    busy: false,
    dirty: false,
    mode: "vc",
    monitor: { enabled: false, device: "", gain: 1.2 },
    lastStatus: "",
    peaks: { in: 0, out: 0 },
    eventsBound: false,
    pollTimer: null,
  };

  /* ------------------------------------------------------------------ 主题 */
  const THEME_KEY = "rvc-studio-theme";

  function readThemeParam() {
    const q = new URLSearchParams(location.search).get("theme");
    return q === "light" || q === "dark" ? q : null;
  }

  function applyTheme(theme, animate) {
    const html = document.documentElement;
    if (animate) {
      html.classList.add("theme-anim");
      window.setTimeout(() => html.classList.remove("theme-anim"), 360);
    }
    html.setAttribute("data-theme", theme);
    try { localStorage.setItem(THEME_KEY, theme); } catch (e) { /* ignore */ }
    const meta = $('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", theme === "dark" ? "#0c0d10" : "#f4f2ec");
  }

  function initTheme() {
    let saved = null;
    try { saved = localStorage.getItem(THEME_KEY); } catch (e) { /* ignore */ }
    const forced = readThemeParam();
    const prefersDark = window.matchMedia("(prefers-color-scheme: dark)").matches;
    applyTheme(forced || saved || (prefersDark ? "dark" : "light"), false);
  }

  /* --------------------------------------------------------------- 小工具 */
  function toast(message, kind = "") {
    const box = $("#toasts");
    const el = document.createElement("div");
    el.className = "toast " + kind;
    el.textContent = message;
    box.appendChild(el);
    window.setTimeout(() => {
      el.style.transition = "opacity 220ms ease, transform 220ms ease";
      el.style.opacity = "0";
      el.style.transform = "translateY(6px)";
      window.setTimeout(() => el.remove(), 240);
    }, 2800);
  }

  const logRows = [];
  function log(message, kind = "") {
    const time = new Date().toLocaleTimeString("zh-CN", { hour12: false });
    logRows.push({ time, message, kind });
    while (logRows.length > 40) logRows.shift();
    renderLog();
  }

  function renderLog() {
    const list = $("#log-list");
    if (!list) return;
    if (!logRows.length) {
      list.innerHTML = '<p class="log-empty">暂无记录。启动后这里会显示状态与错误。</p>';
      return;
    }
    list.innerHTML = logRows
      .map((r) => `<div class="log-line ${r.kind}"><time>${r.time}</time><span>${escapeHtml(r.message)}</span></div>`)
      .join("");
    list.scrollTop = list.scrollHeight;
  }

  function escapeHtml(text) {
    return String(text).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  async function api(path, body) {
    const res = await fetch(state.apiBase + path, {
      method: body === undefined ? "GET" : "POST",
      headers: { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.ok === false) throw new Error(data.error || `请求失败（HTTP ${res.status}）`);
    return data;
  }

  function fmtValue(key, value) {
    const num = Number(value);
    if (key === "pitch") return num > 0 ? `+${num.toFixed(0)}` : num.toFixed(0);
    if (key === "threhold") return `${num.toFixed(0)} dB`;
    if (key === "out_gain_db") return `${num > 0 ? "+" : ""}${num.toFixed(1)} dB`;
    if (["denoise_strength", "vad_threshold", "protect", "intonation", "denasal"].includes(key)) {
      return num.toFixed(2);
    }
    if (PERF_KEYS.includes(key)) return `${num.toFixed(2)} s`;
    return num.toFixed(2);
  }

  function setSegment(selector, attr, value) {
    $$(`${selector} button`).forEach((btn) => {
      btn.classList.toggle("on", btn.dataset[attr] === value);
    });
  }

  function segmentValue(selector, attr) {
    const on = $(`${selector} button.on`);
    return on ? on.dataset[attr] : null;
  }

  /* ------------------------------------------------------------ 演示数据 */
  const DEMO = {
    ok: true,
    hostapis: ["Windows WASAPI"],
    devices: {
      "Windows WASAPI": {
        inputs: ["麦克风 (NVIDIA Broadcast)", "麦克风阵列 (Realtek(R) Audio)"],
        outputs: ["CABLE Input (VB-Audio Virtual Cable)", "耳机 (Realtek(R) Audio)"],
      },
    },
    models: [
      { name: "Tsuruji", index: "Tsuruji.index", size_mb: 52.6 },
      { name: "yujie_yalin", index: "yujie_yalin.index", size_mb: 54.9 },
      { name: "natural_shiyun", index: "natural_shiyun.index", size_mb: 54.9 },
    ],
    indexes: ["Tsuruji.index", "yujie_yalin.index", "natural_shiyun.index"],
    settings: {
      model: "Tsuruji",
      index_path: "Tsuruji.index",
      hostapi: "Windows WASAPI",
      input_device: "麦克风 (NVIDIA Broadcast)",
      output_device: "CABLE Input (VB-Audio Virtual Cable)",
      sr_type: "device",
      monitor_device: "耳机 (Realtek(R) Audio)",
      monitor_enabled: false,
      monitor_gain: 1.2,
      auto_start: true,
      params: {
        pitch: 12, formant: 0.05, index_rate: 0.56, protect: 0.32, intonation: 1.08, denasal: 0.55,
        rms_mix_rate: 0.25, threhold: -48, vad_threshold: 0.38,
        block_time: 0.22, crossfade_length: 0.05, extra_time: 2.0,
        f0: "rmvpe", denoise_mode: "rnnoise", denoise_strength: 0.9,
        O_noise_reduce: false, keep_unvoiced: true, voice_eq: true, smart_idle: true, out_gain_db: 2.0,
      },
    },
    presets: {
      "无畏契约·打瓦自然（推荐）": { pitch: 12, formant: 0.05, index_rate: 0.56, protect: 0.32, intonation: 1.08, denasal: 0.55, rms_mix_rate: 0.25, threhold: -48, vad_threshold: 0.38, block_time: 0.22, crossfade_length: 0.05, extra_time: 2.0, f0: "rmvpe", denoise_mode: "rnnoise", denoise_strength: 0.9, O_noise_reduce: false, keep_unvoiced: true, voice_eq: true, smart_idle: true, out_gain_db: 2.0 },
      "自然真声·御姐": { pitch: 11, formant: 0.0, index_rate: 0.58, protect: 0.33, intonation: 1.05, denasal: 0.55, rms_mix_rate: 0.25, threhold: -48, vad_threshold: 0.38, block_time: 0.24, crossfade_length: 0.06, extra_time: 2.2, f0: "rmvpe", denoise_mode: "rnnoise", denoise_strength: 0.9, O_noise_reduce: false, keep_unvoiced: true, voice_eq: true, smart_idle: true, out_gain_db: 2.0 },
      "去鼻音·清澈女声": { pitch: 12, formant: 0.0, index_rate: 0.60, protect: 0.32, intonation: 1.06, denasal: 0.78, rms_mix_rate: 0.25, threhold: -48, vad_threshold: 0.38, block_time: 0.24, crossfade_length: 0.06, extra_time: 2.2, f0: "rmvpe", denoise_mode: "rnnoise", denoise_strength: 0.9, O_noise_reduce: false, keep_unvoiced: true, voice_eq: true, smart_idle: true, out_gain_db: 2.0 },
    },
    user_presets: {},
    engine: { device: "cuda:0", half: true, gpu: "NVIDIA GeForce RTX 4060 Laptop GPU", vram_total: 8 },
    snapshot: {
      running: false, status: "idle", status_text: "等待本地引擎", error: "",
      infer_ms: 0, latency_ms: 0, vu_in: 0, vu_out: 0, vram_mb: 0, callbacks: 0, samplerate: 0,
      vad_prob: 0, gate_open: false, gpu_sleeping: false, f0_median: 0,
      loaded: { name: "Tsuruji", version: "v2", sr: 40000, has_index: true },
      monitor: { enabled: false, device: "耳机 (Realtek(R) Audio)", gain: 1.2 },
    },
  };

  /* ------------------------------------------------------------ 界面渲染 */
  function fillSelect(select, values, value) {
    if (!select) return;
    select.innerHTML = "";
    values.forEach((v) => {
      const opt = document.createElement("option");
      opt.value = v;
      opt.textContent = v;
      select.appendChild(opt);
    });
    if (value && values.includes(value)) select.value = value;
    else if (values.length) select.value = values[0];
  }

  function applySettings(settings, engineInfo) {
    const boot = state.boot;
    fillSelect($("#model-select"), boot.models.map((m) => m.name), settings.model);
    onModelChange(true);

    const hostapis = boot.hostapis || [];
    fillSelect($("#hostapi-select"), hostapis, settings.hostapi);
    fillDevices($("#hostapi-select").value, settings);
    setSegment("#sr-seg", "val", settings.sr_type === "model" ? "model" : "device");

    state.monitor = {
      enabled: !!settings.monitor_enabled,
      device: settings.monitor_device || "",
      gain: Number(settings.monitor_gain || 1.2),
    };
    fillMonitorDevices($("#hostapi-select").value, state.monitor.device);
    $("#monitor-on").checked = state.monitor.enabled;
    $("#monitor-gain").value = state.monitor.gain;
    setRangePct($("#monitor-gain"));
    $("#monitor-gain-val").textContent = state.monitor.gain.toFixed(2);
    if ($("#auto-start-on")) $("#auto-start-on").checked = !!settings.auto_start;

    const params = Object.assign({}, boot.settings.params, settings.params || {});
    Object.keys(params).forEach((key) => {
      if (key === "f0") return setSegment("#f0-seg", "val", params.f0);
      if (key === "denoise_mode") return setSegment("#denoise-seg", "val", params.denoise_mode || "rnnoise");
      if (key === "O_noise_reduce") return ($("#denoise-out").checked = !!params.O_noise_reduce);
      if (key === "keep_unvoiced") {
        $("#keep-unvoiced").checked = params.keep_unvoiced !== false;
        state.params.keep_unvoiced = $("#keep-unvoiced").checked;
        return;
      }
      if (key === "voice_eq") {
        $("#voice-eq").checked = params.voice_eq !== false;
        state.params.voice_eq = $("#voice-eq").checked;
        return;
      }
      if (key === "smart_idle") {
        $("#smart-idle").checked = params.smart_idle !== false;
        state.params.smart_idle = $("#smart-idle").checked;
        return;
      }
      if (key === "I_noise_reduce") return;
      setSlider(key, params[key]);
    });

    const chip = $("#gpu-chip");
    const gpu = engineInfo.gpu || "CPU";
    chip.textContent = `${gpu}${engineInfo.vram_total ? ` · ${engineInfo.vram_total}GB` : ""}${engineInfo.half ? " · fp16" : ""}`;
    chip.title = `推理设备 ${engineInfo.device || "cpu"}`;

    const allOut = Object.values(boot.devices || {}).flatMap((d) => d.outputs || []);
    const hasVM = allOut.some((d) => /voicemeeter/i.test(d));
    const hasCable = allOut.some((d) => /cable input/i.test(d));
    const hint = $("#chain-hint");
    if (state.demo) {
      hint.textContent = "等待连接本地引擎（127.0.0.1:7898）…";
    } else if (hasVM) {
      hint.textContent = "已识别 Voicemeeter：输出选 Aux Input，游戏语音选 Aux Output。";
    } else if (hasCable) {
      hint.textContent = "已识别 VB-CABLE：输出选 CABLE Input，无畏契约语音选 CABLE Output。";
    } else {
      hint.textContent = "未检测到虚拟声卡：请先安装 VB-CABLE 或 Voicemeeter。";
    }
  }

  function fillDevices(hostapi, preselect) {
    const devs = (state.boot.devices || {})[hostapi] || { inputs: [], outputs: [] };
    fillSelect($("#input-select"), devs.inputs, preselect && preselect.input_device);
    fillSelect($("#output-select"), devs.outputs, preselect && preselect.output_device);
    fillMonitorDevices(hostapi, state.monitor.device);
  }

  function fillMonitorDevices(hostapi, preselect) {
    const devs = (state.boot.devices || {})[hostapi] || { inputs: [], outputs: [] };
    const main = $("#output-select").value;
    fillSelect($("#monitor-device"), devs.outputs.filter((d) => d !== main), preselect);
  }

  /* ------------------------------------------------------------- 模型信息 */
  let modelInfoToken = 0;
  async function onModelChange(silent) {
    const name = $("#model-select").value;
    const model = (state.boot.models || []).find((m) => m.name === name);
    const indexNames = (state.boot.indexes || []).map((p) => String(p).split(/[\\/]/).pop());
    let options = ["不使用索引"].concat(indexNames);
    let pick = "不使用索引";
    if (model && model.index) {
      const base = String(model.index).split(/[\\/]/).pop();
      if (!options.includes(base)) options.push(base);
      pick = base;
    }
    fillSelect($("#index-select"), options, pick);

    const badges = $("#model-badges");
    badges.innerHTML = '<span class="badge">读取中…</span>';
    const token = ++modelInfoToken;
    try {
      if (state.demo) throw new Error("demo");
      const res = await api("/api/model_info", { name });
      if (token !== modelInfoToken) return;
      renderBadges(badges, res.info, res.model);
    } catch (e) {
      if (token !== modelInfoToken) return;
      if (state.demo) {
        renderBadges(
          badges,
          { ok: true, version: "v2", f0: 1, sr: 40000, speakers: 109 },
          { size_mb: model ? model.size_mb : 52.6, index: model ? model.index : "" }
        );
      } else {
        badges.innerHTML = '<span class="badge warn">模型信息读取失败</span>';
      }
    }
    if (!silent && state.running) markDirty("模型");
  }

  function renderBadges(box, info, model) {
    if (!box) return;
    box.innerHTML = "";
    const add = (text, cls = "") => {
      const el = document.createElement("span");
      el.className = "badge " + cls;
      el.textContent = text;
      box.appendChild(el);
    };
    if (!info || info.ok === false) return add("模型不可读", "warn");
    add(`RVC ${info.version || "v1"}`);
    add(info.sr ? `${Math.round(info.sr / 1000)} kHz` : "? kHz", info.sr >= 48000 ? "ok" : "");
    add(`f0 ${info.f0 ? "变调" : "不支持"}`, info.f0 ? "ok" : "warn");
    add(model && model.index ? "索引已配对" : "无索引", model && model.index ? "ok" : "warn");
    if (model && model.size_mb) add(`${model.size_mb} MB`);
  }

  /* ---------------------------------------------------------------- 滑块 */
  function setRangePct(input) {
    if (!input) return;
    const min = Number(input.min);
    const max = Number(input.max);
    if (!(max > min)) return;
    const pct = ((Number(input.value) - min) / (max - min)) * 100;
    input.style.setProperty("--pct", `${pct.toFixed(2)}%`);
  }

  function setSlider(key, value) {
    const row = $(`.slider[data-key="${key}"]`);
    if (!row) return;
    const input = $('input[type="range"]', row);
    input.value = value;
    setRangePct(input);
    $("output", row).textContent = fmtValue(key, input.value);
    state.params[key] = Number(input.value);
    if (key === "monitor_gain") $("#monitor-gain-val").textContent = Number(input.value).toFixed(2);
  }

  function collectParams() {
    const params = {};
    $$(".slider[data-key]").forEach((row) => {
      const key = row.dataset.key;
      if (key === "monitor_gain") return;
      params[key] = Number($('input[type="range"]', row).value);
    });
    params.f0 = segmentValue("#f0-seg", "val") || "rmvpe";
    params.denoise_mode = segmentValue("#denoise-seg", "val") || "rnnoise";
    params.I_noise_reduce = params.denoise_mode !== "off";
    params.O_noise_reduce = $("#denoise-out").checked;
    params.keep_unvoiced = $("#keep-unvoiced").checked;
    params.voice_eq = $("#voice-eq").checked;
    params.smart_idle = $("#smart-idle").checked;
    return params;
  }

  let hotTimer = null;
  function pushHot() {
    if (!state.running || state.demo) return;
    clearTimeout(hotTimer);
    hotTimer = window.setTimeout(async () => {
      const payload = {};
      HOT_KEYS.forEach((k) => {
        if (state.params[k] !== undefined) payload[k] = state.params[k];
      });
      payload.keep_unvoiced = $("#keep-unvoiced").checked;
      payload.voice_eq = $("#voice-eq").checked;
      payload.smart_idle = $("#smart-idle").checked;
      try { await api("/api/hot", { params: payload }); } catch (e) { /* ignore */ }
    }, 110);
  }

  function markDirty(what) {
    if (!state.running) return;
    state.dirty = true;
    const hint = $("#ctl-hint");
    hint.textContent = `「${what}」需要重新开始才生效`;
    hint.classList.add("bad");
  }

  /* -------------------------------------------------------------- 预设 */
  function buildPresets() {
    const wrap = $("#preset-chips");
    wrap.innerHTML = "";
    const userPresets = state.boot.user_presets || {};
    Object.keys(userPresets).forEach((name) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "chip-btn user";
      btn.innerHTML = `<span>${escapeHtml(name)}</span><span class="chip-del" title="删除预设">×</span>`;
      btn.addEventListener("click", async (e) => {
        if (e.target.classList.contains("chip-del")) {
          e.stopPropagation();
          if (state.demo) return;
          try {
            const res = await api("/api/preset/delete", { name });
            state.boot.user_presets = res.user_presets || {};
            buildPresets();
            toast(`已删除预设「${name}」`);
          } catch (err) { toast(err.message, "bad"); }
          return;
        }
        applyPresetObj(name, userPresets[name], btn);
      });
      wrap.appendChild(btn);
    });

    Object.keys(state.boot.presets || {}).forEach((name) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "chip-btn";
      btn.textContent = name;
      btn.addEventListener("click", () => applyPresetObj(name, state.boot.presets[name], btn));
      wrap.appendChild(btn);
    });
  }

  function applyPresetObj(name, preset, btn) {
    if (!preset) return;
    $$("#preset-chips .chip-btn").forEach((b) => b.classList.remove("on"));
    if (btn) btn.classList.add("on");
    Object.keys(preset).forEach((key) => {
      if (key === "f0") return setSegment("#f0-seg", "val", preset.f0);
      if (key === "denoise_mode") return setSegment("#denoise-seg", "val", preset.denoise_mode);
      if (key === "O_noise_reduce") return ($("#denoise-out").checked = !!preset[key]);
      if (key === "keep_unvoiced") return ($("#keep-unvoiced").checked = preset[key] !== false);
      if (key === "voice_eq") return ($("#voice-eq").checked = preset[key] !== false);
      if (key === "smart_idle") return ($("#smart-idle").checked = preset[key] !== false);
      if (key === "I_noise_reduce") return;
      setSlider(key, preset[key]);
    });
    if (state.running) {
      pushHot();
      markDirty("预设");
      toast(`已套用「${name}」（重启后块长/降噪完全生效）`, "warn");
    } else {
      toast(`已套用「${name}」`, "ok");
    }
    log(`套用预设 ${name}`);
  }

  /* ----------------------------------------------------------- 状态/电平 */
  function setState(kind, text) {
    const pill = $("#state-pill");
    const dot = $("#state-dot");
    pill.dataset.state = kind;
    if (dot) dot.dataset.state = kind;
    const label = { idle: "未启动", starting: "加载中", running: "运行中", error: "出错" }[kind] || "未启动";
    $("#state-text").textContent = text || label;
  }

  function dbText(pct) {
    if (!pct) return "-∞";
    const db = (pct / 100) * 60 - 60;
    return `${db.toFixed(0)}`;
  }

  function renderMeters(snapshot) {
    [["in", snapshot.vu_in], ["out", snapshot.vu_out]].forEach(([side, raw]) => {
      const pct = Math.max(0, Math.min(100, Number(raw) || 0));
      const fill = $(`#vu-${side}`);
      if (fill) fill.style.width = `${pct}%`;
      const peak = $(`#vu-${side}-peak`);
      state.peaks[side] = Math.max(pct, (state.peaks[side] || 0) - 1.8);
      if (peak) peak.style.left = `${state.peaks[side].toFixed(1)}%`;
      const num = $(`#vu-${side}-num`);
      if (num) num.textContent = dbText(pct);
    });
  }

  function renderSnapshot(snapshot) {
    if (!snapshot) return;
    renderMeters(snapshot);
    if ($("#st-lat")) $("#st-lat").textContent = Math.round(snapshot.latency_ms || 0);
    const infEl = $("#st-inf");
    const infUnit = $("#st-inf-unit");
    if (infEl) {
      if (snapshot.running && snapshot.gpu_sleeping) {
        infEl.textContent = "省卡";
        infEl.classList.add("sleep");
        if (infUnit) infUnit.textContent = "GPU 0%";
      } else {
        infEl.textContent = Math.round(snapshot.infer_ms || 0);
        infEl.classList.remove("sleep");
        if (infUnit) infUnit.textContent = "ms";
      }
    }
    if ($("#st-vram")) $("#st-vram").textContent = Math.round(snapshot.vram_mb || 0);
    if ($("#st-gate")) $("#st-gate").textContent = snapshot.running ? (snapshot.gate_open ? "放行" : "拦截") : "待机";
    if ($("#st-vad")) $("#st-vad").textContent = `${Math.round((snapshot.vad_prob || 0) * 100)}%`;
    if ($("#st-f0")) $("#st-f0").textContent = snapshot.f0_median > 50 ? Math.round(snapshot.f0_median) : "--";

    if (snapshot.status && snapshot.status !== state.lastStatus) {
      state.lastStatus = snapshot.status;
      if (!state.busy) setState(snapshot.status === "starting" ? "starting" : snapshot.status);
    }

    const running = !!snapshot.running;
    if (running !== state.running && !state.busy) {
      state.running = running;
      syncTransport();
    }

    if (running && !state.busy) {
      const mon = snapshot.monitor || {};
      state.monitor.enabled = !!mon.enabled;
      const box = $("#monitor-on");
      if (box && document.activeElement !== box) box.checked = !!mon.enabled;
    }

    const sub = $("#console-sub");
    if (sub) {
      if (snapshot.running) {
        const loaded = snapshot.loaded || {};
        const mon = snapshot.monitor || {};
        sub.textContent = `${loaded.name || "模型"} · ${snapshot.samplerate || 0} Hz${mon.enabled ? " · 耳机监听开" : ""}`;
      } else {
        sub.textContent = state.demo ? "预览模式 · 未连本机引擎" : "已连接本地引擎 · 待机";
      }
    }
  }

  function syncTransport() {
    const btn = $("#toggle-btn");
    const label = $("#toggle-label");
    const icon = $(".btn-ico use", btn);
    if (!btn) return;
    btn.classList.toggle("running", state.running);
    label.textContent = state.running ? "停止变声" : "开始变声";
    if (icon) icon.setAttribute("href", state.running ? "#i-stop" : "#i-play");
    if (!state.running) {
      $("#ctl-hint").textContent = state.demo ? "请先启动本地后台引擎" : "选择模型与设备后开始";
      $("#ctl-hint").classList.remove("bad");
    }
  }

  function setBusy(busy, label) {
    state.busy = busy;
    const btn = $("#toggle-btn");
    if (btn) btn.disabled = busy;
    if (label && $("#toggle-label")) $("#toggle-label").textContent = label;
  }

  /* ---------------------------------------------------------- 开始 / 停止 */
  async function startEngine() {
    if (state.busy) return;
    if (state.demo) return toast("未检测到本地引擎，请先双击桌面「一键打瓦变声」", "warn");
    const model = $("#model-select").value;
    if (!model) return toast("assets/weights 里没有模型", "bad");
    const monitorOn = $("#monitor-on").checked;
    setBusy(true, "加载中…");
    setState("starting", "加载中");
    $("#ctl-hint").textContent = "正在加载模型并预热 CUDA Graph（约 6～12 秒）";
    $("#ctl-hint").classList.remove("bad");
    log(`开始加载模型 ${model}`);

    try {
      const res = await api("/api/start", {
        model,
        index_path: indexPath($("#index-select").value),
        hostapi: $("#hostapi-select").value,
        input_device: $("#input-select").value,
        output_device: $("#output-select").value,
        sr_type: segmentValue("#sr-seg", "val"),
        mode: state.mode,
        monitor_device: monitorOn ? $("#monitor-device").value : "",
        monitor_gain: Number($("#monitor-gain").value),
        params: collectParams(),
      });
      state.running = true;
      state.dirty = false;
      setBusy(false);
      syncTransport();
      setState("running", "运行中");
      const snap = res.snapshot || {};
      renderSnapshot(snap);
      log(`变声已启动：${model}${monitorOn ? "（耳机监听开）" : ""}`, "ok");
      toast("变声已启动", "ok");
      $("#ctl-hint").textContent = `运行中 · ${snap.samplerate || ""} Hz · ${snap.monitor && snap.monitor.enabled ? "耳机监听开" : "仅虚拟声卡输出"}`;
    } catch (e) {
      state.running = false;
      setBusy(false);
      syncTransport();
      setState("error", "启动失败");
      $("#ctl-hint").textContent = e.message;
      $("#ctl-hint").classList.add("bad");
      log(`启动失败：${e.message}`, "bad");
      toast(`启动失败：${e.message}`, "bad");
    }
  }

  async function stopEngine() {
    if (state.busy) return;
    setBusy(true, "停止中…");
    try { await api("/api/stop", {}); } catch (e) { /* ignore */ }
    state.running = false;
    state.dirty = false;
    setBusy(false);
    syncTransport();
    setState("idle", "已停止");
    log("已停止");
  }

  function indexPath(label) {
    if (!label || label === "不使用索引") return "";
    const hit = (state.boot.indexes || []).find((p) => String(p).split(/[\\/]/).pop() === label);
    return hit || "";
  }

  /* ------------------------------------------------------------- 监听 */
  let monitorTimer = null;
  async function pushMonitor(enabled, quiet) {
    if (state.demo) return toast("请先连接本地引擎", "warn");
    const payload = {
      enabled: enabled !== undefined ? enabled : $("#monitor-on").checked,
      device: $("#monitor-device").value || "",
      gain: Number($("#monitor-gain").value),
    };
    try {
      const res = await api("/api/monitor", payload);
      const snapshot = res.snapshot || {};
      const real = !!(snapshot.monitor && snapshot.monitor.enabled);
      state.monitor.enabled = real;
      state.monitor.device = payload.device;
      state.monitor.gain = payload.gain;
      if (payload.enabled && !real && res.error) {
        toast(`监听打开失败：${res.error}`, "bad");
        $("#monitor-on").checked = false;
      } else if (payload.enabled && res.note) {
        toast("已记住：开始变声后自动监听", "ok");
      } else if (!quiet) {
        toast(real ? "耳机监听已打开" : "耳机监听已关闭", real ? "ok" : "");
      }
    } catch (e) {
      toast(`监听设置失败：${e.message}`, "bad");
    }
  }

  /* ---------------------------------------------------------- WebSocket */
  let socket = null;
  function connectSocket() {
    if (state.demo) return;
    if (socket) { try { socket.close(); } catch (e) {} socket = null; }
    try {
      socket = new WebSocket(state.wsUrl);
    } catch (e) { return; }
    socket.addEventListener("message", (event) => {
      try { renderSnapshot(JSON.parse(event.data)); } catch (e) { /* ignore */ }
    });
    socket.addEventListener("close", () => {
      if (!state.demo) window.setTimeout(connectSocket, 1800);
    });
    socket.addEventListener("error", () => socket && socket.close());
  }

  /* ------------------------------------------------------------- 事件 */
  function bindEvents() {
    if (state.eventsBound) return;
    state.eventsBound = true;

    // Apple Liquid Glass 主控卡鼠标跟随镜面高光
    const consoleCard = $("#console");
    if (consoleCard) {
      consoleCard.addEventListener("pointermove", (e) => {
        const rect = consoleCard.getBoundingClientRect();
        consoleCard.style.setProperty("--mx", `${(e.clientX - rect.left).toFixed(1)}px`);
        consoleCard.style.setProperty("--my", `${(e.clientY - rect.top).toFixed(1)}px`);
      });
    }

    $("#theme-btn").addEventListener("click", () => {
      const current = document.documentElement.getAttribute("data-theme");
      applyTheme(current === "dark" ? "light" : "dark", true);
    });

    $("#reconnect-btn").addEventListener("click", async () => {
      toast("正在尝试连接本机 127.0.0.1:7898…");
      await tryConnect(true);
    });

    $("#shutdown-btn").addEventListener("click", async () => {
      if (state.demo) return;
      if (!window.confirm("确定彻底停止变声并退出本机后台引擎进程？")) return;
      try {
        await api("/api/shutdown", {});
        toast("本地引擎已退出", "ok");
        log("本地引擎已关闭");
        state.running = false;
        state.demo = true;
        $("#demo-banner").hidden = false;
        $("#shutdown-btn").hidden = true;
        setState("idle", "引擎已退出");
        syncTransport();
        startAutoPoll();
      } catch (e) {
        toast(`退出失败：${e.message}`, "bad");
      }
    });

    $("#model-select").addEventListener("change", () => onModelChange(false));
    $("#index-select").addEventListener("change", () => { if (state.running) markDirty("索引"); });
    $("#refresh-models").addEventListener("click", async () => {
      if (state.demo) return toast("未连接本地引擎", "warn");
      const boot = await api("/api/bootstrap");
      state.boot = boot;
      fillSelect($("#model-select"), boot.models.map((m) => m.name), $("#model-select").value);
      onModelChange(true);
      toast("模型列表已刷新", "ok");
    });
    $("#open-models").addEventListener("click", async () => {
      if (state.demo) return toast("未连接本地引擎", "warn");
      try { await api("/api/open_models", {}); } catch (e) { toast("打开目录失败", "bad"); }
    });

    $("#save-preset-btn").addEventListener("click", async () => {
      if (state.demo) return toast("请先连接本地引擎", "warn");
      const name = window.prompt("给当前声线参数起个名字（例如：打瓦本命御姐）");
      if (!name || !name.trim()) return;
      try {
        const res = await api("/api/preset/save", { name: name.trim(), params: collectParams() });
        state.boot.user_presets = res.user_presets || {};
        buildPresets();
        toast(`已保存专属预设「${name.trim()}」`, "ok");
        log(`保存自定义预设：${name.trim()}`, "ok");
      } catch (e) {
        toast(e.message, "bad");
      }
    });

    $("#reload-devices").addEventListener("click", async () => {
      if (state.demo) return toast("未连接本地引擎", "warn");
      try {
        const res = await api("/api/reload_devices", {});
        state.boot.hostapis = res.hostapis;
        state.boot.devices = res.devices;
        fillSelect($("#hostapi-select"), res.hostapis, $("#hostapi-select").value);
        fillDevices($("#hostapi-select").value, {
          input_device: $("#input-select").value,
          output_device: $("#output-select").value,
        });
        toast("音频设备已刷新", "ok");
      } catch (e) { toast(e.message, "bad"); }
    });

    $("#hostapi-select").addEventListener("change", () => {
      fillDevices($("#hostapi-select").value);
      if (state.running) toast("设备类型已改，需重新开始", "warn");
    });
    $("#output-select").addEventListener("change", () => {
      fillMonitorDevices($("#hostapi-select").value, state.monitor.device);
    });
    $("#auto-vm").addEventListener("click", async () => {
      if (state.demo) return toast("未连接本地引擎", "warn");
      try {
        const res = await api("/api/voicemeeter", {});
        if (!res.found) return toast("没检测到虚拟声卡", "bad");
        fillSelect($("#hostapi-select"), state.boot.hostapis, res.hostapi);
        fillDevices(res.hostapi, { input_device: res.input_device, output_device: res.output_device });
        toast(`已匹配：${res.input_device} → ${res.output_device}`, "ok");
        log(`匹配虚拟声卡：${res.input_device} → ${res.output_device}`, "ok");
      } catch (e) { toast(`匹配失败：${e.message}`, "bad"); }
    });

    $("#sr-seg").addEventListener("click", (e) => {
      const btn = e.target.closest("button");
      if (!btn) return;
      setSegment("#sr-seg", "val", btn.dataset.val);
      if (state.running) markDirty("采样率");
    });
    $("#f0-seg").addEventListener("click", (e) => {
      const btn = e.target.closest("button");
      if (!btn) return;
      setSegment("#f0-seg", "val", btn.dataset.val);
      if (state.running) markDirty("音高算法");
    });
    $("#denoise-seg").addEventListener("click", (e) => {
      const btn = e.target.closest("button");
      if (!btn) return;
      setSegment("#denoise-seg", "val", btn.dataset.val);
      if (state.running) markDirty("降噪引擎");
    });
    $("#mode-seg").addEventListener("click", async (e) => {
      const btn = e.target.closest("button");
      if (!btn) return;
      setSegment("#mode-seg", "mode", btn.dataset.mode);
      state.mode = btn.dataset.mode;
      if (!state.demo) {
        try { await api("/api/mode", { mode: state.mode }); } catch (err) { /* ignore */ }
      }
      log(state.mode === "vc" ? "切换到变声" : "切换到监听原声");
    });

    $("#keep-unvoiced").addEventListener("change", () => { state.params.keep_unvoiced = $("#keep-unvoiced").checked; pushHot(); });
    $("#voice-eq").addEventListener("change", () => { state.params.voice_eq = $("#voice-eq").checked; pushHot(); });
    $("#smart-idle").addEventListener("change", () => { state.params.smart_idle = $("#smart-idle").checked; pushHot(); });

    $("#auto-start-on").addEventListener("change", async () => {
      if (state.demo) return;
      try {
        await api("/api/auto_start", { enabled: $("#auto-start-on").checked });
        toast($("#auto-start-on").checked ? "已开启：下次启动服务自动开始变声" : "已关闭自动开始变声", "ok");
      } catch (e) { toast(e.message, "bad"); }
    });

    $("#auto-pitch").addEventListener("click", async () => {
      if (state.demo) return toast("请先连接本地引擎", "warn");
      if (!state.running) return toast("请先点「开始变声」，正常说 3 秒话再点一键定调", "warn");
      try {
        const res = await api("/api/calibrate_pitch", { target_hz: 220, apply: true });
        setSlider("pitch", res.recommended_pitch);
        toast(`已自动定调为 ${res.recommended_pitch > 0 ? "+" : ""}${res.recommended_pitch}（原声 ${res.median_f0} Hz → 220 Hz）`, "ok");
        log(`自动定调：原声 ${res.median_f0} Hz → ${res.recommended_pitch > 0 ? "+" : ""}${res.recommended_pitch}`, "ok");
      } catch (e) { toast(e.message, "warn"); }
    });

    $$(".slider[data-key]").forEach((row) => {
      const key = row.dataset.key;
      const input = $('input[type="range"]', row);
      input.addEventListener("input", () => {
        setSlider(key, Number(input.value));
        if (HOT_KEYS.includes(key)) pushHot();
      });
      if (PERF_KEYS.includes(key)) input.addEventListener("change", () => markDirty("性能参数"));
    });
    $("#denoise-out").addEventListener("change", () => markDirty("输出降噪"));

    $("#monitor-on").addEventListener("change", () => {
      if ($("#monitor-on").checked && !$("#monitor-device").value) {
        $("#monitor-on").checked = false;
        return toast("先选择一个监听设备", "warn");
      }
      pushMonitor();
    });
    $("#monitor-device").addEventListener("change", () => {
      if ($("#monitor-on").checked) pushMonitor(true, true);
      else state.monitor.device = $("#monitor-device").value;
    });
    $("#monitor-gain").addEventListener("input", () => {
      setRangePct($("#monitor-gain"));
      $("#monitor-gain-val").textContent = Number($("#monitor-gain").value).toFixed(2);
      if ($("#monitor-on").checked) {
        clearTimeout(monitorTimer);
        monitorTimer = window.setTimeout(() => pushMonitor(true, true), 160);
      }
    });

    $("#toggle-btn").addEventListener("click", () => (state.running ? stopEngine() : startEngine()));
    $("#clear-log").addEventListener("click", () => { logRows.length = 0; renderLog(); });

    const openDrawer = () => {
      $("#drawer-mask").hidden = false;
      $("#drawer").hidden = false;
      requestAnimationFrame(() => {
        $("#drawer-mask").classList.add("open");
        $("#drawer").classList.add("open");
      });
    };
    const closeDrawer = () => {
      $("#drawer-mask").classList.remove("open");
      $("#drawer").classList.remove("open");
      window.setTimeout(() => {
        $("#drawer-mask").hidden = true;
        $("#drawer").hidden = true;
      }, 280);
    };
    $("#help-btn").addEventListener("click", openDrawer);
    $("#drawer-close").addEventListener("click", closeDrawer);
    $("#drawer-mask").addEventListener("click", closeDrawer);

    document.addEventListener("keydown", (e) => {
      if (e.ctrlKey && e.key === "Enter") {
        e.preventDefault();
        state.running ? stopEngine() : startEngine();
      }
      if (e.key === "Escape") closeDrawer();
    });
  }

  /* ------------------------------------------------ 双源探测 + 自动直连 */
  async function probeEngine() {
    const isLocal = location.hostname === "127.0.0.1" || location.hostname === "localhost";
    const candidates = isLocal
      ? [{ http: "", ws: `${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`, remote: false }]
      : [{ http: LOCAL_HTTP, ws: LOCAL_WS, remote: true }];

    for (const c of candidates) {
      try {
        const ctrl = new AbortController();
        const tid = window.setTimeout(() => ctrl.abort(), 1600);
        const res = await fetch(c.http + "/api/bootstrap", { signal: ctrl.signal });
        window.clearTimeout(tid);
        if (!res.ok) continue;
        const data = await res.json();
        if (data && data.ok) return { data, ...c };
      } catch (e) { /* ignore */ }
    }
    return null;
  }

  function startAutoPoll() {
    if (state.pollTimer) return;
    state.pollTimer = window.setInterval(async () => {
      if (!state.demo) return stopAutoPoll();
      await tryConnect(false);
    }, 3000);
  }

  function stopAutoPoll() {
    if (state.pollTimer) {
      window.clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
  }

  async function tryConnect(manual) {
    const hit = await probeEngine();
    if (hit) {
      stopAutoPoll();
      const wasDemo = state.demo;
      state.apiBase = hit.http;
      state.wsUrl = hit.ws;
      state.isRemoteOrigin = hit.remote;
      state.boot = hit.data;
      state.demo = false;
      $("#demo-banner").hidden = true;
      $("#shutdown-btn").hidden = false;
      document.documentElement.dataset.mode = "live";
      $("#conn-meta").textContent = hit.remote ? "已直连本机 7898 · Liquid Glass" : "RVC v2 · 0.6 Liquid Glass";
      document.title = "变声台 · RVC Voice Studio";
      buildPresets();
      applySettings(state.boot.settings || {}, state.boot.engine || {});
      bindEvents();
      connectSocket();
      renderSnapshot(state.boot.snapshot || {});
      syncTransport();
      log(`${hit.remote ? "已从网页直连本机引擎" : "本地引擎就绪"} · 模型 ${(state.boot.models || []).length} 个`, "ok");
      if (wasDemo || manual) toast("已成功连接本地变声引擎！", "ok");
      return true;
    }

    if (!state.boot) {
      state.boot = DEMO;
      state.demo = true;
      $("#demo-banner").hidden = false;
      $("#shutdown-btn").hidden = true;
      document.documentElement.dataset.mode = "demo";
      setState("idle", "等待本地引擎");
      buildPresets();
      applySettings(DEMO.settings, DEMO.engine);
      bindEvents();
      renderLog();
      renderSnapshot(DEMO.snapshot);
      syncTransport();
      log("未检测到本机 127.0.0.1:7898 服务，正在后台等待连接…", "warn");
      startAutoPoll();
    } else if (manual) {
      toast("仍未检测到本地引擎，请先双击桌面「一键打瓦变声」", "warn");
    }
    return false;
  }

  document.addEventListener("DOMContentLoaded", () => {
    initTheme();
    tryConnect(false);
  });
})();
