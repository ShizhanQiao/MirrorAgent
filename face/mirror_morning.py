#!/usr/bin/env python3
"""每天早上 7:05 的独立早安天气播报脚本（可选；正式版已由 agent/scheduler.py 托管为可语音修改/取消的每日定时任务）

流程：Open-Meteo 查广州天气（免 key；失败退到 wttr.in）
   → DeepSeek（deepseek-flash = V4.1 Flash，非思考模式）写一段有人情味的早安播报
   → 豆包 TTS（vv 音色）合成 → 亮屏、小球「在说」、播放 → 回待命
任何一步失败都有兜底：天气拿不到就只说早安；DeepSeek 失败用模板；TTS 失败只记日志。
手动试播：~/mirror/venv/bin/python ~/mirror/face/mirror_morning.py      只生成不播放：加 --dry
key：~/mirror/.env（deepseek_api_key / tts_key）   日志：~/mirror/morning.log
"""
import asyncio
import datetime as dt
import json
import os
import subprocess
import sys
import time
import wave

import requests

HOME = os.path.expanduser("~")
FACE = f"{HOME}/mirror/face"
LOG = f"{HOME}/mirror/morning.log"
OUT = f"{HOME}/mirror/morning"
sys.path.insert(0, f"{HOME}/mirror/tts_tools")

CITY, LAT, LON = "广州", 23.13, 113.26
WEEK = "一二三四五六日"
WMO = {0: "晴", 1: "晴间多云", 2: "多云", 3: "阴", 45: "有雾", 48: "有雾", 51: "毛毛雨", 53: "小雨", 55: "小雨",
       56: "冻雨", 57: "冻雨", 61: "小雨", 63: "中雨", 65: "大雨", 66: "冻雨", 67: "冻雨", 71: "小雪", 73: "中雪",
       75: "大雪", 77: "雪粒", 80: "阵雨", 81: "阵雨", 82: "强阵雨", 85: "阵雪", 86: "阵雪", 95: "雷阵雨",
       96: "雷阵雨伴冰雹", 99: "强雷阵雨伴冰雹"}


def log(*a):
    msg = time.strftime("%m-%d %H:%M:%S ") + " ".join(map(str, a))
    print(msg, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(msg + "\n")


def env(key):
    for line in open(f"{HOME}/mirror/.env", encoding="utf-8"):
        if line.startswith(key + "="):
            return line.split("=", 1)[1].strip().strip("'\"")
    raise KeyError(key)


# ---------------- 天气 ----------------
def weather():
    try:
        r = requests.get("https://api.open-meteo.com/v1/forecast", timeout=10, params={
            "latitude": LAT, "longitude": LON, "timezone": "Asia/Shanghai", "forecast_days": 1,
            "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,uv_index_max",
        })
        r.raise_for_status()
        j = r.json(); c, d = j["current"], j["daily"]
        return {
            "城市": CITY,
            "现在": f"{WMO.get(c['weather_code'], '未知')}，{c['temperature_2m']:.0f}°C，体感 {c['apparent_temperature']:.0f}°C，湿度 {c['relative_humidity_2m']}%",
            "白天": WMO.get(d["weather_code"][0], "未知"),
            "最高": f"{d['temperature_2m_max'][0]:.0f}°C", "最低": f"{d['temperature_2m_min'][0]:.0f}°C",
            "降雨概率": f"{d['precipitation_probability_max'][0]}%", "紫外线指数": d["uv_index_max"][0],
        }
    except Exception as e:  # noqa: BLE001
        log("open-meteo 失败", e)
    try:
        j = requests.get("https://wttr.in/Guangzhou?format=j1&lang=zh", timeout=10).json()
        c, d = j["current_condition"][0], j["weather"][0]
        desc = (c.get("lang_zh") or c["weatherDesc"])[0]["value"]
        rain = max(int(h.get("chanceofrain", 0)) for h in d["hourly"])
        return {"城市": CITY, "现在": f"{desc}，{c['temp_C']}°C，体感 {c['FeelsLikeC']}°C，湿度 {c['humidity']}%",
                "最高": f"{d['maxtempC']}°C", "最低": f"{d['mintempC']}°C", "降雨概率": f"{rain}%"}
    except Exception as e:  # noqa: BLE001
        log("wttr.in 也失败", e)
        return None


# ---------------- 文案 ----------------
SYSTEM = ("你是家里魔镜上的小黄球，一个温暖、俏皮、贴心的家庭小伙伴。每天早上你给全家人做一段早安播报，会被直接念出来。"
          "要求：口语化、有人情味，像家人在说话；80 到 130 个字；先打招呼，再说今天星期几和天气（只挑最有用的：温度范围、会不会下雨），"
          "然后给一条具体的小建议（穿衣、带伞、防晒、喝水之类，跟天气挂钩），最后一句暖心的话。"
          "不要用表情符号、不要 markdown、不要括号注释、不要列表，数字用阿拉伯数字，温度说「度」不要写「°C」。")


def script(w):
    now = dt.datetime.now()
    today = f"{now.month}月{now.day}日，星期{WEEK[now.weekday()]}"
    user = f"今天是{today}。天气数据：{json.dumps(w, ensure_ascii=False) if w else '今天没查到天气'}。请写今天的早安播报。"
    try:
        r = requests.post("https://api.deepseek.com/chat/completions", timeout=30,
                          headers={"Authorization": f"Bearer {env('deepseek_api_key')}"},
                          json={"model": "deepseek-flash", "thinking": {"type": "disabled"}, "temperature": 1.0,
                                "max_tokens": 400, "messages": [{"role": "system", "content": SYSTEM},
                                                                 {"role": "user", "content": user}]})
        r.raise_for_status()
        text = r.json()["choices"][0]["message"]["content"].strip()
        if text:
            return text.replace("°C", "度").replace("℃", "度")
    except Exception as e:  # noqa: BLE001
        log("DeepSeek 失败，用模板", e)
    if w:
        return (f"早上好呀！今天{today}，{CITY}{w.get('白天', w['现在'].split('，')[0])}，"
                f"{w['最低'].rstrip('°C')}到{w['最高'].rstrip('°C')}度，降雨概率{w['降雨概率']}。出门前看一眼天，照顾好自己，今天也要开开心心的！")
    return f"早上好呀！今天{today}。新的一天开始啦，照顾好自己，今天也要开开心心的！"


# ---------------- 播放 ----------------
def write_face(s):
    with open(f"{FACE}/state.tmp", "w") as f:
        f.write(s + "\n")
    os.replace(f"{FACE}/state.tmp", f"{FACE}/state")


def airplay_active():
    try:
        out = subprocess.run(["ss", "-Htn", "state", "established", "( sport = :7000 )"],
                             capture_output=True, text=True, timeout=3).stdout
        return bool(out.strip())
    except Exception:  # noqa: BLE001
        return False


def play(path):
    with wave.open(path) as w:
        dur = w.getnframes() / w.getframerate()
    if airplay_active():
        # 正在投屏：不碰屏幕、不切表情（表情页是隐藏的，动它只会白占 CPU 拖慢解码），只把声音叠在上面播
        log("正在投屏 → 只播声音，不动画面")
        with open(f"{FACE}/mute_until", "w") as f:
            f.write(str(time.time() + dur + 4))
        subprocess.run(["pw-play", "--volume=1.0", path], timeout=dur + 30)
        return
    # 叫醒屏幕（sleepd 会亮屏、亮度回 100），播放期间让唤醒词别听
    with open(f"{FACE}/poke", "w") as f:
        f.write(str(time.time()))
    with open(f"{FACE}/mute_until", "w") as f:
        f.write(str(time.time() + dur + 4))
    time.sleep(2.5)                      # 等显示器从深睡里醒过来
    write_face("speaking")
    subprocess.run(["pw-play", "--volume=1.0", path], timeout=dur + 30)
    write_face("idle")


def wait_network(limit=480):
    """7:05 时 WiFi 可能还没连上：每 15 秒试一次 DNS，最多等 8 分钟"""
    import socket
    t = time.time()
    while time.time() - t < limit:
        try:
            socket.getaddrinfo("api.deepseek.com", 443)
            return True
        except OSError:
            time.sleep(15)
    return False


def main():
    os.makedirs(OUT, exist_ok=True)
    if not wait_network():
        log("等了 8 分钟还是没网，播兜底早安")
        play(f"{FACE}/voice/morning_fallback.wav")
        return
    t0 = time.time()
    w = weather()
    log("天气", w)
    text = script(w)
    log("播报稿", text)
    import synth  # ~/mirror/tts_tools/synth.py
    synth.env_key = lambda: env("tts_key")
    name = dt.date.today().isoformat()
    path = f"{OUT}/{name}.wav"
    try:
        asyncio.run(synth.main(OUT, [(name, text)]))
    except Exception as e:  # noqa: BLE001
        log("TTS 失败，播兜底早安", repr(e))
        path = f"{FACE}/voice/morning_fallback.wav"
    log(f"准备好了，用时 {time.time() - t0:.1f}s，{'只生成不播放（--dry）' if '--dry' in sys.argv else '开始播放'}")
    if "--dry" not in sys.argv:
        play(path)
    for old in sorted(os.listdir(OUT))[:-14]:   # 留两周
        os.remove(f"{OUT}/{old}")
    log("播完")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        log("播报失败", repr(e))
        raise
