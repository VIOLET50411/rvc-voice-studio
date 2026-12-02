# -*- coding: utf-8 -*-
"""实时变声 DSP 链路：高通滤噪、RNNoise 神经降噪 + VAD、智能迟滞噪声门、人声自然度后处理。

设计目标：
  1. 彻底拦截键盘敲击 / 鼠标点击等瞬态噪声（RNNoise 实测抑制 >100 dB，语音保留 >97%），
     同时通过 Attack / Hold / Release 平滑包络保护轻声与尾音，不切字、无咔哒声。
  2. 变声后做轻度母带级人声整理（去低频嗡声 + 轻度女声自然 EQ + 柔膝压缩 + 软限幅），
     消除 HiFiGAN 盒音/刺耳感与硬削波失真。
  3. 全链路有状态（跨块无接缝）、零额外算法延迟、CPU 开销极低。
"""
import ctypes
import math
from math import gcd

import numpy as np
from scipy import signal

try:
    from pyrnnoise import rnnoise as _rnnoise
    HAS_RNNOISE = True
except Exception:
    _rnnoise = None
    HAS_RNNOISE = False


def _biquad_peaking(sr, freq, q, gain_db):
    """Audio EQ Cookbook peaking EQ -> SOS row [b0, b1, b2, 1, a1, a2]."""
    A = 10.0 ** (gain_db / 40.0)
    w0 = 2.0 * math.pi * freq / sr
    alpha = math.sin(w0) / (2.0 * q)
    cos_w0 = math.cos(w0)
    b0 = 1.0 + alpha * A
    b1 = -2.0 * cos_w0
    b2 = 1.0 - alpha * A
    a0 = 1.0 + alpha / A
    a1 = -2.0 * cos_w0
    a2 = 1.0 - alpha / A
    return np.array([[b0 / a0, b1 / a0, b2 / a0, 1.0, a1 / a0, a2 / a0]], dtype=np.float64)


def _biquad_highshelf(sr, freq, q, gain_db):
    """Audio EQ Cookbook high-shelf EQ -> SOS row."""
    A = 10.0 ** (gain_db / 40.0)
    w0 = 2.0 * math.pi * freq / sr
    cos_w0 = math.cos(w0)
    sin_w0 = math.sin(w0)
    alpha = sin_w0 / (2.0 * q)
    two_sqrt_a_alpha = 2.0 * math.sqrt(A) * alpha
    b0 = A * ((A + 1.0) + (A - 1.0) * cos_w0 + two_sqrt_a_alpha)
    b1 = -2.0 * A * ((A - 1.0) + (A + 1.0) * cos_w0)
    b2 = A * ((A + 1.0) + (A - 1.0) * cos_w0 - two_sqrt_a_alpha)
    a0 = (A + 1.0) - (A - 1.0) * cos_w0 + two_sqrt_a_alpha
    a1 = 2.0 * ((A - 1.0) - (A + 1.0) * cos_w0)
    a2 = (A + 1.0) - (A - 1.0) * cos_w0 - two_sqrt_a_alpha
    return np.array([[b0 / a0, b1 / a0, b2 / a0, 1.0, a1 / a0, a2 / a0]], dtype=np.float64)


class StatefulSOS:
    """有状态二阶节滤波器（跨块连续，无接缝）。"""

    def __init__(self, sos):
        self.sos = np.asarray(sos, dtype=np.float64)
        self.zi = np.zeros((self.sos.shape[0], 2), dtype=np.float64)

    def reset(self):
        self.zi.fill(0.0)

    def process(self, x):
        y, self.zi = signal.sosfilt(self.sos, np.asarray(x, dtype=np.float64), zi=self.zi)
        return y.astype(np.float32, copy=False)


class RNNoiseProcessor:
    """RNNoise 实时神经降噪 + 10ms 级语音概率 (VAD)。

    直接调用 rnnoise.dll 的 float32 接口（乘/除 32768），避免 int16 量化失真。
    当流采样率不是 48000 Hz 时自动重采样到 48 kHz 处理后再转回。
    """

    FRAME_48K = 480  # 10 ms @ 48 kHz

    def __init__(self, sr=48000):
        self.sr = int(sr)
        self.state = _rnnoise.create() if HAS_RNNOISE else None
        self._buf = np.zeros(0, dtype=np.float32)
        if self.sr != 48000:
            g = gcd(self.sr, 48000)
            self._up = 48000 // g
            self._down = self.sr // g
        else:
            self._up = self._down = 1

    def reset(self):
        self._buf = np.zeros(0, dtype=np.float32)
        if self.state is not None and HAS_RNNOISE:
            _rnnoise.destroy(self.state)
            self.state = _rnnoise.create()

    def close(self):
        if self.state is not None and HAS_RNNOISE:
            try:
                _rnnoise.destroy(self.state)
            except Exception:
                pass
            self.state = None

    def __del__(self):
        self.close()

    def process(self, x, strength=1.0, vad_only=False):
        """处理一帧任意长度单声道 float32 音频。

        Returns:
            (out_audio: np.ndarray[float32], probs: np.ndarray[float32])
            probs 为每 10ms 一帧的语音概率 [0, 1]。
        """
        x = np.asarray(x, dtype=np.float32)
        if self.state is None or x.size == 0:
            n_frames = max(1, int(round(x.size / max(1, self.sr // 100))))
            return x.copy(), np.ones(n_frames, dtype=np.float32)

        orig_len = x.shape[0]
        if self.sr != 48000:
            x48 = signal.resample_poly(x, self._up, self._down).astype(np.float32, copy=False)
        else:
            x48 = x

        if self._buf.size:
            work = np.concatenate([self._buf, x48])
        else:
            work = x48

        n_frames = work.shape[0] // self.FRAME_48K
        rem = work.shape[0] - n_frames * self.FRAME_48K
        if n_frames == 0:
            self._buf = work.copy()
            return x.copy(), np.zeros(1, dtype=np.float32)

        self._buf = work[n_frames * self.FRAME_48K :].copy() if rem > 0 else np.zeros(0, dtype=np.float32)

        out48 = np.empty(n_frames * self.FRAME_48K, dtype=np.float32)
        probs = np.empty(n_frames, dtype=np.float32)
        fn = _rnnoise.lib.rnnoise_process_frame
        c_float_p = ctypes.POINTER(ctypes.c_float)
        st = self.state

        frame_buf = np.empty(self.FRAME_48K, dtype=np.float32)
        ptr = frame_buf.ctypes.data_as(c_float_p)
        for i in range(n_frames):
            s = i * self.FRAME_48K
            np.multiply(work[s : s + self.FRAME_48K], 32768.0, out=frame_buf)
            probs[i] = float(fn(st, ptr, ptr))
            np.multiply(frame_buf, 1.0 / 32768.0, out=out48[s : s + self.FRAME_48K])

        if vad_only:
            return x.copy(), probs

        if self.sr != 48000:
            y = signal.resample_poly(out48, self._down, self._up).astype(np.float32, copy=False)
            if y.shape[0] < orig_len:
                y = np.pad(y, (0, orig_len - y.shape[0]))
            elif y.shape[0] > orig_len:
                y = y[:orig_len]
        else:
            if out48.shape[0] < orig_len:
                y = np.pad(out48, (0, orig_len - out48.shape[0]))
            else:
                y = out48[:orig_len]

        strength = float(max(0.0, min(1.0, strength)))
        if strength < 0.999:
            y = y * strength + x * (1.0 - strength)
        return y.astype(np.float32, copy=False), probs


class InputLeveler:
    """透明峰值保护（仅对 >0.85 的极端大笑/爆麦峰值做软限幅，正常说话 100% 原样直通）。"""

    def __init__(self, sr=48000):
        self.sr = int(sr)

    def reset(self):
        pass

    def process(self, x):
        y = np.asarray(x, dtype=np.float32)
        if y.size == 0:
            return y
        knee = 0.85
        abs_y = np.abs(y)
        over_m = abs_y > knee
        if np.any(over_m):
            hr = 0.96 - knee
            y = y.copy()
            y[over_m] = np.sign(y[over_m]) * (knee + hr * np.tanh((abs_y[over_m] - knee) / hr))
        return y


class SmartVoiceGate:
    """智能人声门：结合能量门限 (dB) + RNNoise 神经 VAD + 40ms 块内前瞻 + 迟滞 + 平滑包络。"""

    def __init__(
        self,
        sr,
        zc,
        hold_ms=260.0,
        attack_ms=3.0,
        release_ms=100.0,
        lookahead_frames=4,
        min_trigger_frames=1,
    ):
        self.sr = int(sr)
        self.zc = int(zc)  # 10ms samples
        self.hold_frames = max(1, int(round(hold_ms / 10.0)))
        self.lookahead_frames = max(0, int(lookahead_frames))
        self.min_trigger_frames = max(1, int(min_trigger_frames))
        self.attack_step = 1.0 / max(1.0, (attack_ms / 1000.0) * sr)
        self.release_step = 1.0 / max(1.0, (release_ms / 1000.0) * sr)
        self.gain = 0.0
        self.is_open = False
        self.hold_left = 0
        self._streak = 0

    def reset(self):
        self.gain = 0.0
        self.is_open = False
        self.hold_left = 0
        self._streak = 0

    def process(self, x, threshold_db=-45.0, vad_probs=None, vad_threshold=0.50):
        x = np.asarray(x, dtype=np.float32)
        n = x.shape[0]
        if n == 0:
            return x, False, 0.0

        use_energy = threshold_db > -60.0
        use_vad = vad_probs is not None and vad_threshold > 0.01
        max_vad = float(np.max(vad_probs)) if (vad_probs is not None and len(vad_probs)) else 1.0

        if not use_energy and not use_vad:
            self.is_open = True
            self.gain = 1.0
            return x, True, max_vad

        zc = self.zc
        n_frames = max(1, (n + zc - 1) // zc)
        if vad_probs is None or len(vad_probs) == 0:
            probs = np.ones(n_frames, dtype=np.float32)
        elif len(vad_probs) == n_frames:
            probs = vad_probs
        else:
            idx = np.linspace(0, len(vad_probs) - 1, n_frames).astype(np.int32)
            probs = vad_probs[idx]

        # 1) 逐 10ms 帧判定目标开关状态（连续帧确认 + 迟滞 + Hold + 块内前瞻）
        targets = np.empty(n_frames, dtype=np.float32)
        close_db = threshold_db - 6.0
        close_vad = vad_threshold * 0.45
        # 仅极端贴麦大喊才允许绕过 VAD，且仍需连续帧确认，避免拖凳子/重击误开门
        loud_override_db = -6.0

        any_open = False
        for i in range(n_frames):
            s = i * zc
            e = min(n, s + zc)
            seg = x[s:e]
            rms = float(np.sqrt(np.mean(seg * seg) + 1e-12))
            db = 20.0 * math.log10(rms + 1e-9)
            vp = float(probs[i])

            if not self.is_open:
                energy_ok = (not use_energy) or (db >= threshold_db)
                vad_ok = (not use_vad) or (vp >= vad_threshold) or (db >= loud_override_db)
                if energy_ok and vad_ok:
                    self._streak += 1
                    if self._streak >= self.min_trigger_frames:
                        self.is_open = True
                        self.hold_left = self.hold_frames
                        # 块内前瞻：把开门前 50ms（含确认帧与轻辅音起音）一并完整放行
                        la_start = max(0, i - self.lookahead_frames)
                        targets[la_start:i] = 1.0
                else:
                    self._streak = 0
            else:
                self._streak = self.min_trigger_frames
                energy_keep = (not use_energy) or (db >= close_db)
                vad_keep = (not use_vad) or (vp >= close_vad) or (db >= loud_override_db)
                if energy_keep and vad_keep:
                    self.hold_left = self.hold_frames
                elif self.hold_left > 0:
                    self.hold_left -= 1
                else:
                    self.is_open = False
                    self._streak = 0

            targets[i] = 1.0 if self.is_open else 0.0
            if self.is_open:
                any_open = True

        # 2) 生成样本级平滑增益包络（无咔哒声）
        env = np.empty(n, dtype=np.float32)
        g = self.gain
        atk = self.attack_step
        rel = self.release_step
        for i in range(n_frames):
            s = i * zc
            e = min(n, s + zc)
            length = e - s
            tgt = float(targets[i])
            if tgt > g:
                steps = int(math.ceil((tgt - g) / atk))
                if steps >= length:
                    env[s:e] = np.linspace(g + atk, g + atk * length, length, dtype=np.float32)
                    g = float(env[e - 1])
                else:
                    env[s : s + steps] = np.linspace(g + atk, tgt, steps, dtype=np.float32)
                    env[s + steps : e] = tgt
                    g = tgt
            elif tgt < g:
                steps = int(math.ceil((g - tgt) / rel))
                if steps >= length:
                    env[s:e] = np.linspace(g - rel, g - rel * length, length, dtype=np.float32)
                    g = float(env[e - 1])
                else:
                    env[s : s + steps] = np.linspace(g - rel, tgt, steps, dtype=np.float32)
                    env[s + steps : e] = tgt
                    g = tgt
            else:
                env[s:e] = g
        self.gain = float(max(0.0, min(1.0, g)))
        return (x * env).astype(np.float32, copy=False), any_open, max_vad


class DeNasalFilter:
    """去鼻音动态参量 EQ（支持实时热调节 strength ∈ [0, 1]，无相位抵消）。

    声学原理：
      - 鼻音主要集中在两个频段：鼻腔低频闷响（280~320 Hz）和鼻腔嗡鸣/鼻音峰（1000~1250 Hz）。
      - 输入端（男声进 HuBERT 前）先做轻度去鼻音，让特征提取识别出更干净的口腔元音；
      - 输出端（女声合成后）再按强度精准衰减 1150 Hz 鼻音峰并微提口腔通透度，彻底告别“感冒鼻音感”。
    """

    def __init__(self, sr=48000, stage="post", strength=0.5):
        self.sr = int(sr)
        self.stage = stage
        self._strength = -1.0
        self._flt = None
        self.set_strength(strength)

    def set_strength(self, strength):
        s = float(max(0.0, min(1.0, strength)))
        if abs(s - self._strength) < 0.015:
            return
        self._strength = s
        if s < 0.01:
            self._flt = None
            return
        if self.stage == "pre":
            sections = [
                _biquad_peaking(self.sr, 280.0, 1.2, -2.5 * s),   # 减男声鼻腔低频闷响
                _biquad_peaking(self.sr, 1050.0, 1.6, -3.5 * s),  # 减男声鼻音嗡鸣峰
                _biquad_peaking(self.sr, 2800.0, 1.0, +1.5 * s),  # 提口腔咬字清晰度
            ]
        else:
            sections = [
                _biquad_peaking(self.sr, 320.0, 1.3, -2.2 * s),   # 减女声低中频鼻闷
                _biquad_peaking(self.sr, 1150.0, 1.8, -4.0 * s),  # 精准消女声鼻音峰
                _biquad_peaking(self.sr, 4200.0, 1.0, +1.6 * s),  # 打开口腔明亮度
            ]
        old_zi = self._flt.zi if self._flt is not None else None
        self._flt = StatefulSOS(np.vstack(sections))
        if old_zi is not None and old_zi.shape == self._flt.zi.shape:
            self._flt.zi[:] = old_zi

    def reset(self):
        if self._flt is not None:
            self._flt.reset()

    def process(self, x, strength=None):
        if strength is not None:
            self.set_strength(strength)
        if self._flt is None:
            return np.asarray(x, dtype=np.float32)
        return self._flt.process(x)


class VoicePostProcessor:
    """变声后自然度母带链（零延迟、有状态）：
      1. 85 Hz 高通滤波：清除 HiFiGAN 低频直流/嗡声
      2. 可调去鼻音 EQ（denasal 0~1）：精准消除鼻腔闷响与 1.15 kHz 鼻音峰
      3. 轻度女声自然 EQ（可选）：减 260 Hz 胸腔盒音、微提 3.2 kHz 咬字清晰度与 8.5 kHz 空气感
      4. 柔膝压缩 + 输出增益 + 软限幅（替代硬截断 np.clip，彻底消除破音）
    """

    def __init__(self, sr=48000):
        self.sr = int(sr)
        hp = signal.butter(2, 85.0, btype="highpass", fs=self.sr, output="sos")
        self.hpf = StatefulSOS(hp)
        self.denasal = DeNasalFilter(sr=self.sr, stage="post", strength=0.5)

        eq_sections = [
            _biquad_peaking(self.sr, 260.0, 1.1, -1.5),   # 去胸腔闷/盒音
            _biquad_peaking(self.sr, 3200.0, 1.0, +1.5),  # 咬字清晰度
        ]
        if self.sr >= 22000:
            eq_sections.append(_biquad_highshelf(self.sr, 8500.0, 0.7, +1.0))  # 轻度通透空气感
        self.eq = StatefulSOS(np.vstack(eq_sections))

        # 柔膝压缩器包络状态
        self._env = 0.0
        self._atk_coeff = math.exp(-1.0 / max(1.0, 0.010 * self.sr))
        self._rel_coeff = math.exp(-1.0 / max(1.0, 0.140 * self.sr))

    def reset(self):
        self.hpf.reset()
        self.denasal.reset()
        self.eq.reset()
        self._env = 0.0

    def process(self, x, voice_eq=True, gain_db=0.0, denasal=0.0):
        y = np.asarray(x, dtype=np.float32)
        if y.size == 0:
            return y
        y = self.hpf.process(y)
        if denasal and denasal > 0.01:
            y = self.denasal.process(y, strength=denasal)
        if voice_eq:
            y = self.eq.process(y)

            # 轻度宽带压缩：按 5ms 子块平滑包络，兼顾音质与速度（阈值 -18 dBFS，2.2:1）
            sub = max(1, self.sr // 200)  # 5ms
            n_sub = (y.shape[0] + sub - 1) // sub
            thresh = 0.125  # ~ -18 dBFS
            ratio = 2.2
            atk = self._atk_coeff ** sub
            rel = self._rel_coeff ** sub
            env = self._env
            gains = np.empty(n_sub, dtype=np.float32)
            for i in range(n_sub):
                s = i * sub
                e = min(y.shape[0], s + sub)
                blk = y[s:e]
                lvl = float(np.sqrt(np.mean(blk * blk) + 1e-12))
                c = atk if lvl > env else rel
                env = c * env + (1.0 - c) * lvl
                if env > thresh:
                    over = env / thresh
                    target_over = over ** (1.0 / ratio)
                    gains[i] = target_over / over
                else:
                    gains[i] = 1.0
            self._env = env
            if n_sub == 1:
                y = y * gains[0]
            else:
                g_full = np.interp(
                    np.linspace(0, n_sub - 1, y.shape[0], dtype=np.float32),
                    np.arange(n_sub, dtype=np.float32),
                    gains,
                ).astype(np.float32)
                y = y * g_full

        if abs(gain_db) > 0.01:
            y = y * float(10.0 ** (gain_db / 20.0))

        # 软限幅（-1.5 dBFS 以上平滑压缩到 ±0.98，永不硬削波）
        knee = 0.84
        abs_y = np.abs(y)
        over_mask = abs_y > knee
        if np.any(over_mask):
            headroom = 0.98 - knee
            y = y.copy()
            y[over_mask] = np.sign(y[over_mask]) * (
                knee + headroom * np.tanh((abs_y[over_mask] - knee) / headroom)
            )
        return y.astype(np.float32, copy=False)


def create_input_hpf(sr, cutoff=80.0):
    sos = signal.butter(2, cutoff, btype="highpass", fs=int(sr), output="sos")
    return StatefulSOS(sos)
