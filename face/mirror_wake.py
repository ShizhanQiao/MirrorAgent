#!/usr/bin/env python3
"""唤醒「魔镜 / 魔镜魔镜」→ 亮屏 + 小球「在听」+ 随机回一句「我在」

两条路并行，谁先命中算谁（纯本地，不上云）：
  1. 快路：sherpa-onnx 关键词检测（3.3M 小模型，拼音 m ó j ìng）。命中即唤醒，但远场下很难命中
  2. 主路：能量 VAD 切出一句话 → 本地 paraformer-small 识别成文字 → 转拼音
          → 句子开头的音节属于 PREFIXES（默认 mo/mao/mu/wo/lao）就唤醒
     实测镜子麦克风下「魔镜魔镜」会被听成：模型模型 / 模具模具 / 毛病毛病 / 魔线魔剑 / 劳动 …
     说完一句后约 1 秒唤醒（等 0.5 秒静音判断说完 + 识别 0.4 秒）

播放回复、晨间播报、AirPlay 投屏时不听（防止自己把自己叫醒、防止短剧台词误唤醒）
暂不接 Agent：在听 LISTEN_HOLD 秒后回到待命
配置：~/mirror/wake.conf   日志：~/mirror/wake.log（会记下每句识别结果，方便调参）
"""
import glob
import os
import queue
import random
import subprocess
import threading
import time
import wave

import numpy as np
import sherpa_onnx
from pypinyin import lazy_pinyin

HOME = os.path.expanduser("~")
KWS = f"{HOME}/mirror/kws"
ASR = f"{HOME}/mirror/asr"
FACE = f"{HOME}/mirror/face"
LOG = f"{HOME}/mirror/wake.log"
MUTE_FILE = f"{FACE}/mute_until"   # 别的程序（晨间播报）往里写一个时间戳，到点前不听
DBG = "/tmp/wake-debug"

CONF = {"THRESHOLD": 0.20, "BOOST": 2.0, "LISTEN_HOLD": 6.0, "COOLDOWN": 3.0, "VOLUME": 1.0,
        "PREFIXES": "mo,mao,mu,wo,lao", "VAD_MARGIN_DB": 10.0, "VAD_MIN_DB": -50.0,
        "AGC_TARGET_DB": -22.0, "AGC_MAX_GAIN": 30.0, "DEBUG": 1.0, "LOG_TEXT": 1.0}


def load_conf():
    try:
        for line in open(f"{HOME}/mirror/wake.conf", encoding="utf-8"):
            line = line.split("#")[0].strip()
            if "=" in line:
                k, v = (x.strip() for x in line.split("=", 1))
                if k in CONF:
                    CONF[k] = v if isinstance(CONF[k], str) else float(v)
    except FileNotFoundError:
        pass


def log(*a):
    msg = time.strftime("%m-%d %H:%M:%S ") + " ".join(map(str, a))
    print(msg, flush=True)
    try:
        if os.path.exists(LOG) and os.path.getsize(LOG) > 1_000_000:
            os.replace(LOG, LOG + ".1")
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(msg + "\n")
    except OSError:
        pass


def write_face(state):
    with open(f"{FACE}/state.tmp", "w") as f:
        f.write(state + "\n")
    os.replace(f"{FACE}/state.tmp", f"{FACE}/state")


def read_face():
    try:
        return open(f"{FACE}/state").read().strip()
    except OSError:
        return ""


def poke():
    with open(f"{FACE}/poke", "w") as f:
        f.write(str(time.time()))


def external_mute():
    try:
        return time.time() < float(open(MUTE_FILE).read().strip() or 0)
    except (OSError, ValueError):
        return False


def airplay_active():
    try:
        out = subprocess.run(["ss", "-Htn", "state", "established", "( sport = :7000 )"],
                             capture_output=True, text=True, timeout=3).stdout
        return bool(out.strip())
    except Exception:  # noqa: BLE001
        return False


def save_wav(path, pcm_bytes):
    with wave.open(path, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000); w.writeframes(pcm_bytes)


class AGC:
    """摄像头麦克风很小声 → 按最近说话的音量把增益拉上来（只给关键词小模型用；paraformer 自己会归一化）"""
    def __init__(self):
        self.floor, self.gain = -55.0, 8.0

    def __call__(self, x, db):
        if db > self.floor + 8:
            want = min(CONF["AGC_MAX_GAIN"], 10 ** ((CONF["AGC_TARGET_DB"] - db) / 20))
            self.gain += 0.2 * (want - self.gain)
        return np.clip(x * self.gain, -1, 1)


class Wake:
    def __init__(self):
        m = "epoch-12-avg-2-chunk-16-left-64.int8.onnx"
        kwfile = f"{KWS}/keywords.txt"
        open(kwfile, "w").write(f"m ó j ìng :{CONF['BOOST']} #{CONF['THRESHOLD']} @魔镜\n")
        self.kws = sherpa_onnx.KeywordSpotter(
            tokens=f"{KWS}/tokens.txt", encoder=f"{KWS}/encoder-{m}", decoder=f"{KWS}/decoder-{m}",
            joiner=f"{KWS}/joiner-{m}", keywords_file=kwfile, num_threads=1, provider="cpu",
            max_active_paths=4, keywords_score=CONF["BOOST"], keywords_threshold=CONF["THRESHOLD"],
            num_trailing_blanks=1)
        self.asr = sherpa_onnx.OfflineRecognizer.from_paraformer(
            paraformer=f"{ASR}/model.int8.onnx", tokens=f"{ASR}/tokens.txt", num_threads=2)
        self.prefixes = {p.strip() for p in CONF["PREFIXES"].split(",") if p.strip()}
        self.replies = sorted(glob.glob(f"{FACE}/voice/wake_*.wav"))
        self.lock = threading.Lock()
        self.last_wake = 0.0
        self.mute_until = 0.0        # 自己播放回复期间不听
        self.back_to_idle = 0.0
        self.q = queue.Queue(maxsize=4)
        os.makedirs(DBG, exist_ok=True)
        threading.Thread(target=self.asr_worker, daemon=True).start()

    # ---------- 唤醒动作 ----------
    def muted(self):
        return time.time() < self.mute_until or external_mute()

    def trigger(self, how, text=""):
        with self.lock:
            now = time.time()
            if now - self.last_wake < CONF["COOLDOWN"] or self.muted():
                return False
            self.last_wake = now
            prev = read_face()
            log(f"★ 唤醒 [{how}] {text}（之前 {prev}）")
            poke(); write_face("listening")
            if self.replies:
                f = random.choice(self.replies)
                with wave.open(f) as w:
                    dur = w.getnframes() / w.getframerate()
                # 显示器从深睡醒来要 1~2 秒，声音先出没关系
                self.mute_until = now + dur + 0.8
                subprocess.Popen(["pw-play", f"--volume={CONF['VOLUME']}", f],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.back_to_idle = now + CONF["LISTEN_HOLD"]
            return True

    # ---------- 主路：本地识别 + 拼音开头匹配 ----------
    def asr_worker(self):
        while True:
            pcm, t_end, started_muted = self.q.get()
            if started_muted:
                continue
            x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768
            t0 = time.time()
            s = self.asr.create_stream()
            s.accept_waveform(16000, x)
            self.asr.decode_stream(s)
            text = s.result.text.strip()
            if not text:
                continue
            py = lazy_pinyin(text)
            hit = bool(py) and py[0] in self.prefixes
            woke = hit and self.trigger("识别", f"「{text}」{' '.join(py[:4])}")
            if CONF["LOG_TEXT"]:
                log(f"  听到 {len(x)/16000:.1f}s「{text}」{' '.join(py[:4])} "
                    f"识别 {time.time()-t0:.2f}s{' → 命中' if hit else ''}{'' if woke or not hit else '（冷却/静音中，忽略）'}")
            if CONF["DEBUG"]:
                save_wav(f"{DBG}/{time.strftime('%H%M%S')}{'_HIT' if hit else ''}.wav", pcm)
                for old in sorted(glob.glob(f"{DBG}/*.wav"))[:-40]:
                    os.remove(old)

    # ---------- 麦克风主循环 ----------
    def run(self):
        stream = self.kws.create_stream()
        rec = subprocess.Popen(["arecord", "-q", "-D", "default", "-f", "S16_LE", "-r", "16000", "-c", "1", "-t", "raw"],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        agc = AGC()
        floor = -55.0
        seg, pre, loud_n, quiet_n, seg_muted = None, [], 0, 0, False
        airplay, next_ap = False, 0.0
        started = time.time()
        try:
            while True:
                b = rec.stdout.read(3200)  # 0.1 秒
                if len(b) < 3200:
                    raise RuntimeError("arecord ended")
                now = time.time()
                if now > next_ap:
                    airplay, next_ap = airplay_active(), now + 2
                x = np.frombuffer(b, dtype=np.int16).astype(np.float32) / 32768
                db = 20 * np.log10(float(np.sqrt(np.mean(x * x))) + 1e-9)
                if now - started < 1.5:      # 开麦爆音
                    continue
                floor = floor + 0.3 * (db - floor) if db < floor else floor + 0.005
                agc.floor = floor
                deaf = airplay or self.muted()

                # 快路：关键词小模型
                stream.accept_waveform(16000, agc(x, db))
                while self.kws.is_ready(stream):
                    self.kws.decode_stream(stream)
                    if self.kws.get_result(stream):
                        self.kws.reset_stream(stream)
                        if not deaf:
                            self.trigger("关键词")

                # 主路：能量 VAD 切句
                loud = db > max(floor + CONF["VAD_MARGIN_DB"], CONF["VAD_MIN_DB"])
                if seg is None:
                    pre = (pre + [b])[-4:]                         # 0.4 秒预滚，防吞字头
                    if loud:
                        seg, loud_n, quiet_n, seg_muted = list(pre), 1, 0, deaf
                else:
                    seg.append(b)
                    seg_muted = seg_muted or deaf
                    loud_n += loud
                    quiet_n = 0 if loud else quiet_n + 1
                    if quiet_n >= 5 or len(seg) >= 60:              # 静音 0.5 秒 = 说完；最长 6 秒
                        if loud_n >= 3:
                            try:
                                self.q.put_nowait((b"".join(seg), now, seg_muted))
                            except queue.Full:
                                log("识别排队满了，丢一句")
                        seg, pre = None, []

                if self.back_to_idle and now > self.back_to_idle:
                    self.back_to_idle = 0.0
                    if read_face() == "listening":
                        write_face("idle")
        finally:
            rec.kill()


def main():
    load_conf()
    w = Wake()
    log("start", CONF)
    while True:
        try:
            w.run()
        except Exception as e:  # noqa: BLE001
            log("error", e)
        time.sleep(2)


if __name__ == "__main__":
    main()
