# -*- coding: utf-8 -*-
"""RVC 实时变声引擎（无界面 · 全面升级版）

链路：
  麦克风 → 80Hz 高通滤噪 → RNNoise 神经降噪 & 10ms VAD
        → 智能迟滞人声门（拦键盘/鼠标瞬态声，Attack/Hold/Release 保尾音）
        → RVC v2 推理（保留清辅音无声激励 + 清辅音保护 protect + 语调曲线 intonation + CUDA Graph）
        → 音量包络融合 → SOLA 相位对齐拼接
        → 自然度母带后处理（85Hz 高通 + 轻度女声 EQ + 柔膝压缩 + 软限幅）
        → 虚拟声卡输出 + 独立耳机监听
"""
import collections
import json
import math
import os
import re
import threading
import time
import traceback

import numpy as np
import torch

SERVER_DIR = os.path.dirname(os.path.abspath(__file__))
RVC_ROOT = os.environ.get("RVC_ROOT", r"E:\RVC\RVC-WebUI")
if RVC_ROOT not in os.sys.path:
    os.sys.path.insert(0, RVC_ROOT)
if SERVER_DIR not in os.sys.path:
    os.sys.path.insert(0, SERVER_DIR)
else:
    os.sys.path.remove(SERVER_DIR)
    os.sys.path.insert(0, SERVER_DIR)
NOW_DIR = RVC_ROOT

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ["OMP_NUM_THREADS"] = "4"
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

from audio_dsp import (  # noqa: E402
    HAS_RNNOISE,
    DeNasalFilter,
    InputLeveler,
    RNNoiseProcessor,
    SmartVoiceGate,
    VoicePostProcessor,
    create_input_hpf,
)

CONFIG_PATH = os.path.join(NOW_DIR, "configs", "config.json")
USER_PRESETS_PATH = os.path.join(NOW_DIR, "configs", "user_presets.json")
MODEL_DIR = os.path.join(NOW_DIR, "assets", "weights")
INDEX_DIRS = [os.path.join(NOW_DIR, "assets", "indices"), os.path.join(NOW_DIR, "logs")]

F0_METHODS = ("pm", "rmvpe", "fcpe")
DENOISE_MODES = ("rnnoise", "rnnoise+torchgate", "torchgate", "off")

DEFAULT_PARAMS = {
    "pitch": 11,
    "formant": 0.0,
    "index_rate": 0.58,
    "protect": 0.33,
    "intonation": 1.05,
    "denasal": 0.55,
    "rms_mix_rate": 0.25,
    "threhold": -45,
    "vad_threshold": 0.50,
    "block_time": 0.24,
    "crossfade_length": 0.06,
    "extra_time": 2.20,
    "f0": "rmvpe",
    "denoise_mode": "rnnoise" if HAS_RNNOISE else "torchgate",
    "I_noise_reduce": True,
    "O_noise_reduce": False,
    "keep_unvoiced": True,
    "voice_eq": True,
    "smart_idle": True,
    "out_gain_db": 2.0,
    "denoise_strength": 0.90,
}

HOT_PARAMS = (
    "pitch",
    "formant",
    "index_rate",
    "protect",
    "intonation",
    "denasal",
    "rms_mix_rate",
    "threhold",
    "vad_threshold",
    "out_gain_db",
    "denoise_strength",
    "keep_unvoiced",
    "voice_eq",
    "smart_idle",
)
RESTART_PARAMS = (
    "block_time",
    "crossfade_length",
    "extra_time",
    "f0",
    "denoise_mode",
    "I_noise_reduce",
    "O_noise_reduce",
)


def read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf8") as f:
            return json.load(f)
    except Exception:
        return default


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_user_presets():
    data = read_json(USER_PRESETS_PATH, {})
    return data if isinstance(data, dict) else {}


def save_user_preset(name, params):
    clean = str(name or "").strip()[:28]
    if not clean:
        raise ValueError("预设名不能为空")
    presets = load_user_presets()
    filtered = {}
    for k in DEFAULT_PARAMS:
        if k in params:
            filtered[k] = params[k]
    presets[clean] = filtered
    write_json(USER_PRESETS_PATH, presets)
    return presets


def delete_user_preset(name):
    presets = load_user_presets()
    presets.pop(str(name or "").strip(), None)
    write_json(USER_PRESETS_PATH, presets)
    return presets


def _gpu_rms_envelope(wav_1d, frame_length, hop_length, target_len):
    """纯 GPU 计算帧级 RMS 包络并线性插值到样本长度（替代慢速 CPU librosa.feature.rms 往返拷贝）。"""
    import torch.nn.functional as F

    pad = frame_length // 2
    sq = (wav_1d * wav_1d).view(1, 1, -1)
    sq_pad = F.pad(sq, (pad, pad), mode="replicate")
    mean_sq = F.avg_pool1d(sq_pad, kernel_size=frame_length, stride=hop_length)
    rms = torch.sqrt(mean_sq + 1e-10)
    return F.interpolate(rms, size=target_len + 1, mode="linear", align_corners=True)[0, 0, :-1]


def find_index_for(name):
    """按同名 / 包含关系给模型找 .index"""
    candidates = []
    for d in INDEX_DIRS:
        if not os.path.isdir(d):
            continue
        for root, _dirs, files in os.walk(d):
            for f in files:
                if f.lower().endswith(".index"):
                    candidates.append(os.path.join(root, f))
    if not candidates:
        return ""
    stems = {os.path.splitext(os.path.basename(c))[0]: c for c in candidates}
    if name in stems:
        return stems[name]
    low = name.lower()
    for stem, path in stems.items():
        if low in stem.lower() or stem.lower() in low:
            return path
    return ""


def scan_models():
    out = []
    if not os.path.isdir(MODEL_DIR):
        return out
    for f in sorted(os.listdir(MODEL_DIR)):
        if not f.lower().endswith((".pth", ".pt")):
            continue
        name = os.path.splitext(f)[0]
        pth = os.path.join(MODEL_DIR, f)
        out.append(
            {
                "name": name,
                "pth": pth,
                "index": find_index_for(name),
                "size_mb": round(os.path.getsize(pth) / 1024 ** 2, 1),
            }
        )
    return out


def scan_indexes():
    out = []
    for d in INDEX_DIRS:
        if not os.path.isdir(d):
            continue
        for root, _dirs, files in os.walk(d):
            for f in files:
                if f.lower().endswith(".index"):
                    out.append(os.path.join(root, f))
    return sorted(out)


def read_model_info(pth_path):
    """只读元信息（weights_only 严格模式，安全）"""
    try:
        cpt = torch.load(pth_path, map_location="cpu", weights_only=True)
        cfg = cpt.get("config") or []
        return {
            "version": cpt.get("version", "v1"),
            "f0": cpt.get("f0", 1),
            "sr": cfg[-1] if cfg else None,
            "speakers": int(cpt["weight"]["emb_g.weight"].shape[0])
            if "weight" in cpt and "emb_g.weight" in cpt["weight"]
            else 0,
            "ok": True,
        }
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


def level_pct(samples):
    arr = np.asarray(samples, dtype="float32")
    if arr.size == 0:
        return 0
    rms = float(np.sqrt(np.mean(np.square(arr)) + 1e-12))
    db = 20.0 * np.log10(rms + 1e-9)
    return int(max(0, min(100, (db + 60.0) / 60.0 * 100)))


class Engine:
    """实时变声引擎。线程安全：start/stop 由服务端串行调用"""

    def __init__(self):
        import sounddevice as sd
        from configs.config import Config

        self.sd = sd
        self.config = Config()
        self.stream = None
        self.mon_stream = None
        self.mon_device = ""
        self.mon_gain = 1.0
        self.mon_enabled = False
        self.mon_queue = collections.deque()
        self.mon_leftover = None
        self.mon_lock = threading.Lock()
        self.mon_frames = 1024
        self.mon_channels = 2
        self.mon_over = 0
        self.running = False
        self.function = "vc"  # vc | im
        self.mode = "vc"
        self.status = "idle"
        self.status_text = "未启动"
        self.last_error = ""
        self.metrics = {
            "infer_ms": 0.0,
            "vu_in": 0,
            "vu_out": 0,
            "callbacks": 0,
            "vad_prob": 0.0,
            "gate_open": False,
            "f0_median": 0.0,
        }
        self.loaded = None  # 当前模型信息
        self.hostapis = []
        self.device_map = {}
        self.rnnoise = None
        self.input_hpf = None
        self.input_leveler = None
        self.pre_denasal = None
        self.voice_gate = None
        self.post_proc = None
        self._silent_blocks = 0
        self.settings = self._load_settings()
        self.refresh_devices()
        self._resolve_defaults()

    def _resolve_defaults(self):
        s = self.settings
        hostapi = self.pick_hostapi(s.get("hostapi", ""))
        s["hostapi"] = hostapi
        ins = self.device_map.get(hostapi, {}).get("inputs", [])
        outs = self.device_map.get(hostapi, {}).get("outputs", [])
        if s.get("input_device") not in ins or s.get("output_device") not in outs:
            i, o = self._default_devices(hostapi)
            s["input_device"], s["output_device"] = i, o
        if not s.get("model"):
            models = scan_models()
            prefer = None
            for m in models:
                if "yujie_yalin" in m["name"].lower():
                    prefer = m
                    break
            if prefer is None:
                for m in models:
                    if "tsuruji" in m["name"].lower():
                        prefer = m
                        break
            if prefer is None and models:
                prefer = models[0]
            if prefer:
                s["model"] = prefer["name"]
                s["index_path"] = prefer["index"]
        if not s.get("monitor_device"):
            outs = [
                d
                for d in self.device_map.get(hostapi, {}).get("outputs", [])
                if d != s.get("output_device")
            ]
            pref = ""
            for d in outs:
                low = d.lower()
                if "耳机" in d or "headphone" in low:
                    pref = d
                    break
            s["monitor_device"] = pref or (outs[0] if outs else "")

    # ------------------------------------------------------------------
    # 设备
    # ------------------------------------------------------------------
    def refresh_devices(self):
        sd = self.sd
        sd._terminate()
        sd._initialize()
        devices = sd.query_devices()
        hostapis = sd.query_hostapis()
        for h in hostapis:
            for idx in h["devices"]:
                devices[idx]["hostapi_name"] = h["name"]
        self.hostapis = [h["name"] for h in hostapis]
        self.device_map = {h: {"inputs": [], "outputs": []} for h in self.hostapis}
        self.dev_indices = {h: {"inputs": [], "outputs": []} for h in self.hostapis}
        for d in devices:
            h = d["hostapi_name"]
            if h not in self.device_map:
                continue
            if d["max_input_channels"] > 0:
                self.device_map[h]["inputs"].append(d["name"])
                self.dev_indices[h]["inputs"].append(d["index"])
            if d["max_output_channels"] > 0:
                self.device_map[h]["outputs"].append(d["name"])
                self.dev_indices[h]["outputs"].append(d["index"])
        return self.device_map

    def _default_devices(self, hostapi):
        try:
            in_idx, out_idx = self.sd.default.device
            ins = self.device_map[hostapi]["inputs"]
            outs = self.device_map[hostapi]["outputs"]
            iidx = self.dev_indices[hostapi]["inputs"]
            oidx = self.dev_indices[hostapi]["outputs"]
            in_dev = ins[iidx.index(in_idx)] if in_idx in iidx else (ins[0] if ins else "")
            out_dev = outs[oidx.index(out_idx)] if out_idx in oidx else (outs[0] if outs else "")
            return in_dev, out_dev
        except Exception:
            ins = self.device_map.get(hostapi, {}).get("inputs", [])
            outs = self.device_map.get(hostapi, {}).get("outputs", [])
            return (ins[0] if ins else ""), (outs[0] if outs else "")

    def pick_hostapi(self, saved=""):
        if saved in self.hostapis:
            return saved
        if "Windows WASAPI" in self.hostapis:
            return "Windows WASAPI"
        return self.hostapis[0] if self.hostapis else ""

    def match_voicemeeter(self):
        """自动匹配虚拟声卡，返回 (hostapi, in_dev, out_dev) 或 None

        - Voicemeeter：RVC 输入取 VoiceMeeter Output，输出取 VoiceMeeter Aux Input
        - VB-CABLE：RVC 输入用真实麦克风，输出写进 CABLE Input
          （QQ/游戏那边再从 CABLE Output 这个"假麦克风"取声）
        """
        host_order = sorted(self.device_map.keys(), key=lambda h: 0 if "WASAPI" in h else 1)

        # 1) Voicemeeter
        vm_in = ("voicemeeter output", "voicemeeter aux output", "voicemeeter vaio3 output")
        vm_out = ("voicemeeter aux input", "voicemeeter input", "voicemeeter vaio3 input")
        for h in host_order:
            devs = self.device_map[h]
            for d in devs["inputs"]:
                if any(w in d.lower() for w in vm_in):
                    for od in devs["outputs"]:
                        if any(w in od.lower() for w in vm_out):
                            return h, d, od

        # 2) VB-CABLE
        for h in host_order:
            devs = self.device_map[h]
            out_dev = ""
            for od in devs["outputs"]:
                if "cable input" in od.lower():
                    out_dev = od
                    break
            if not out_dev:
                continue
            mic = ""
            for d in devs["inputs"]:
                low = d.lower()
                if "cable output" in low or "stereo mix" in low or "立体声混音" in low:
                    continue
                # NVIDIA Broadcast 在未配置音源时会输出纯 0 死信号，自动匹配时跳过，优先选真实物理麦
                if "nvidia broadcast" in low:
                    continue
                if not mic:
                    mic = d
            if not mic and devs["inputs"]:
                mic = devs["inputs"][0]
            if mic:
                return h, mic, out_dev
        return None

    # ------------------------------------------------------------------
    # 设置持久化
    # ------------------------------------------------------------------
    def _load_settings(self):
        data = read_json(CONFIG_PATH, {}) or {}
        params = dict(DEFAULT_PARAMS)
        for k in DEFAULT_PARAMS:
            if k in data:
                params[k] = data[k]
        # 兼容旧配置：如果以前没有 denoise_mode 字段，按 I_noise_reduce 推导
        if "denoise_mode" not in data:
            if data.get("I_noise_reduce", True):
                params["denoise_mode"] = "rnnoise" if HAS_RNNOISE else "torchgate"
            else:
                params["denoise_mode"] = "off"
        if params["denoise_mode"] not in DENOISE_MODES:
            params["denoise_mode"] = "rnnoise" if HAS_RNNOISE else "torchgate"
        out = {
            "model": data.get("model", ""),
            "index_path": data.get("index_path", ""),
            "hostapi": data.get("sg_hostapi", ""),
            "input_device": data.get("sg_input_device", ""),
            "output_device": data.get("sg_output_device", ""),
            "sr_type": data.get("sr_type", "device"),
            "monitor_device": data.get("monitor_device", ""),
            "monitor_enabled": bool(data.get("monitor_enabled", False)),
            "monitor_gain": float(data.get("monitor_gain", 1.0) or 1.0),
            "auto_start": bool(data.get("auto_start", False)),
            "params": params,
        }
        return out

    def save_settings(self):
        data = dict(self.settings["params"])
        data.update(
            {
                "model": self.settings["model"],
                "index_path": self.settings["index_path"],
                "sg_hostapi": self.settings["hostapi"],
                "sg_input_device": self.settings["input_device"],
                "sg_output_device": self.settings["output_device"],
                "sr_type": self.settings["sr_type"],
                "monitor_device": self.settings.get("monitor_device", ""),
                "monitor_enabled": bool(self.settings.get("monitor_enabled", False)),
                "monitor_gain": float(self.settings.get("monitor_gain", 1.0) or 1.0),
                "auto_start": bool(self.settings.get("auto_start", False)),
            }
        )
        try:
            write_json(CONFIG_PATH, data)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 状态 & 自动定调
    # ------------------------------------------------------------------
    def snapshot(self):
        vram = 0.0
        try:
            if torch.cuda.is_available():
                vram = torch.cuda.memory_allocated() / 1024 ** 2
        except Exception:
            pass
        return {
            "running": self.running,
            "status": self.status,
            "status_text": self.status_text,
            "error": self.last_error,
            "infer_ms": round(self.metrics.get("infer_ms", 0.0), 1),
            "latency_ms": int(round(self.delay_time * 1000)) if getattr(self, "delay_time", 0) else 0,
            "vu_in": self.metrics.get("vu_in", 0),
            "vu_out": self.metrics.get("vu_out", 0),
            "vad_prob": round(float(self.metrics.get("vad_prob", 0.0)), 2),
            "gate_open": bool(self.metrics.get("gate_open", False)),
            "gpu_sleeping": bool(self.metrics.get("gpu_sleeping", False)),
            "f0_median": round(float(self.metrics.get("f0_median", 0.0)), 1),
            "vram_mb": round(vram),
            "callbacks": self.metrics.get("callbacks", 0),
            "samplerate": getattr(self, "stream_sr", 0),
            "loaded": self.loaded,
            "has_rnnoise": HAS_RNNOISE,
            "auto_start": bool(self.settings.get("auto_start", False)),
            "monitor": {
                "enabled": self.mon_stream is not None,
                "device": self.mon_device,
                "gain": round(self.mon_gain, 2),
                "queued": len(self.mon_queue),
                "underruns": self.mon_over,
            },
        }

    def calibrate_pitch(self, target_hz=220.0, apply_now=True):
        """根据用户最近说话的原始中位 F0，自动推算最自然的男变女半音数。"""
        if not hasattr(self, "rvc") or self.rvc is None:
            return {"ok": False, "error": "请先点「开始变声」再说几句话"}
        info = self.rvc.f0_summary()
        if info["frames"] < 40 or info["median"] <= 55:
            return {
                "ok": False,
                "error": "采集到的说话声音还不够，请正常说 2～3 秒后再点一次",
                "frames": info["frames"],
            }
        target_hz = float(max(160.0, min(320.0, target_hz)))
        raw_semi = 12.0 * math.log2(target_hz / info["median"])
        rec = int(round(max(-12.0, min(16.0, raw_semi))))
        if apply_now and self.running:
            self.update_hot({"pitch": rec})
        return {
            "ok": True,
            "frames": info["frames"],
            "median_f0": round(info["median"], 1),
            "p10_f0": round(info["p10"], 1),
            "p90_f0": round(info["p90"], 1),
            "target_hz": round(target_hz, 1),
            "recommended_pitch": rec,
            "applied": bool(apply_now and self.running),
        }

    def reset_f0_stats(self):
        if hasattr(self, "rvc") and self.rvc is not None:
            self.rvc.reset_f0_stats()
        self.metrics["f0_median"] = 0.0

    def set_auto_start(self, enabled):
        self.settings["auto_start"] = bool(enabled)
        self.save_settings()
        return self.settings["auto_start"]

    def start_from_saved(self):
        """使用上次保存的模型、设备与参数直接启动变声（供开机/静默打瓦一键启动使用）。"""
        s = self.settings
        model_name = s.get("model", "")
        if not model_name:
            models = scan_models()
            if not models:
                raise RuntimeError("assets/weights 里没有模型")
            model_name = models[0]["name"]
            s["index_path"] = models[0]["index"]
        return self.start(
            model_name,
            s.get("index_path", ""),
            s.get("hostapi", ""),
            s.get("input_device", ""),
            s.get("output_device", ""),
            s.get("sr_type", "device"),
            s.get("params") or {},
            "vc",
            s.get("monitor_device", "") if s.get("monitor_enabled") else "",
            float(s.get("monitor_gain", 1.0) or 1.0),
        )

    def _set(self, status, text):
        self.status = status
        self.status_text = text

    def _use_torchgate_in(self, params):
        mode = params.get("denoise_mode", "rnnoise")
        return mode in ("torchgate", "rnnoise+torchgate")

    def _use_rnnoise_denoise(self, params):
        mode = params.get("denoise_mode", "rnnoise")
        return HAS_RNNOISE and mode in ("rnnoise", "rnnoise+torchgate")

    # ------------------------------------------------------------------
    # 启动 / 停止
    # ------------------------------------------------------------------
    def start(
        self,
        model_name,
        index_path,
        hostapi,
        input_device,
        output_device,
        sr_type,
        params,
        mode="vc",
        monitor_device="",
        monitor_gain=1.0,
    ):
        if self.running:
            self.stop()
        self.last_error = ""
        self.function = mode if mode in ("vc", "im") else "vc"
        self.mode = self.function

        model = None
        for m in scan_models():
            if m["name"] == model_name:
                model = m
                break
        if model is None:
            raise RuntimeError("找不到模型：%s" % model_name)
        if re.search(r"[^\x00-\x7F]", model["pth"]):
            raise RuntimeError("模型路径里有中文，程序不支持")

        merged = dict(DEFAULT_PARAMS, **(params or {}))
        if merged.get("denoise_mode") not in DENOISE_MODES:
            merged["denoise_mode"] = "rnnoise" if (HAS_RNNOISE and merged.get("I_noise_reduce", True)) else "off"
        merged["I_noise_reduce"] = merged["denoise_mode"] != "off"
        self.params = merged
        self.settings.update(
            {
                "model": model_name,
                "index_path": index_path or "",
                "hostapi": hostapi,
                "input_device": input_device,
                "output_device": output_device,
                "sr_type": sr_type,
                "params": merged,
            }
        )

        self._set("starting", "正在加载模型…")
        try:
            self._start_model(model, index_path, hostapi, input_device, output_device, sr_type, merged)
        except Exception as exc:
            msg = str(exc).lower()
            if "sample rate" in msg and sr_type == "model":
                self._set("starting", "采样率不兼容，正在改用设备采样率…")
                self._start_model(
                    model, index_path, hostapi, input_device, output_device, "device", merged
                )
                self.settings["sr_type"] = "device"
            else:
                err = traceback.format_exc()
                self.last_error = err[-1200:]
                self._set("error", "启动失败")
                self.stop()
                raise
        # 耳机监听（失败不影响变声）
        try:
            if monitor_device or monitor_gain:
                self.set_monitor(
                    True if monitor_device else self.settings.get("monitor_enabled", False),
                    monitor_device or self.settings.get("monitor_device", ""),
                    monitor_gain,
                )
        except Exception:
            self.last_error = "监听设备打开失败（不影响变声）：" + traceback.format_exc()[-300:]

        self.save_settings()
        self._set("running", "运行中（%s）" % ("变声" if self.function == "vc" else "监听"))
        return self.snapshot()

    def _start_model(self, model, index_path, hostapi, input_device, output_device, sr_type, params):
        import torchaudio.transforms as tat
        from infer import rtrvc as rvc_for_realtime
        from tools.cuda_graph import run_cuda_graph
        from tools.torchgate import TorchGate

        if hostapi not in self.device_map:
            raise RuntimeError("设备类型不存在：%s" % hostapi)
        ins = self.device_map[hostapi]["inputs"]
        outs = self.device_map[hostapi]["outputs"]
        if input_device not in ins:
            input_device = ins[0] if ins else ""
        if output_device not in outs:
            output_device = outs[0] if outs else ""
        self.sd.default.device[0] = self.dev_indices[hostapi]["inputs"][ins.index(input_device)]
        self.sd.default.device[1] = self.dev_indices[hostapi]["outputs"][outs.index(output_device)]

        torch.cuda.empty_cache()
        self.rvc = rvc_for_realtime.RVC(
            int(params["pitch"]),
            float(params["formant"]),
            model["pth"],
            index_path or "",
            float(params["index_rate"]),
            self.config,
            getattr(self, "rvc", None),
        )
        # 应用自然度与清晰度参数
        self.rvc.change_protect(float(params.get("protect", 0.33)))
        self.rvc.change_intonation(float(params.get("intonation", 1.05)))
        self.rvc.change_keep_unvoiced(bool(params.get("keep_unvoiced", True)))
        self.rvc.reset_f0_stats()

        self.loaded = {
            "name": model["name"],
            "version": getattr(self.rvc, "version", "v1"),
            "sr": self.rvc.tgt_sr,
            "has_index": bool(index_path),
        }
        samplerate = (
            self.rvc.tgt_sr if sr_type == "model" else self._device_samplerate()
        )
        self.stream_sr = samplerate
        channels = self._device_channels()
        self._channels = channels

        self.zc = samplerate // 100
        self.block_frame = int(round(params["block_time"] * samplerate / self.zc)) * self.zc
        self.block_frame_16k = 160 * self.block_frame // self.zc
        self.crossfade_frame = int(round(params["crossfade_length"] * samplerate / self.zc)) * self.zc
        self.sola_buffer_frame = min(self.crossfade_frame, 4 * self.zc)
        self.sola_search_frame = self.zc
        self.extra_frame = int(round(params["extra_time"] * samplerate / self.zc)) * self.zc
        dev = self.config.device
        self.input_wav = torch.zeros(
            self.extra_frame + self.crossfade_frame + self.sola_search_frame + self.block_frame,
            device=dev,
            dtype=torch.float32,
        )
        self.input_wav_denoise = self.input_wav.clone()
        self.input_wav_res = torch.zeros(
            160 * self.input_wav.shape[0] // self.zc, device=dev, dtype=torch.float32
        )
        self.sola_buffer = torch.zeros(self.sola_buffer_frame, device=dev, dtype=torch.float32)
        self.sola_den_kernel = torch.ones(
            1, 1, self.sola_buffer_frame, device=dev, dtype=torch.float32
        )
        self.nr_buffer = self.sola_buffer.clone()
        self.output_buffer = self.input_wav.clone()
        self.skip_head = self.extra_frame // self.zc
        self.return_length = (
            self.block_frame + self.sola_buffer_frame + self.sola_search_frame
        ) // self.zc
        self.fade_in_window = (
            torch.sin(
                0.5
                * np.pi
                * torch.linspace(
                    0.0, 1.0, steps=self.sola_buffer_frame, device=dev, dtype=torch.float32
                )
            )
            ** 2
        )
        self.fade_out_window = 1 - self.fade_in_window
        self.resampler = tat.Resample(
            orig_freq=samplerate, new_freq=16000, dtype=torch.float32
        ).to(dev)
        if self.rvc.tgt_sr != samplerate:
            self.resampler2 = tat.Resample(
                orig_freq=self.rvc.tgt_sr, new_freq=samplerate, dtype=torch.float32
            ).to(dev)
        else:
            self.resampler2 = None

        # DSP 链路初始化（高通 + 去鼻音前置 + 输入柔和防爆 + RNNoise 降噪/VAD + 连续帧前瞻人声门 + 后处理母带）
        if self.rnnoise is not None:
            self.rnnoise.close()
        self.rnnoise = RNNoiseProcessor(sr=samplerate) if HAS_RNNOISE else None
        self.input_hpf = create_input_hpf(samplerate, cutoff=85.0)
        self.input_leveler = InputLeveler(sr=samplerate)
        self.pre_denasal = DeNasalFilter(
            sr=samplerate, stage="pre", strength=float(params.get("denasal", 0.55))
        )
        self.voice_gate = SmartVoiceGate(
            samplerate,
            self.zc,
            hold_ms=260.0,
            attack_ms=3.0,
            release_ms=100.0,
            lookahead_frames=4,
            min_trigger_frames=1,
        )
        self.post_proc = VoicePostProcessor(sr=samplerate)
        self._silent_blocks = 3

        tg_prop = 0.65 if params.get("denoise_mode") == "rnnoise+torchgate" else float(params.get("denoise_strength", 0.9))
        self.tg = TorchGate(
            sr=samplerate,
            n_fft=4 * self.zc,
            prop_decrease=max(0.3, min(1.0, tg_prop)),
        ).to(dev)
        self._run_cuda_graph = run_cuda_graph
        self._prewarm()
        self._open_stream(samplerate, channels)

    def _prewarm(self):
        from tools.cuda_graph import cuda_graph_enabled

        if not cuda_graph_enabled(self.config.device):
            return
        try:
            dev = self.config.device
            samples = self.input_wav_res.shape[0]
            phase = torch.arange(samples, device=dev, dtype=torch.float32)
            self.input_wav_res.copy_(0.05 * torch.sin(2 * np.pi * 220.0 * phase / 16000.0))
            if self._use_torchgate_in(self.params):
                short = self.input_wav[-self.sola_buffer_frame - self.block_frame :].unsqueeze(0)
                self.tg(short, self.input_wav.unsqueeze(0))
            rcg = self._run_cuda_graph
            rcg(
                self.resampler,
                "realtime-input-resample",
                lambda a: self.resampler(a),
                self.input_wav[-self.block_frame - 2 * self.zc :],
            )
            inferred = self.rvc.infer(
                self.input_wav_res,
                self.block_frame_16k,
                self.skip_head,
                self.return_length,
                self.params["f0"],
            )
            if self.resampler2 is not None:
                inferred = rcg(
                    self.resampler2,
                    "realtime-output-resample",
                    lambda a: self.resampler2(a),
                    inferred,
                )
            if self.params["O_noise_reduce"]:
                self.tg(inferred.unsqueeze(0), self.output_buffer.unsqueeze(0))
            torch.cuda.synchronize(dev)
        except Exception:
            self.last_error = "CUDA Graph 预热失败（不影响使用）\n" + traceback.format_exc()[-600:]
        finally:
            try:
                for t in (
                    self.input_wav,
                    self.input_wav_denoise,
                    self.input_wav_res,
                    self.output_buffer,
                    self.sola_buffer,
                    self.nr_buffer,
                ):
                    t.zero_()
                self.rvc.cache_pitch.zero_()
                self.rvc.cache_pitchf.zero_()
                self.rvc.reset_f0_stats()
            except Exception:
                pass

    def _open_stream(self, samplerate, channels):
        stream = None
        extra = None
        try:
            stream = self.sd.Stream(
                callback=self.audio_callback,
                blocksize=self.block_frame,
                samplerate=samplerate,
                channels=channels,
                dtype="float32",
                extra_settings=extra,
            )
            stream.start()
        except Exception:
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass
            self.running = False
            self.stream = None
            raise
        self.stream = stream
        self.running = True
        self.metrics["callbacks"] = 0
        # 显示"算法延迟"：采样长度 + 淡入淡出（RNNoise 零额外块延迟；仅 TorchGate 输入降噪多 ~40ms）
        try:
            self.delay_time = (
                self.params["block_time"] + self.params["crossfade_length"]
            )
            if self._use_torchgate_in(self.params):
                self.delay_time += min(self.params["crossfade_length"], 0.04)
        except Exception:
            self.delay_time = 0

    def stop(self):
        self.running = False
        self.close_monitor()
        if self.stream is not None:
            try:
                self.stream.abort()
                self.stream.close()
            except Exception:
                pass
            self.stream = None
        if self.rnnoise is not None:
            self.rnnoise.close()
            self.rnnoise = None
        self.metrics["vu_in"] = 0
        self.metrics["vu_out"] = 0
        self.metrics["infer_ms"] = 0.0
        self.metrics["vad_prob"] = 0.0
        self.metrics["gate_open"] = False
        self.delay_time = 0
        self._set("idle", "已停止")

    def _device_samplerate(self):
        return int(self.sd.query_devices(device=self.sd.default.device[0])["default_samplerate"])

    def _device_channels(self):
        i = self.sd.query_devices(device=self.sd.default.device[0])["max_input_channels"]
        o = self.sd.query_devices(device=self.sd.default.device[1])["max_output_channels"]
        return min(i, o, 2)

    # ------------------------------------------------------------------
    # 热参数
    # ------------------------------------------------------------------
    def update_hot(self, params):
        if not self.running:
            self.settings["params"].update(params)
            return
        for k in HOT_PARAMS:
            if k not in params:
                continue
            v = params[k]
            self.params[k] = v
            self.settings["params"][k] = v
            if not hasattr(self, "rvc") or self.rvc is None:
                continue
            if k == "pitch":
                self.rvc.change_key(int(v))
            elif k == "formant":
                self.rvc.change_formant(float(v))
            elif k == "index_rate":
                self.rvc.change_index_rate(float(v))
            elif k == "protect":
                self.rvc.change_protect(float(v))
            elif k == "intonation":
                self.rvc.change_intonation(float(v))
            elif k == "keep_unvoiced":
                self.rvc.change_keep_unvoiced(bool(v))
        self.save_settings()

    # ------------------------------------------------------------------
    # 音频回调
    # ------------------------------------------------------------------
    def audio_callback(self, indata, outdata, frames, times, status):
        try:
            self._process(indata, outdata)
        except Exception:
            self.last_error = traceback.format_exc()[-900:]
            outdata[:] = 0
            raise

    def _process(self, indata, outdata):
        import torch.nn.functional as F

        p = self.params
        zc = self.zc
        start_time = time.perf_counter()

        # 1) 纯 NumPy 极速转单声道 + 85Hz 高通（过滤桌震、键盘低频撞击、喷麦与直流偏移）
        if indata.ndim == 2:
            mono = (indata[:, 0] if indata.shape[1] == 1 else indata.mean(axis=1)).astype(
                np.float32, copy=False
            )
        else:
            mono = np.asarray(indata, dtype=np.float32)
        self.metrics["vu_in"] = level_pct(mono)
        if self.input_hpf is not None:
            mono = self.input_hpf.process(mono)

        # 2) RNNoise 神经降噪 + 10ms 语音概率 VAD（102dB 抑制键盘/鼠标敲击声）
        vad_probs = None
        use_rnn = self._use_rnnoise_denoise(p)
        vad_th = float(p.get("vad_threshold", 0.38))
        if self.rnnoise is not None and (use_rnn or vad_th > 0.01):
            mono, vad_probs = self.rnnoise.process(
                mono,
                strength=float(p.get("denoise_strength", 0.90)),
                vad_only=not use_rnn,
            )

        # 3) 智能迟滞人声门（40ms 块内前瞻不切首字 + 能量 dB + VAD 联合判断）
        gate_open = True
        max_vad = 1.0
        if self.voice_gate is not None:
            mono, gate_open, max_vad = self.voice_gate.process(
                mono,
                threshold_db=float(p.get("threhold", -48)),
                vad_probs=vad_probs,
                vad_threshold=vad_th,
            )
        # 3.4) 透明峰值保护（仅拦极端爆麦，正常说话 100% 直通）
        if self.input_leveler is not None:
            mono = self.input_leveler.process(mono)
        # 3.5) 去鼻音前置 EQ（在进 HuBERT 前就减轻男声鼻腔共鸣，避免把鼻音带进女声模型）
        denasal_val = float(p.get("denasal", 0.55) or 0.0)
        if self.pre_denasal is not None and denasal_val > 0.01:
            mono = self.pre_denasal.process(mono, strength=denasal_val)
        self.metrics["vad_prob"] = max_vad
        self.metrics["gate_open"] = gate_open
        if gate_open:
            self._silent_blocks = 0
        else:
            self._silent_blocks += 1

        # 3.8) 打瓦稳帧 · 智能静音休眠：持续不说话（>=4 块 ~0.96s）时跳过 GPU 推理，显卡 0% 占用不抢游戏帧率
        if (
            bool(p.get("smart_idle", True))
            and self.function == "vc"
            and self._silent_blocks >= 4
            and self.voice_gate is not None
            and self.voice_gate.gain < 1e-4
        ):
            self.input_wav[: -self.block_frame] = self.input_wav[self.block_frame :].clone()
            self.input_wav[-mono.shape[0] :].zero_()
            self.input_wav_denoise[: -self.block_frame] = self.input_wav_denoise[
                self.block_frame :
            ].clone()
            self.input_wav_denoise[-self.block_frame :].zero_()
            self.input_wav_res[: -self.block_frame_16k] = self.input_wav_res[
                self.block_frame_16k :
            ].clone()
            self.input_wav_res[-self.block_frame_16k :].zero_()
            if hasattr(self, "rvc") and self.rvc is not None:
                shift = self.block_frame_16k // 160
                self.rvc.cache_pitch[:-shift] = self.rvc.cache_pitch[shift:].clone()
                self.rvc.cache_pitch[-shift:].zero_()
                self.rvc.cache_pitchf[:-shift] = self.rvc.cache_pitchf[shift:].clone()
                self.rvc.cache_pitchf[-shift:].zero_()
            self.sola_buffer.zero_()
            outdata.fill(0.0)
            if self.mon_stream is not None:
                self._mon_push(outdata)
            self.metrics["gpu_sleeping"] = True
            self.metrics["infer_ms"] = (time.perf_counter() - start_time) * 1000.0
            self.metrics["vu_out"] = 0
            self.metrics["callbacks"] = self.metrics.get("callbacks", 0) + 1
            return

        self.metrics["gpu_sleeping"] = False
        dev = self.config.device
        self.input_wav[: -self.block_frame] = self.input_wav[self.block_frame :].clone()
        self.input_wav[-mono.shape[0] :] = torch.from_numpy(mono).to(dev)
        self.input_wav_res[: -self.block_frame_16k] = self.input_wav_res[
            self.block_frame_16k :
        ].clone()
        rcg = self._run_cuda_graph

        # 4) 可选 TorchGate 输入降噪（仅在 torchgate / rnnoise+torchgate 模式下启用）
        use_tg_in = self._use_torchgate_in(p)
        if use_tg_in:
            self.input_wav_denoise[: -self.block_frame] = self.input_wav_denoise[
                self.block_frame :
            ].clone()
            input_wav = self.input_wav[-self.sola_buffer_frame - self.block_frame :]
            input_wav = self.tg(input_wav.unsqueeze(0), self.input_wav.unsqueeze(0)).squeeze(0)
            input_wav[: self.sola_buffer_frame] *= self.fade_in_window
            input_wav[: self.sola_buffer_frame] += self.nr_buffer * self.fade_out_window
            self.input_wav_denoise[-self.block_frame :] = input_wav[: self.block_frame]
            self.nr_buffer[:] = input_wav[self.block_frame :]
            self.input_wav_res[-self.block_frame_16k - 160 :] = rcg(
                self.resampler,
                "realtime-input-resample",
                lambda a: self.resampler(a),
                self.input_wav_denoise[-self.block_frame - 2 * zc :],
            )[160:]
        else:
            self.input_wav_res[-160 * (mono.shape[0] // zc + 1) :] = rcg(
                self.resampler,
                "realtime-input-resample",
                lambda a: self.resampler(a),
                self.input_wav[-mono.shape[0] - 2 * zc :],
            )[160:]

        # 5) RVC 推理（或在监听原声模式下直通降噪后的输入）
        if self.function == "vc":
            infer_wav = self.rvc.infer(
                self.input_wav_res,
                self.block_frame_16k,
                self.skip_head,
                self.return_length,
                p["f0"],
            )
            if self.resampler2 is not None:
                infer_wav = rcg(
                    self.resampler2,
                    "realtime-output-resample",
                    lambda a: self.resampler2(a),
                    infer_wav,
                )
        elif use_tg_in:
            infer_wav = self.input_wav_denoise[self.extra_frame :].clone()
        else:
            infer_wav = self.input_wav[self.extra_frame :].clone()

        if p.get("O_noise_reduce") and self.function == "vc":
            self.output_buffer[: -self.block_frame] = self.output_buffer[
                self.block_frame :
            ].clone()
            self.output_buffer[-self.block_frame :] = infer_wav[-self.block_frame :]
            infer_wav = self.tg(infer_wav.unsqueeze(0), self.output_buffer.unsqueeze(0)).squeeze(0)

        # 6) 纯 GPU 响度包络混合（带底噪扩展保护，彻底杜绝微弱底噪触发 HuBERT 幻觉乱码声）
        if p["rms_mix_rate"] < 1 and self.function == "vc":
            ref_wav = (
                self.input_wav_denoise[self.extra_frame :]
                if use_tg_in
                else self.input_wav[self.extra_frame :]
            )
            n_out = infer_wav.shape[0]
            rms1 = _gpu_rms_envelope(ref_wav[:n_out], 4 * zc, zc, n_out)
            rms2 = torch.clamp(_gpu_rms_envelope(infer_wav, 4 * zc, zc, n_out), min=1e-3)
            rms_gain = torch.clamp(torch.pow(rms1 / rms2, 1.0 - p["rms_mix_rate"]), max=2.2)
            # 当原声包络低于 -58 dBFS (0.0012) 时平滑压零，防止微弱电流/底噪被合成器胡乱拼成外星语
            quiet_scale = torch.clamp(rms1 / 0.0012, min=0.0, max=1.0)
            infer_wav *= rms_gain * (quiet_scale * quiet_scale)

        # 7) SOLA 相位对齐拼接
        conv_input = infer_wav[None, None, : self.sola_buffer_frame + self.sola_search_frame]
        cor_nom = F.conv1d(conv_input, self.sola_buffer[None, None, :])
        cor_den = torch.sqrt(F.conv1d(conv_input ** 2, self.sola_den_kernel) + 1e-8)
        sola_offset = torch.argmax(cor_nom[0, 0] / cor_den[0, 0]).item()
        infer_wav = infer_wav[sola_offset:]
        infer_wav[: self.sola_buffer_frame] *= self.fade_in_window
        infer_wav[: self.sola_buffer_frame] += self.sola_buffer * self.fade_out_window
        self.sola_buffer[:] = infer_wav[
            self.block_frame : self.block_frame + self.sola_buffer_frame
        ]

        out_mono = infer_wav[: self.block_frame].cpu().numpy().astype(np.float32, copy=False)

        # 8) 自然度后处理母带链（去低频嗡声 + 女声 EQ + 柔膝压缩 + 输出增益 + 软限幅）
        try:
            gain_db = float(p.get("out_gain_db", 0.0) or 0.0)
        except Exception:
            gain_db = 0.0
        if self.post_proc is not None and self.function == "vc":
            out_mono = self.post_proc.process(
                out_mono,
                voice_eq=bool(p.get("voice_eq", True)),
                gain_db=gain_db,
                denasal=denasal_val,
            )
        elif abs(gain_db) > 0.01:
            out_mono = np.clip(out_mono * float(10.0 ** (gain_db / 20.0)), -1.0, 1.0)

        # 门关闭后（>=2 块）立即静音，杜绝任何底噪或尾段幻觉音泄漏
        if self._silent_blocks >= 2 and self.voice_gate is not None and self.voice_gate.gain < 1e-4:
            out_mono = np.zeros_like(out_mono)

        ch = getattr(self, "_channels", 1)
        outdata[:] = np.repeat(out_mono[:, None], ch, axis=1)

        if self.mon_stream is not None:
            self._mon_push(outdata)
        self.metrics["infer_ms"] = (time.perf_counter() - start_time) * 1000.0
        self.metrics["vu_out"] = level_pct(out_mono)
        self.metrics["callbacks"] = self.metrics.get("callbacks", 0) + 1
        if self.metrics["callbacks"] % 5 == 0 and hasattr(self, "rvc") and self.rvc is not None:
            f0_s = self.rvc.f0_summary()
            if f0_s["frames"] >= 15:
                self.metrics["f0_median"] = f0_s["median"]

    # ------------------------------------------------------------------
    # 耳机监听：把变声后的声音同时送一份到监听设备
    # ------------------------------------------------------------------
    def _out_index(self, device_name):
        for h, devs in self.device_map.items():
            outs = devs["outputs"]
            if device_name in outs:
                return h, self.dev_indices[h]["outputs"][outs.index(device_name)]
        return None, None

    def _open_monitor(self, device_name, gain=1.0):
        self.close_monitor()
        if not device_name:
            return False
        if device_name == self.settings.get("output_device"):
            self.last_error = "监听设备不能和变声输出设备相同（会啸叫），已跳过"
            return False
        _h, idx = self._out_index(device_name)
        if idx is None:
            self.last_error = "找不到监听设备：" + str(device_name)
            return False
        try:
            max_ch = int(self.sd.query_devices(idx)["max_output_channels"])
        except Exception:
            max_ch = 2
        ch = max(1, min(max_ch, 2))
        self.mon_queue.clear()
        self.mon_leftover = None
        self.mon_gain = float(gain)
        self.mon_channels = ch
        stream = None
        try:
            stream = self.sd.OutputStream(
                device=idx,
                channels=ch,
                samplerate=self.stream_sr,
                dtype="float32",
                blocksize=self.mon_frames,
                callback=self._mon_cb,
            )
            stream.start()
        except Exception:
            self.last_error = "打开监听设备失败：" + traceback.format_exc()[-300:]
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass
            return False
        self.mon_stream = stream
        self.mon_device = device_name
        return True

    def close_monitor(self):
        if self.mon_stream is not None:
            try:
                self.mon_stream.abort()
                self.mon_stream.close()
            except Exception:
                pass
        self.mon_stream = None
        self.mon_device = ""
        self.mon_queue.clear()
        self.mon_leftover = None

    def set_monitor(self, enabled, device=None, gain=None):
        # 开关耳机监听。未运行变声时只记设置，下次启动生效
        if gain is not None:
            self.mon_gain = max(0.0, min(3.0, float(gain)))
        if device:
            self.settings["monitor_device"] = device
        dev = device or self.settings.get("monitor_device", "")
        self.settings["monitor_gain"] = self.mon_gain
        if enabled and self.running:
            ok = self._open_monitor(dev, self.mon_gain)
            self.settings["monitor_enabled"] = bool(ok)
            self.settings["monitor_device"] = self.mon_device or dev
            self.save_settings()
            return {"enabled": bool(ok), "device": self.mon_device, "error": self.last_error}
        if enabled:
            self.settings["monitor_enabled"] = True
            self.save_settings()
            return {"enabled": False, "device": dev, "note": "变声还没开始，已记住设置"}
        self.close_monitor()
        self.settings["monitor_enabled"] = False
        self.save_settings()
        return {"enabled": False, "device": dev}

    def _mon_push(self, block):
        if self.mon_stream is None:
            return
        try:
            arr = np.asarray(block, dtype=np.float32)
            if arr.ndim == 1:
                arr = arr[:, None]
            if arr.shape[1] != self.mon_channels:
                arr = np.repeat(arr[:, :1], self.mon_channels, axis=1)
            with self.mon_lock:
                self.mon_queue.append(arr.copy())
                while len(self.mon_queue) > 6:
                    self.mon_queue.popleft()
                    self.mon_over += 1
        except Exception:
            pass

    def _mon_read(self, frames):
        parts = []
        need = frames
        with self.mon_lock:
            if self.mon_leftover is not None and len(self.mon_leftover):
                parts.append(self.mon_leftover)
                need -= len(self.mon_leftover)
            while need > 0 and self.mon_queue:
                blk = self.mon_queue.popleft()
                parts.append(blk)
                need -= len(blk)
            if need > 0:
                self.mon_over += 1
                parts.append(np.zeros((need, self.mon_channels), dtype=np.float32))
            data = np.concatenate(parts, axis=0)
            self.mon_leftover = data[frames:] if len(data) > frames else None
            used = data[:frames]
        return used

    def _mon_cb(self, outdata, frames, tvec, status):
        try:
            data = self._mon_read(frames)
            if data.shape[1] != outdata.shape[1]:
                data = np.repeat(data[:, :1], outdata.shape[1], axis=1)
            outdata[:] = data * self.mon_gain
        except Exception:
            outdata[:] = 0
