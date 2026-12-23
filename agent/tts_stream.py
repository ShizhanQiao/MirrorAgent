"""豆包双向流式 TTS → 边收边播（aplay 读 stdin 的裸 PCM）

用法：speaker.say("整句话")   —— 进队列，按顺序合成、播放；不阻塞
      speaker.play_file(wav)  —— 本地 wav 也走同一个队列（不会和 TTS 抢喇叭）
      speaker.wait()          —— 等队列播完
注意：调用方要保证传进来的是「完整的一段话」（大模型整段生成完再合成，情感更自然）
"""
import asyncio
import copy
import json
import queue
import subprocess
import sys
import threading
import time
import uuid

import websockets

from common import MIRROR, MUTE_FILE, _atomic_write, airplay_active, env, log, write_face, read_face

sys.path.insert(0, f"{MIRROR}/tts_tools")
from protocols import (EventType, MsgType, finish_connection, finish_session, receive_message,  # noqa: E402
                       start_connection, start_session, task_request, wait_for_event)

URL = "wss://openspeech.bytedance.com/api/v3/tts/bidirection"
SPEAKER = "zh_female_vv_uranus_bigtts"
RATE = 24000
PREBUF = int(RATE * 2 * 0.25)      # 先攒 0.25 秒再开播，防止网络抖一下就卡音


async def _tts(text, on_audio):
    headers = {"X-Api-Key": env("tts_key"), "X-Api-Resource-Id": "seed-tts-2.0",
               "X-Api-Connect-Id": str(uuid.uuid4())}
    async with websockets.connect(URL, additional_headers=headers, proxy=None, max_size=10 * 1024 * 1024,
                                  open_timeout=8) as ws:
        await start_connection(ws)
        await wait_for_event(ws, MsgType.FullServerResponse, EventType.ConnectionStarted)
        base = {"req_params": {"speaker": SPEAKER, "audio_params": {"format": "pcm", "sample_rate": RATE}}}
        sid = str(uuid.uuid4())
        req = copy.deepcopy(base); req["event"] = EventType.StartSession
        await start_session(ws, json.dumps(req).encode(), sid)
        await wait_for_event(ws, MsgType.FullServerResponse, EventType.SessionStarted)
        req = copy.deepcopy(base); req["event"] = EventType.TaskRequest; req["req_params"]["text"] = text
        await task_request(ws, json.dumps(req).encode(), sid)
        await finish_session(ws, sid)
        while True:
            msg = await asyncio.wait_for(receive_message(ws), timeout=15)
            if msg.type == MsgType.FullServerResponse:
                if msg.event == EventType.SessionFinished:
                    break
            elif msg.type == MsgType.AudioOnlyServer:
                on_audio(msg.payload)
            else:
                raise RuntimeError(f"TTS 出错: {msg}")
        await finish_connection(ws)


class Speaker:
    def __init__(self):
        self.q = queue.Queue()
        self.busy = False            # 正在出声（麦克风据此不听）
        self.quiet_until = 0.0       # 播完后再静 0.7 秒（房间混响）
        self.pending = 0
        self.lock = threading.Lock()
        self.on_fail = None          # TTS 失败时的兜底（播本地 wav）
        threading.Thread(target=self._worker, daemon=True).start()

    # ---- 对外 ----
    def say(self, text, face=True):
        text = (text or "").strip()
        if text:
            self._put(("tts", text, face))

    def play_file(self, path, face=True):
        self._put(("file", path, face))

    def wait(self, timeout=120):
        t = time.time()
        while time.time() - t < timeout:
            with self.lock:
                if self.pending == 0:
                    return
            time.sleep(0.05)

    def deaf(self):
        return self.busy or time.time() < self.quiet_until

    # ---- 内部 ----
    def _put(self, item):
        with self.lock:
            self.pending += 1
        self.q.put(item)

    def _worker(self):
        while True:
            kind, arg, face = self.q.get()
            self.busy = True
            _atomic_write(MUTE_FILE, str(time.time() + 120))   # 别的进程（调试脚本）也知道我在说话
            prev = read_face()
            show = face and not airplay_active()
            try:
                if kind == "tts":
                    self._speak(arg, show)
                else:
                    if show:
                        write_face("speaking")
                    subprocess.run(["pw-play", arg], timeout=120)
            except Exception as e:  # noqa: BLE001
                log("播放失败", repr(e))
                if kind == "tts" and self.on_fail:
                    try:
                        self.on_fail()
                    except Exception:  # noqa: BLE001
                        pass
            finally:
                if show and read_face() == "speaking":
                    write_face(prev if prev in ("listening", "thinking") else "idle")
                self.quiet_until = time.time() + 0.7
                _atomic_write(MUTE_FILE, str(self.quiet_until))
                self.busy = False
                with self.lock:
                    self.pending -= 1

    def _speak(self, text, show):
        t0 = time.time()
        buf = bytearray()
        st = {"p": None, "first": None, "bytes": 0}

        def start_player():
            st["p"] = subprocess.Popen(["aplay", "-q", "-t", "raw", "-f", "S16_LE", "-r", str(RATE), "-c", "1", "-"],
                                       stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
            if show:
                write_face("speaking")

        def on_audio(chunk):
            st["bytes"] += len(chunk)
            if st["first"] is None:
                st["first"] = time.time() - t0
            if st["p"] is None:
                buf.extend(chunk)
                if len(buf) >= PREBUF:
                    start_player(); st["p"].stdin.write(bytes(buf)); buf.clear()
            else:
                st["p"].stdin.write(chunk)

        try:
            for attempt in range(3):          # 偶发 DNS 解析失败/握手超时：还没出声就重试（出了声就不重来，免得念两遍）
                try:
                    asyncio.run(_tts(text, on_audio))
                    break
                except Exception as e:  # noqa: BLE001
                    if st["bytes"] or attempt == 2:
                        raise
                    log(f"TTS 第{attempt + 1}次没连上（{e!r}），重试")
                    time.sleep(0.4 + attempt * 0.6)
            if st["p"] is None and buf:
                start_player(); st["p"].stdin.write(bytes(buf))
        finally:
            if st["p"]:
                try:
                    st["p"].stdin.close()
                except OSError:
                    pass
                st["p"].wait(timeout=120)
        dur = st["bytes"] / 2 / RATE
        log(f"🔊 播完 {dur:.1f}s（首包 {st['first'] or 0:.2f}s）「{text[:40]}{'…' if len(text) > 40 else ''}」")
        if not st["bytes"]:
            raise RuntimeError("TTS 没有返回声音")


speaker = Speaker()
