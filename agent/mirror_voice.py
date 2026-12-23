#!/usr/bin/env python3
"""魔镜语音主程序：麦克风 → Silero VAD 断句 → 云端识别（DeepSeek ASR）→ 唤醒词「魔镜」→ ReAct Agent → 流式 TTS
同时跑定时任务调度（到点启动子 Agent）。

对话流程：
  「魔镜魔镜，明天会下雨吗」 → 一句话里带了问题：直接交给 Agent
  「魔镜魔镜」（停住）       → 回一句「我在」，接下来 8 秒说的话直接交给 Agent（不用再喊魔镜）
  Agent 说完后 8 秒内        → 可以接着说（追问），不用再喊魔镜
不听的时候：自己在说话、投屏中、别的程序写了 mute_until
配置：~/mirror/agent.conf    日志：~/mirror/agent.log
"""
import glob
import io
import os
import queue
import random
import re
import subprocess
import sys
import threading
import time
import wave

import numpy as np
import requests
import sherpa_onnx
from pypinyin import lazy_pinyin

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agent  # noqa: E402
from common import (AGENT, MIRROR, VOICE, airplay_active, caption, env, external_mute, init_caption,  # noqa: E402
                    log, poke, read_face, write_face)
from scheduler import scheduler  # noqa: E402
from tools import start_weather_prefetch  # noqa: E402
from tts_stream import speaker  # noqa: E402

SR = 16000
WIN = 512
CONF = {
    "WAKE_A": "mo,mao,mu", "WAKE_B": "jing,jin",       # 「魔镜」两个音节的容错拼音
    "VAD_THRESHOLD": 0.5, "VAD_MIN_SILENCE": 0.5, "VAD_MIN_SPEECH": 0.3, "VAD_MAX_SPEECH": 15.0,
    "NORM_PEAK": 0.7, "NORM_MAX_GAIN": 30.0,
    "LISTEN_WINDOW": 8.0, "FOLLOW_WINDOW": 8.0, "HISTORY_TURNS": 10.0, "HISTORY_TTL": 300.0,
    "LOG_TEXT": 1.0, "SAVE_WAKE_CLIPS": 0.0,
    "MODEL": "deepseek-flash", "TEMPERATURE": 0.8,
}
FILLERS = set("嗯啊哎诶喂嘿哈那呃唉噢哦欸呀")
PUNCT = re.compile(r"[\s,，。.!！?？、;；:：\"'“”‘’…~～-]+")


def load_conf():
    for path in (f"{MIRROR}/agent.conf", f"{AGENT}/agent.conf"):
        if os.path.exists(path):
            for line in open(path, encoding="utf-8"):
                line = line.split("#")[0].strip()
                if "=" in line:
                    k, v = (x.strip() for x in line.split("=", 1))
                    if k in CONF:
                        CONF[k] = v if isinstance(CONF[k], str) else float(v)
            break
    agent.CONF["MODEL"], agent.CONF["TEMPERATURE"] = CONF["MODEL"], CONF["TEMPERATURE"]


# ---------------- 唤醒词 ----------------
def split_wake(text):
    """「魔镜魔镜，明天下雨吗」→ (True, "明天下雨吗")；开头允许 2 个语气词；连喊几遍都吃掉"""
    a = {x.strip() for x in CONF["WAKE_A"].split(",")}
    b = {x.strip() for x in CONF["WAKE_B"].split(",")}
    chars = [(i, ch) for i, ch in enumerate(text) if not PUNCT.match(ch)]
    py = [lazy_pinyin(ch)[0] for _, ch in chars[:16]]
    k = 0
    while k < 2 and k < len(chars) and chars[k][1] in FILLERS:
        k += 1
    hit = False
    while k + 1 < len(py) and py[k] in a and py[k + 1] in b:
        hit, k = True, k + 2
    if not hit:
        return False, ""
    rest = text[chars[k][0]:] if k < len(chars) else ""
    return True, PUNCT.sub(" ", rest).strip(" ")


# ---------------- 云端识别 ----------------
_http = requests.Session()


def to_wav(x):
    peak = float(np.abs(x).max()) + 1e-9
    g = min(CONF["NORM_PEAK"] / peak, CONF["NORM_MAX_GAIN"])   # 镜子麦克风偏小声：拉到统一音量，识别准很多
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(SR)
        w.writeframes((np.clip(x * g, -1, 1) * 32767).astype(np.int16).tobytes())
    return b.getvalue()


def cloud_asr(x):
    r = _http.post("https://api.deepseek.com/v1/tools/asr", timeout=(4, 10),
                   headers={"Authorization": f"Bearer {env('deepseek_api_key')}"},
                   files={"file": ("a.wav", to_wav(x), "audio/wav")})
    r.raise_for_status()
    return r.json().get("text", "").strip()


# ---------------- 主体 ----------------
class Voice:
    def __init__(self):
        cfg = sherpa_onnx.VadModelConfig()
        cfg.silero_vad.model = f"{MIRROR}/vad/silero_vad.onnx"
        cfg.silero_vad.threshold = CONF["VAD_THRESHOLD"]
        cfg.silero_vad.min_silence_duration = CONF["VAD_MIN_SILENCE"]
        cfg.silero_vad.min_speech_duration = CONF["VAD_MIN_SPEECH"]
        cfg.silero_vad.max_speech_duration = CONF["VAD_MAX_SPEECH"]
        cfg.sample_rate = SR
        self.vad = sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=60)
        self.q = queue.Queue(maxsize=6)
        self.session = threading.Lock()          # 同一时间只跑一个对话/定时任务
        self.mode, self.until = "idle", 0.0      # idle / listen（喊了魔镜等下文）/ follow（说完等追问）/ busy
        self.busy_until = 0.0
        self.history, self.hist_t = [], 0.0
        self.speaking_now = False                # VAD 判断当前有人在说话
        self.last_seg_start = 0.0
        self.replies = sorted(glob.glob(f"{VOICE}/wake_*.wav"))
        self.err_net = f"{VOICE}/err_net.wav"
        speaker.on_fail = lambda: subprocess.run(["pw-play", self.err_net], timeout=30) if os.path.exists(self.err_net) else None
        threading.Thread(target=self.worker, daemon=True).start()

    # ---------- 麦克风 + VAD ----------
    def mic_loop(self):
        rec = subprocess.Popen(["arecord", "-q", "-D", "default", "-f", "S16_LE", "-r", str(SR), "-c", "1", "-t", "raw"],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        ring = np.zeros(0, np.float32); base = 0     # 最近 30 秒原始音频，ring[0] 对应第 base 个采样
        fed = 0
        t_start = time.time()
        zeros = np.zeros(WIN, np.float32)
        try:
            while True:
                b = rec.stdout.read(WIN * 2)
                if len(b) < WIN * 2:
                    raise RuntimeError("arecord 断了")
                x = np.frombuffer(b, np.int16).astype(np.float32) / 32768
                now = time.time()
                deaf = now - t_start < 1.0 or speaker.deaf() or external_mute() or airplay_active()
                ring = np.concatenate([ring, x])
                if len(ring) > SR * 30:
                    cut = len(ring) - SR * 30
                    ring = ring[cut:]; base += cut
                self.vad.accept_waveform(zeros if deaf else x)   # 不听的时候喂静音，保持采样计数对齐
                fed += WIN
                sp = self.vad.is_speech_detected()
                if sp and not self.speaking_now:
                    self.last_seg_start = now
                self.speaking_now = sp
                while not self.vad.empty():
                    seg = self.vad.front
                    s0, n = seg.start, len(seg.samples)
                    self.vad.pop()
                    a = max(s0 - int(0.25 * SR), base)          # 往前多拿 0.25 秒，防吞字头
                    z = min(s0 + n + int(0.15 * SR), base + len(ring))
                    audio = ring[a - base:z - base].copy()
                    if len(audio) < 0.35 * SR:
                        continue
                    try:
                        self.q.put_nowait((audio, now))
                    except queue.Full:
                        log("识别排队满了，丢一句")
                self.tick(now)
        finally:
            rec.kill()

    def tick(self, now):
        # 窗口到点 → 表情回待命（mode 不在这里清，识别还在路上的那句话仍按窗口内处理）
        if self.mode in ("listen", "follow") and now > self.until + 2.5 and self.q.empty() \
                and not self.session.locked() and not speaker.busy:
            self.mode = "idle"
            caption.hide_later(3)
            if read_face() in ("listening", "thinking", "speaking"):
                write_face("idle")

    # ---------- 识别 → 唤醒 / 对话 ----------
    def worker(self):
        while True:
            audio, t_end = self.q.get()
            if t_end < self.busy_until:     # 对话进行中录到的（多半是电视/自己的回声），丢掉
                continue
            t0 = time.time()
            try:
                text = cloud_asr(audio)
            except Exception as e:  # noqa: BLE001
                log("云端识别失败", repr(e))
                continue
            dt_asr = time.time() - t0
            if not text:
                continue
            woke, rest = split_wake(text)
            if CONF["LOG_TEXT"]:
                log(f"  听到 {len(audio) / SR:.1f}s「{text}」识别 {dt_asr:.2f}s（说完后 {time.time() - t_end:.2f}s）"
                    f"{' → 唤醒' if woke else ''} [{self.mode}]")
            if woke:
                if CONF["SAVE_WAKE_CLIPS"]:
                    os.makedirs("/tmp/wake-clips", exist_ok=True)
                    open(f"/tmp/wake-clips/{time.strftime('%H%M%S')}.wav", "wb").write(to_wav(audio))
                self.on_wake(rest, text)
            elif self.mode in ("listen", "follow") and t_end <= self.until + 0.5:
                self.converse(text, follow=self.mode == "follow")

    def on_wake(self, rest, text):
        poke()
        # 距上一轮超过 HISTORY_TTL（默认 5 分钟）才新开 session；5 分钟内再喊魔镜、或追问窗口里直接说，都接着聊
        new = time.time() - self.hist_t > CONF["HISTORY_TTL"]
        if new:
            self.history = []
        log(f"★ 唤醒「{text}」（{'新 session' if new else f'接着上次聊，已有 {len(self.history) // 2} 轮'}）")
        if len(rest) >= 2:
            self.converse(rest)
            return
        # 只喊了「魔镜」：如果对方已经接着往下说了，就不插嘴回「我在」
        caption.new("", who="你")
        write_face("listening")
        if not self.speaking_now and self.replies:
            speaker.play_file(random.choice(self.replies))
        self.mode, self.until = "listen", time.time() + CONF["LISTEN_WINDOW"]

    def converse(self, text, follow=False):
        with self.session:
            self.mode = "busy"
            poke()
            caption.new(text)
            user = text if not follow else f"（追问窗口听到的，可能不是对你说的）{text}"
            try:
                said = agent.run(user, history=self.history)
            except Exception as e:  # noqa: BLE001
                log("Agent 出错", repr(e))
                said = []
                speaker.say("哎呀，我脑子卡了一下，你再说一遍好吗？")
            speaker.wait()
            self.history = (self.history + [{"role": "user", "content": text},
                                            {"role": "assistant", "content": "\n".join(said) or "（没有回应）"}])[-int(CONF["HISTORY_TURNS"]) * 2:]
            self.hist_t = time.time()
            self.busy_until = time.time()
            if said:
                write_face("listening")
                self.mode, self.until = "follow", time.time() + CONF["FOLLOW_WINDOW"]
            else:
                self.mode, self.until = "idle", 0
                write_face("idle")
            caption.hide_later(CONF["FOLLOW_WINDOW"] + 4)

    # ---------- 定时任务 ----------
    def run_job(self, job):
        if not wait_network():
            log(f"⏰ {job['name']}：等了 8 分钟没网")
            fb = f"{VOICE}/morning_fallback.wav" if "早安" in job["name"] else f"{VOICE}/task_fail.wav"
            speaker.play_file(fb); speaker.wait()
            return
        if not self.session.acquire(timeout=180):
            log(f"⏰ {job['name']}：等对话结束等太久，放弃")
            return
        try:
            self.mode = "busy"
            ap = airplay_active()
            if not ap:
                poke(); time.sleep(2.5)          # 等显示器醒
            caption.new(job["name"], who="⏰")
            try:
                said = agent.run("", job=job)
                if not said:
                    log("⏰ 子 Agent 一句话都没说")
            except Exception as e:  # noqa: BLE001
                log(f"⏰ {job['name']} 失败", repr(e))
                speaker.play_file(f"{VOICE}/task_fail.wav")
            speaker.wait()
            self.busy_until = time.time()
            if not ap:
                write_face("idle")
            caption.hide_later(15)
        finally:
            self.mode, self.until = "idle", 0
            self.session.release()


def wait_network(limit=480):
    import socket
    t = time.time()
    while time.time() - t < limit:
        try:
            socket.getaddrinfo("api.deepseek.com", 443)
            return True
        except OSError:
            time.sleep(15)
    return False


MORNING_PROMPT = ("查今天的天气（默认城市；如果长期记忆里有其他通勤城市也可以顺带看看），给全家做一段早安播报。要求：口语化、有人情味，像家人在说话；80 到 130 个字；"
                  "先打招呼，再说今天几月几号星期几和天气（只挑最有用的：温度范围、会不会下雨），"
                  "然后给一条跟天气挂钩的具体小建议（穿衣、带伞、防晒、喝水之类），最后一句暖心的话。")


def main():
    load_conf()
    os.makedirs(AGENT, exist_ok=True)
    init_caption()
    v = Voice()
    scheduler.runner = v.run_job
    scheduler.ensure("早安天气播报", {"prompt": MORNING_PROMPT, "repeat": "daily", "time": "07:05"})
    scheduler.start()
    start_weather_prefetch()
    log("start", CONF, "任务", [j["id"] + j["name"] for j in scheduler.jobs])
    write_face(read_face() or "idle")
    while True:
        try:
            v.mic_loop()
        except Exception as e:  # noqa: BLE001
            log("麦克风循环出错", repr(e))
        time.sleep(2)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--say":          # 调试：直接把一句话交给 Agent，不走麦克风
        load_conf(); os.makedirs(AGENT, exist_ok=True); init_caption()
        caption.new(" ".join(sys.argv[2:]))
        agent.run(" ".join(sys.argv[2:]), kind="debug"); speaker.wait()
        write_face("idle"); caption.hide_later(4); time.sleep(4.5)
    else:
        main()
