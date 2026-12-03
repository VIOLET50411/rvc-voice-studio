# -*- coding: utf-8 -*-
"""RVC 实时变声器 · 本地引擎与网页控制台服务

- 本地访问：http://127.0.0.1:7898
- GitHub Pages 直连：https://violet50411.github.io/rvc-voice-studio/（通过受控 CORS + PNA 直连本机 7898）
- 支持 --auto-start / 静默后台启动 / 一键退出后台服务
"""
import asyncio
import json
import os
import sys
import threading
import time
import webbrowser

SERVER_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(SERVER_DIR)
if sys.stdout is None or sys.stderr is None:
    _log_fh = open(os.path.join(ROOT_DIR, "server.log"), "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = _log_fh
    if sys.stderr is None:
        sys.stderr = _log_fh
RVC_ROOT = os.environ.get("RVC_ROOT", r"E:\RVC\RVC-WebUI")
if RVC_ROOT not in sys.path:
    sys.path.insert(0, RVC_ROOT)
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)
else:
    sys.path.remove(SERVER_DIR)
    sys.path.insert(0, SERVER_DIR)
os.chdir(RVC_ROOT)
NOW_DIR = ROOT_DIR

NO_BROWSER = False
FORCE_AUTO_START = False
if "--no-browser" in sys.argv:
    sys.argv.remove("--no-browser")
    NO_BROWSER = True
if "--auto-start" in sys.argv:
    sys.argv.remove("--auto-start")
    FORCE_AUTO_START = True
if os.environ.get("RVC_WEB_NO_BROWSER") == "1":
    NO_BROWSER = True
if os.environ.get("RVC_AUTO_START") == "1":
    FORCE_AUTO_START = True

import uvicorn
from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from rvc_engine import (
    DEFAULT_PARAMS,
    MODEL_DIR,
    Engine,
    delete_user_preset,
    load_user_presets,
    read_model_info,
    save_user_preset,
    scan_indexes,
    scan_models,
)

PORT = int(os.environ.get("RVC_WEB_PORT", "7898"))
WEB_DIR = ROOT_DIR

# 仅允许本机与你的 GitHub Pages 域名跨域连入本地引擎，防止任意第三方网页探测本地端口
TRUSTED_ORIGINS = {
    "https://violet50411.github.io",
    f"http://127.0.0.1:{PORT}",
    f"http://localhost:{PORT}",
    "http://127.0.0.1:7898",
    "http://localhost:7898",
}

# 场景预设：键 = 显示名，值 = 参数
PRESETS = {
    "无畏契约·打瓦自然（推荐）": {
        "pitch": 12, "formant": 0.05, "index_rate": 0.56, "protect": 0.32,
        "intonation": 1.08, "denasal": 0.55, "rms_mix_rate": 0.25, "threhold": -48, "vad_threshold": 0.38,
        "block_time": 0.22, "crossfade_length": 0.05, "extra_time": 2.00,
        "f0": "rmvpe", "denoise_mode": "rnnoise", "denoise_strength": 0.90,
        "I_noise_reduce": True, "O_noise_reduce": False,
        "keep_unvoiced": True, "voice_eq": True, "smart_idle": True, "out_gain_db": 2.0,
    },
    "自然真声·御姐": {
        "pitch": 11, "formant": 0.0, "index_rate": 0.58, "protect": 0.33,
        "intonation": 1.05, "denasal": 0.55, "rms_mix_rate": 0.25, "threhold": -48, "vad_threshold": 0.38,
        "block_time": 0.24, "crossfade_length": 0.06, "extra_time": 2.20,
        "f0": "rmvpe", "denoise_mode": "rnnoise", "denoise_strength": 0.90,
        "I_noise_reduce": True, "O_noise_reduce": False,
        "keep_unvoiced": True, "voice_eq": True, "smart_idle": True, "out_gain_db": 2.0,
    },
    "去鼻音·清澈女声": {
        "pitch": 12, "formant": 0.0, "index_rate": 0.60, "protect": 0.32,
        "intonation": 1.06, "denasal": 0.78, "rms_mix_rate": 0.25, "threhold": -48, "vad_threshold": 0.38,
        "block_time": 0.24, "crossfade_length": 0.06, "extra_time": 2.20,
        "f0": "rmvpe", "denoise_mode": "rnnoise", "denoise_strength": 0.90,
        "I_noise_reduce": True, "O_noise_reduce": False,
        "keep_unvoiced": True, "voice_eq": True, "smart_idle": True, "out_gain_db": 2.0,
    },
    "清晰报点·强防键盘": {
        "pitch": 12, "formant": 0.0, "index_rate": 0.55, "protect": 0.30,
        "intonation": 1.05, "denasal": 0.55, "rms_mix_rate": 0.22, "threhold": -42, "vad_threshold": 0.52,
        "block_time": 0.20, "crossfade_length": 0.05, "extra_time": 1.80,
        "f0": "rmvpe", "denoise_mode": "rnnoise", "denoise_strength": 0.95,
        "I_noise_reduce": True, "O_noise_reduce": False,
        "keep_unvoiced": True, "voice_eq": True, "smart_idle": True, "out_gain_db": 2.5,
    },
    "温柔甜美·年轻女声": {
        "pitch": 13, "formant": 0.16, "index_rate": 0.56, "protect": 0.34,
        "intonation": 1.12, "denasal": 0.55, "rms_mix_rate": 0.26, "threhold": -48, "vad_threshold": 0.38,
        "block_time": 0.24, "crossfade_length": 0.06, "extra_time": 2.20,
        "f0": "rmvpe", "denoise_mode": "rnnoise", "denoise_strength": 0.90,
        "I_noise_reduce": True, "O_noise_reduce": False,
        "keep_unvoiced": True, "voice_eq": True, "smart_idle": True, "out_gain_db": 2.0,
    },
    "唱歌·高保真": {
        "pitch": 12, "formant": 0.0, "index_rate": 0.65, "protect": 0.38,
        "intonation": 1.00, "denasal": 0.35, "rms_mix_rate": 0.35, "threhold": -60, "vad_threshold": 0.0,
        "block_time": 0.40, "crossfade_length": 0.10, "extra_time": 3.20,
        "f0": "rmvpe", "denoise_mode": "off", "denoise_strength": 0.50,
        "I_noise_reduce": False, "O_noise_reduce": False,
        "keep_unvoiced": True, "voice_eq": True, "smart_idle": False, "out_gain_db": 1.0,
    },
}

app = FastAPI(title="RVC 变声台")
engine = Engine()
_lock = threading.Lock()


@app.middleware("http")
async def cors_and_pna_middleware(request: Request, call_next):
    """支持 https://violet50411.github.io 通过 Chrome/Edge Private Network Access 直连 127.0.0.1"""
    origin = request.headers.get("origin", "")
    allowed = origin in TRUSTED_ORIGINS
    if request.method == "OPTIONS" and allowed:
        headers = {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type, Authorization",
            "Access-Control-Max-Age": "86400",
            "Vary": "Origin",
        }
        if request.headers.get("access-control-request-private-network") == "true":
            headers["Access-Control-Allow-Private-Network"] = "true"
        return Response(status_code=204, headers=headers)

    response = await call_next(request)
    if request.url.path in ("/", "/index.html", "/style.css", "/app.js", "/manifest.json"):
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
    if allowed:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
        if request.headers.get("access-control-request-private-network") == "true":
            response.headers["Access-Control-Allow-Private-Network"] = "true"
    return response


class MainThreadDispatcher:
    """PortAudio / WASAPI 必须在创建引擎的线程里调用，否则报 WDM-KS 错误"""

    def __init__(self):
        import queue

        self.q = queue.Queue()
        self.ready = threading.Event()
        self._stop = False

    def call(self, fn, *args, **kwargs):
        box = {"event": threading.Event(), "result": None, "error": None}
        self.q.put((fn, args, kwargs, box))
        box["event"].wait()
        if box["error"] is not None:
            raise box["error"]
        return box["result"]

    def shutdown(self):
        self._stop = True
        self.q.put((None, (), {}, None))

    def loop(self):
        self.ready.set()
        while not self._stop:
            fn, args, kwargs, box = self.q.get()
            if fn is None:
                break
            try:
                box["result"] = fn(*args, **kwargs)
            except Exception as e:  # noqa: BLE001
                box["error"] = e
            finally:
                box["event"].set()


dispatcher = MainThreadDispatcher()


def ok(**kw):
    d = {"ok": True}
    d.update(kw)
    return JSONResponse(d)


def err(msg, code=400):
    return JSONResponse({"ok": False, "error": str(msg)}, status_code=code)


@app.get("/")
def index():
    path = os.path.join(WEB_DIR, "index.html")
    if not os.path.isfile(path):
        return JSONResponse({"error": "index.html 缺失"}, status_code=500)
    return FileResponse(path, media_type="text/html; charset=utf-8")


@app.get("/api/bootstrap")
def bootstrap():
    gpu, vram = "", 0
    try:
        import torch

        if torch.cuda.is_available():
            gpu = torch.cuda.get_device_name(0)
            vram = round(torch.cuda.get_device_properties(0).total_memory / 1024 ** 3, 1)
    except Exception:
        pass
    return {
        "ok": True,
        "hostapis": engine.hostapis,
        "devices": engine.device_map,
        "models": scan_models(),
        "indexes": scan_indexes(),
        "settings": engine.settings,
        "presets": PRESETS,
        "user_presets": load_user_presets(),
        "default_params": DEFAULT_PARAMS,
        "engine": {
            "device": engine.config.device,
            "half": bool(engine.config.is_half),
            "gpu": gpu,
            "vram_total": vram,
            "port": PORT,
        },
        "snapshot": engine.snapshot(),
    }


@app.post("/api/start")
async def api_start(payload: dict):
    def work():
        with _lock:
            return dispatcher.call(
                engine.start,
                payload.get("model", ""),
                payload.get("index_path", ""),
                payload.get("hostapi", ""),
                payload.get("input_device", ""),
                payload.get("output_device", ""),
                payload.get("sr_type", "device"),
                payload.get("params") or {},
                payload.get("mode", "vc"),
                payload.get("monitor_device", ""),
                float(payload.get("monitor_gain", 1.0) or 1.0),
            )

    try:
        snap = await asyncio.get_event_loop().run_in_executor(None, work)
        return ok(snapshot=snap)
    except Exception as e:
        return err(str(e) or "启动失败", 500)


@app.post("/api/stop")
async def api_stop():
    with _lock:
        dispatcher.call(engine.stop)
    return ok(snapshot=engine.snapshot())


@app.post("/api/hot")
async def api_hot(payload: dict):
    dispatcher.call(engine.update_hot, payload.get("params") or {})
    return ok()


@app.post("/api/mode")
async def api_mode(payload: dict):
    mode = payload.get("mode", "vc")
    engine.function = mode if mode in ("vc", "im") else "vc"
    engine.mode = engine.function
    if engine.status == "running":
        engine.status_text = "运行中（%s）" % ("变声" if engine.function == "vc" else "监听")
    return ok(mode=engine.function)


@app.post("/api/monitor")
async def api_monitor(payload: dict):
    """开关耳机监听：{enabled, device, gain}"""
    res = dispatcher.call(
        engine.set_monitor,
        bool(payload.get("enabled", False)),
        payload.get("device") or "",
        payload.get("gain"),
    )
    return ok(**res, snapshot=engine.snapshot())


@app.post("/api/auto_start")
async def api_auto_start(payload: dict):
    val = dispatcher.call(engine.set_auto_start, bool(payload.get("enabled", False)))
    return ok(auto_start=val)


@app.post("/api/preset/save")
async def api_preset_save(payload: dict):
    try:
        user_presets = save_user_preset(payload.get("name", ""), payload.get("params") or {})
        return ok(user_presets=user_presets)
    except Exception as e:
        return err(str(e), 400)


@app.post("/api/preset/delete")
async def api_preset_delete(payload: dict):
    user_presets = delete_user_preset(payload.get("name", ""))
    return ok(user_presets=user_presets)


@app.post("/api/reload_devices")
async def api_reload():
    dispatcher.call(engine.refresh_devices)
    return ok(hostapis=engine.hostapis, devices=engine.device_map)


@app.post("/api/voicemeeter")
async def api_voicemeeter():
    hit = engine.match_voicemeeter()
    if not hit:
        return ok(found=False)
    hostapi, in_dev, out_dev = hit
    engine.settings.update(
        {"hostapi": hostapi, "input_device": in_dev, "output_device": out_dev}
    )
    return ok(found=True, hostapi=hostapi, input_device=in_dev, output_device=out_dev)


@app.post("/api/open_models")
async def api_open_models():
    try:
        os.startfile(MODEL_DIR)
        return ok()
    except Exception as e:
        return err(e)


@app.post("/api/model_info")
async def api_model_info(payload: dict):
    name = payload.get("name", "")
    for m in scan_models():
        if m["name"] == name:
            return ok(info=read_model_info(m["pth"]), model=m)
    return err("模型不存在")


@app.post("/api/calibrate_pitch")
async def api_calibrate_pitch(payload: dict):
    """根据最近说话的原始 F0 自动推算最自然的男变女半音数。"""
    target_hz = float(payload.get("target_hz", 220.0) or 220.0)
    apply_now = bool(payload.get("apply", True))
    res = dispatcher.call(engine.calibrate_pitch, target_hz, apply_now)
    if not res.get("ok"):
        return err(res.get("error") or "无法定调", 400)
    return ok(**res)


@app.post("/api/reset_f0")
async def api_reset_f0():
    dispatcher.call(engine.reset_f0_stats)
    return ok()


@app.post("/api/shutdown")
async def api_shutdown():
    """优雅停止音频流并退出后台进程（供无窗口静默模式与网页一键退出使用）"""
    def _exit_later():
        time.sleep(0.25)
        try:
            with _lock:
                dispatcher.call(engine.stop)
        except Exception:
            pass
        dispatcher.shutdown()
        os._exit(0)

    threading.Thread(target=_exit_later, daemon=True).start()
    return ok(shutting_down=True)


@app.websocket("/ws")
async def ws(sock: WebSocket):
    origin = sock.headers.get("origin", "")
    if origin and origin not in TRUSTED_ORIGINS:
        await sock.close(code=1008)
        return
    await sock.accept()
    try:
        while True:
            await sock.send_text(json.dumps(engine.snapshot(), ensure_ascii=False))
            await asyncio.sleep(0.1)
    except WebSocketDisconnect:
        pass
    except Exception:
        pass


def should_open_browser():
    return not NO_BROWSER


app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")


def open_browser():
    time.sleep(1.2)
    try:
        webbrowser.open("http://127.0.0.1:%d" % PORT)
    except Exception:
        pass


def auto_start_worker():
    dispatcher.ready.wait(timeout=10.0)
    time.sleep(0.4)
    try:
        print(" [自动启动] 正在按上次配置加载模型并开启变声…")
        with _lock:
            dispatcher.call(engine.start_from_saved)
        print(" [自动启动] 变声已就绪，可直接进游戏说话！")
    except Exception as e:
        print(" [自动启动] 失败（可在网页端手动开启）:", e)


def port_in_use(port):
    import socket

    s = socket.socket()
    s.settimeout(0.3)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()


if __name__ == "__main__":
    if port_in_use(PORT):
        print("检测到变声台已经在运行，直接使用现有服务：http://127.0.0.1:%d" % PORT)
        if should_open_browser():
            webbrowser.open("http://127.0.0.1:%d" % PORT)
            time.sleep(1.0)
        sys.exit(0)
    print("=" * 58)
    print(" RVC 实时变声台 · 本地引擎服务")
    print(" 本地地址 : http://127.0.0.1:%d" % PORT)
    print(" 在线面板 : https://violet50411.github.io/rvc-voice-studio/")
    print(" 关闭窗口或点击网页右上角「退出服务」即可停止")
    print("=" * 58)
    if should_open_browser():
        threading.Thread(target=open_browser, daemon=True).start()
    else:
        print(" 静默模式：后台运行中（未自动弹窗）")

    if FORCE_AUTO_START or engine.settings.get("auto_start", False):
        threading.Thread(target=auto_start_worker, daemon=True).start()

    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning")
    )
    threading.Thread(target=server.run, daemon=True).start()
    try:
        dispatcher.loop()
    except KeyboardInterrupt:
        pass
