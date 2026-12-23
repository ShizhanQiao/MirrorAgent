#!/usr/bin/env python3
"""用豆包双向流式 TTS（seed-tts-2.0）把短句合成成 wav。
用法：python synth.py 输出目录 名字=文本 [名字=文本 ...]
key 从项目根目录 .env 的 tts_key 读取。"""
import asyncio, copy, json, sys, uuid, wave
from pathlib import Path

import websockets
sys.path.insert(0, str(Path(__file__).parent))
from protocols import (EventType, MsgType, finish_connection, finish_session, receive_message,
                       start_connection, start_session, task_request, wait_for_event)

URL = "wss://openspeech.bytedance.com/api/v3/tts/bidirection"
SPEAKER = "zh_female_vv_uranus_bigtts"
RATE = 24000


def env_key():
    for p in [Path(__file__).resolve().parents[i] / ".env" for i in range(4)]:
        if p.exists():
            for line in p.read_text().splitlines():
                if line.strip().startswith("tts_key="):
                    return line.split("=", 1)[1].strip().strip('"\'')
    raise SystemExit("找不到 .env 里的 tts_key")


async def synth_one(ws, text):
    base = {"req_params": {"speaker": SPEAKER,
                           "audio_params": {"format": "pcm", "sample_rate": RATE}}}
    req = copy.deepcopy(base); req["event"] = EventType.StartSession
    sid = str(uuid.uuid4())
    await start_session(ws, json.dumps(req).encode(), sid)
    await wait_for_event(ws, MsgType.FullServerResponse, EventType.SessionStarted)
    req = copy.deepcopy(base); req["event"] = EventType.TaskRequest; req["req_params"]["text"] = text
    await task_request(ws, json.dumps(req).encode(), sid)
    await finish_session(ws, sid)
    pcm = bytearray()
    while True:
        msg = await receive_message(ws)
        if msg.type == MsgType.FullServerResponse:
            if msg.event == EventType.SessionFinished:
                break
        elif msg.type == MsgType.AudioOnlyServer:
            pcm.extend(msg.payload)
        else:
            raise RuntimeError(f"TTS 失败: {msg}")
    return bytes(pcm)


async def main(out, items):
    out = Path(out); out.mkdir(parents=True, exist_ok=True)
    headers = {"X-Api-Key": env_key(), "X-Api-Resource-Id": "seed-tts-2.0",
               "X-Api-Connect-Id": str(uuid.uuid4())}
    ws = await websockets.connect(URL, additional_headers=headers, proxy=None, max_size=10 * 1024 * 1024)
    try:
        await start_connection(ws)
        await wait_for_event(ws, MsgType.FullServerResponse, EventType.ConnectionStarted)
        for name, text in items:
            pcm = await synth_one(ws, text)
            with wave.open(str(out / f"{name}.wav"), "wb") as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(RATE); w.writeframes(pcm)
            print(f"{name}.wav  {len(pcm) / 2 / RATE:.2f}s  {text}")
    finally:
        await finish_connection(ws)
        await ws.close()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], [a.split("=", 1) for a in sys.argv[2:]]))
