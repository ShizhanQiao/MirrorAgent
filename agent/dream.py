#!/usr/bin/env python3
"""做梦：每天夜里把上次整理以来跟魔镜的对话过一遍，决定要不要改长期记忆 MEMORY.md

  ~/mirror/agent/conversations/YYYY-MM-DD.jsonl   对话记录（agent.py 每轮写一条）
  ~/mirror/agent/MEMORY.md                        全局记忆（每轮对话注入 system prompt）
  ~/mirror/agent/memory_history/                  每次改之前的旧版 + 模型原始输出（出问题能回滚）
  ~/mirror/agent/dream_state.json                 上次整理到哪个时间点
  ~/mirror/dream.log                              日志

没有新对话（只有定时任务/调试）→ 不调模型、不改。
模型：deepseek-v4-pro + thinking（不赶时间）。
systemd --user 定时器 mirror-dream.timer 每天 04:00 跑（错过了开机补跑）。

手动：~/mirror/venv/bin/python ~/mirror/agent/dream.py          正常跑
      ~/mirror/agent/dream.py --dry       只看模型想怎么改，不写文件、不推进进度
      ~/mirror/agent/dream.py --since 2026-11-21   从某天起重新整理（不管上次进度）
"""
import datetime as dt
import glob
import json
import os
import re
import shutil
import socket
import sys
import time

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import AGENT, CONV_DIR, MEMORY, MIRROR, env  # noqa: E402

STATE = f"{AGENT}/dream_state.json"
HIST = f"{AGENT}/memory_history"
LOG = f"{MIRROR}/dream.log"
MODEL = "deepseek-v4-pro"
MAX_CHARS = 5000           # MEMORY.md 上限（每轮对话都要带着它）
MAX_INPUT_CHARS = 60000    # 一次喂给模型的对话记录上限（超了只留最近的）
KEEP_DAYS = 60             # 对话记录保留多少天

SYSTEM = """你在帮家里魔镜上的语音助手「小黄球」整理长期记忆，就像人睡觉时把白天的事整理进记忆。
你会拿到：现在的 MEMORY.md，和上次整理以来家人跟魔镜的对话（语音识别转写，有同音错字）。
任务：判断这些对话里有没有值得长期记住的东西；有就改 MEMORY.md，没有就不改。

值得记：
- 家人是谁、怎么称呼、什么关系；
- 身体/健康状况的变化：检查结果、症状、用药、医生的安排、下一次检查；
- 重要的日期、计划、安排，以及办完了没有；
- 偏好和习惯（喜欢/不喜欢、作息、希望魔镜怎么说话）；
- 家人明确说「记住……」「你要知道……」的内容；
- 魔镜说错了被家人纠正的事实；家里的环境、设备。
不记：
- 闲聊、一次性的问答（问天气、问几点、问个常识）；
- 定时任务本身（魔镜另有任务列表）；
- 明显不是对魔镜说的话（标着「追问窗口听到的，可能不是对你说的」而魔镜没回应的，多半是家人之间聊天，谨慎采信）；
- 你自己推测、对话里没证实的东西；魔镜自己说过的建议（除非家人认可、要求以后照做）。

怎么改：
- 新信息和旧记忆冲突，以新的为准，直接改掉旧的那条，不要留两条互相矛盾的；
- 过时的删掉或缩成一句历史（已经过去的计划、已经好了的短期不适）；
- 每条带日期（YYYY-MM-DD）。会随时间变的量（孕周、年龄、天数）写成「某日 = 多少」的锚点，不要写「现在第几周」；
- 语音识别有错字，按上下文还原（例：「运反」= 孕反），拿不准的不记；
- 医疗信息照家人说的、检查单上的记，不要自己加诊断；
- 保持原有的分节结构，中文短句、精炼；全文不超过 {max_chars} 字，超了就合并、删掉最不重要的；
- 没有值得记的就不改，不要为了改而改，不要改写措辞。

输出格式（严格遵守，别的什么都不要输出）：
不需要改：只输出一行  NO_CHANGE
需要改：
<changes>
- 每行一条：新增/修改/删除了什么，为什么
</changes>
<memory>
完整的新 MEMORY.md（不是差异，是全文）
</memory>"""


def log(*a):
    msg = time.strftime("%m-%d %H:%M:%S ") + " ".join(map(str, a))
    print(msg, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(msg + "\n")


def load_state():
    try:
        return json.load(open(STATE, encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(st):
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE)


def collect(since, until):
    """since < t <= until 的对话（只要 chat）"""
    out = []
    first_day = dt.date.fromtimestamp(since).isoformat() if since else "0000"
    for p in sorted(glob.glob(f"{CONV_DIR}/*.jsonl")):
        if os.path.basename(p)[:10] < first_day:
            continue
        for line in open(p, encoding="utf-8"):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("kind") == "chat" and since < r["t"] <= until:
                out.append(r)
    return out


def fmt(recs):
    lines, day = [], ""
    for r in recs:
        d, hm = r["time"][:10], r["time"][11:16]
        if d != day:
            day = d
            w = "一二三四五六日"[dt.date.fromisoformat(d).weekday()]
            lines.append(f"\n## {d} 星期{w}")
        lines.append(f"[{hm}] 家人：{r['user']}")
        lines.append("  魔镜：" + (" / ".join(r["said"]) if r["said"] else "（没回应）"))
        for a in r.get("actions") or []:
            lines.append(f"  （魔镜操作：{a}）")
    text = "\n".join(lines).strip()
    if len(text) > MAX_INPUT_CHARS:
        text = "……（更早的省略）\n" + text[-MAX_INPUT_CHARS:]
    return text


def wait_network(limit=1800):
    t = time.time()
    while time.time() - t < limit:
        try:
            socket.getaddrinfo("api.deepseek.com", 443)
            return True
        except OSError:
            time.sleep(30)
    return False


def call_model(memory, convo):
    user = (f"今天是 {dt.date.today().isoformat()}。\n\n"
            f"=== 现在的 MEMORY.md ===\n{memory or '（空的，还没有记忆）'}\n\n"
            f"=== 上次整理以来的对话 ===\n{convo}")
    body = {"model": MODEL, "messages": [{"role": "system", "content": SYSTEM.format(max_chars=MAX_CHARS)},
                                         {"role": "user", "content": user}],
            "thinking": {"type": "enabled"}, "reasoning_effort": "high", "max_tokens": 32000, "stream": False}
    last = None
    for attempt in range(4):
        try:
            r = requests.post("https://api.deepseek.com/chat/completions", json=body, timeout=(10, 900),
                              headers={"Authorization": f"Bearer {env('deepseek_api_key')}"})
            if r.status_code == 200:
                j = r.json()
                m = j["choices"][0]["message"]
                return m.get("content") or "", m.get("reasoning_content") or "", j.get("usage", {})
            last = f"HTTP {r.status_code}: {r.text[:300]}"
        except requests.RequestException as e:
            last = repr(e)
        log(f"  第 {attempt + 1} 次调用失败：{last}")
        time.sleep(60 * (attempt + 1))
    raise RuntimeError(last)


def parse(out, old):
    """返回 (new_memory 或 None, changes)。不合格的输出抛异常（不改记忆）"""
    s = out.strip()
    if s == "NO_CHANGE" or (s.endswith("NO_CHANGE") and "<memory>" not in s):
        return None, ""
    m = re.search(r"<memory>\s*(.*?)\s*</memory>", s, re.S)
    if not m:
        raise ValueError("输出里没有 <memory> 块")
    new = m.group(1).strip()
    new = re.sub(r"^```(?:markdown|md)?\s*|\s*```$", "", new).strip()
    ch = re.search(r"<changes>\s*(.*?)\s*</changes>", s, re.S)
    changes = ch.group(1).strip() if ch else ""
    if len(new) < 50:
        raise ValueError(f"新记忆太短（{len(new)} 字），不像正常结果")
    if len(new) > MAX_CHARS * 1.3:
        raise ValueError(f"新记忆太长（{len(new)} 字 > {MAX_CHARS}）")
    if len(old) > 800 and len(new) < len(old) * 0.4:
        raise ValueError(f"新记忆比旧的少了一大半（{len(old)} → {len(new)} 字），怕是误删，不采用")
    if new == old.strip():
        return None, changes
    return new, changes


def prune():
    cut = (dt.date.today() - dt.timedelta(days=KEEP_DAYS)).isoformat()
    for p in glob.glob(f"{CONV_DIR}/*.jsonl"):
        if os.path.basename(p)[:10] < cut:
            os.remove(p)


def main():
    dry = "--dry" in sys.argv
    st = load_state()
    since = st.get("last_until", 0.0)
    if "--since" in sys.argv:
        since = dt.datetime.fromisoformat(sys.argv[sys.argv.index("--since") + 1]).timestamp()
    until = time.time()
    os.makedirs(HIST, exist_ok=True)
    recs = collect(since, until)
    since_s = time.strftime("%m-%d %H:%M", time.localtime(since)) if since else "最开始"
    if not recs:
        log(f"💤 {since_s} 以来没有新对话，不做梦")
        if not dry:
            save_state(dict(st, last_until=until, last_run=time.strftime("%Y-%m-%d %H:%M"), last_result="没有对话"))
        return
    old = open(MEMORY, encoding="utf-8").read() if os.path.exists(MEMORY) else ""
    log(f"🌙 开始做梦：{since_s} 以来 {len(recs)} 轮对话，现有记忆 {len(old)} 字")
    if not wait_network():
        log("没网，放弃（下次再整理，进度不推进）")
        sys.exit(1)
    t0 = time.time()
    out, reasoning, usage = call_model(old, fmt(recs))
    stamp = time.strftime("%Y%m%d-%H%M%S")
    with open(f"{HIST}/dream-{stamp}.txt", "w", encoding="utf-8") as f:
        f.write(f"# 输出\n{out}\n\n# 思考过程\n{reasoning}\n\n# usage\n{json.dumps(usage)}\n")
    log(f"  模型 {time.time() - t0:.0f}s，思考 {len(reasoning)} 字，输出 {len(out)} 字，usage {usage}")
    try:
        new, changes = parse(out, old)
    except ValueError as e:
        log(f"⚠️ 输出不合格，记忆不动：{e}（原始输出见 memory_history/dream-{stamp}.txt）")
        sys.exit(1)       # 进度不推进，明晚连同这些对话再来一次
    if new is None:
        log("😴 没有值得记的，记忆不改")
        result = "不改"
    elif dry:
        log(f"（--dry）打算这样改：\n{changes}\n---- 新 MEMORY.md ----\n{new}")
        return
    else:
        if old:
            shutil.copy2(MEMORY, f"{HIST}/MEMORY-{stamp}.md")
        tmp = MEMORY + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(new + "\n")
        os.replace(tmp, MEMORY)
        log(f"✍️ 记忆已更新（{len(old)} → {len(new)} 字）：\n{changes}")
        result = "已更新"
    if dry:
        return
    save_state(dict(st, last_until=until, last_run=time.strftime("%Y-%m-%d %H:%M"), last_result=result))
    prune()


if __name__ == "__main__":
    main()
