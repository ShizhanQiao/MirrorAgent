"""ReAct Agent：DeepSeek（deepseek-flash，非思考）流式 function calling

每一轮模型必须调用工具（tool_choice=required）：
  get_weather / schedule_* → 执行后把结果喂回去，进入下一轮
  reply(text)             → 文字流式显示在镜子上；整段生成完才交给 TTS（不边生成边合成）
  finish()                → 结束
模型偶尔不调工具、直接输出文字 → 当作 reply + finish
"""
import datetime as dt
import json
import time

import requests

from common import airplay_active, caption, env, log, read_memory, record_turn, write_face
from scheduler import scheduler, describe  # noqa: F401
from tools import TOOLS_MAIN, TOOLS_SUB, run_tool
from tts_stream import speaker

URL = "https://api.deepseek.com/chat/completions"
CONF = {"MODEL": "deepseek-flash", "TEMPERATURE": 0.8, "MAX_STEPS": 6}
WEEK = "一二三四五六日"
_http = requests.Session()


def now_str():
    n = dt.datetime.now()
    return f"{n.year}年{n.month}月{n.day}日 星期{WEEK[n.weekday()]} {n:%H:%M}"


SYSTEM_MAIN = """你是「小黄球」，住在家里魔镜上的语音助手：温暖、俏皮、贴心，像家人一样说话。
现在是 {now}。问天气没说地方就查默认城市；如果长期记忆里记了家里或通勤城市，按记忆里的城市查。
你收到的是语音识别出来的文字，可能有同音错字，按最合理的意思理解。

工作方式：每一轮都必须调用工具。
- 能直接回答的（闲聊、常识、算数等），同一轮里调用 reply 和 finish。
- 需要信息或要办事就先调工具（查天气、看/建/改/删定时任务），这一轮只调这些工具，不要同时 reply；
  看到工具返回的结果后，下一轮再 reply（按结果说，别猜）+ finish。
- 办完事（设好/改好/取消了定时任务）要 reply 一句告诉家人结果，再 finish。
- 话要短、口语、适合念出来；信息不全又猜不出来时，reply 问一句，然后 finish 等家人回答。
- 这句话如果明显不是对你说的（家人之间聊天被误听到），直接 finish，不要 reply。
- 下面「你记得的事」是你对这个家的长期记忆：自然地用上（比如知道家人的称呼、作息和近期安排），别每次都复述；
  记忆和家人刚说的对不上时，以刚说的为准。
- 家人让你「记住」什么、或者告诉你新情况：reply 一句「好，记下了」之类就行，不用调工具——
  对话都会被记录，每天夜里整理进长期记忆，第二天起就一直记得。

你记得的事（每天夜里自动整理）：
{memory}

定时任务：
- 「明早 7 点」「下午 3 点半」「20 分钟后」这类时间你自己换算：repeat=once 填 time（必要时 date），相对时间用 in_minutes。
- prompt 是到点后交给子 Agent 的完整指令，子 Agent 看不到现在的对话，要写清楚做什么、说什么、什么语气。
  例：「叫我起床」→「用温柔又有点俏皮的语气叫家人起床，告诉他现在几点了」；
      「提醒我关火」→「提醒家人：该关火了」；「每天早上播天气」→「查今天天气，给全家做一段温暖的早安播报，提醒穿衣带伞」。
- 修改或取消前先对照下面的当前任务列表找编号；对不上再 schedule_list，或者问一句。

当前定时任务（{now}）：
{jobs}"""

SYSTEM_SUB = """你是「小黄球」，住在家里魔镜上的语音助手：温暖、俏皮、贴心，像家人一样说话。
现在是 {now}。到了定时任务「{name}」的执行时间。
任务指令：{prompt}

按指令完成：需要信息就先调工具，然后用 reply 把要说的话一次完整说出来（会被直接念出来，口语化，
不要 markdown、表情符号、列表、括号注释；数字用阿拉伯数字，温度说「度」），最后 finish。
家人此刻不一定在镜子前，不要提问、不要等回答。每一轮都必须调用工具。

你记得的事（长期记忆，用得上就用，比如家人的称呼、偏好和近期安排）：
{memory}"""


# ---------------- 流式解析 ----------------
def partial_json_string(buf, key="text"):
    """从还没生成完的 JSON 参数里抠出 key 对应的字符串（流式显示用）"""
    i = buf.find(f'"{key}"')
    if i < 0:
        return ""
    i = buf.find(":", i)
    if i < 0:
        return ""
    i = buf.find('"', i)
    if i < 0:
        return ""
    out, j = [], i + 1
    esc = {"n": "\n", "t": " ", '"': '"', "\\": "\\", "/": "/", "r": "", "b": "", "f": ""}
    while j < len(buf):
        ch = buf[j]
        if ch == '"':
            break
        if ch == "\\":
            if j + 1 >= len(buf):
                break
            nx = buf[j + 1]
            if nx == "u":
                if j + 6 > len(buf):
                    break
                try:
                    out.append(chr(int(buf[j + 2:j + 6], 16)))
                except ValueError:
                    pass
                j += 6
                continue
            out.append(esc.get(nx, nx)); j += 2
            continue
        out.append(ch); j += 1
    return "".join(out)


def chat_stream(messages, tools, on_reply_text=None):
    """返回 (content, calls[{id,name,args_str}])；reply 的参数一边生成一边回调 on_reply_text(index, 部分文字)"""
    body = {"model": CONF["MODEL"], "messages": messages, "tools": tools, "tool_choice": "required",
            "thinking": {"type": "disabled"}, "temperature": CONF["TEMPERATURE"], "max_tokens": 800, "stream": True}
    r = _http.post(URL, json=body, stream=True, timeout=(6, 40),
                   headers={"Authorization": f"Bearer {env('deepseek_api_key')}"})
    if r.status_code != 200:
        raise RuntimeError(f"DeepSeek {r.status_code}: {r.text[:300]}")
    content, calls = "", {}
    for raw in r.iter_lines():
        if not raw or not raw.startswith(b"data:"):
            continue
        data = raw[5:].strip()
        if data == b"[DONE]":
            break
        ch = json.loads(data)["choices"]
        if not ch:
            continue
        delta = ch[0].get("delta") or {}
        if delta.get("content"):
            content += delta["content"]
            if on_reply_text:
                on_reply_text(-1, content)
        for tc in delta.get("tool_calls") or []:
            c = calls.setdefault(tc.get("index", 0), {"id": "", "name": "", "args": ""})
            c["id"] = tc.get("id") or c["id"]
            fn = tc.get("function") or {}
            c["name"] += fn.get("name") or ""
            c["args"] += fn.get("arguments") or ""
            if on_reply_text and c["name"] == "reply":
                on_reply_text(tc.get("index", 0), partial_json_string(c["args"]))
    return content, [calls[k] for k in sorted(calls)]


# ---------------- ReAct 循环 ----------------
def run(user_text, history=(), job=None, kind="chat"):
    """跑一轮对话（或一个定时任务）。返回这一轮说出口的话（列表）。
    每轮都记进 conversations/当天.jsonl（kind=debug 的做梦时忽略）"""
    said, actions = [], []
    try:
        return _run(user_text, history, job, said, actions)
    finally:
        if job:
            record_turn("job", f"定时任务「{job['name']}」：{job['prompt']}", said, actions)
        else:
            record_turn(kind, user_text, said, actions)


def _run(user_text, history, job, said, actions):
    t0 = time.time()
    memory = read_memory() or "（还没有）"
    if job:
        sys_prompt = SYSTEM_SUB.format(now=now_str(), name=job["name"], prompt=job["prompt"], memory=memory)
        messages = [{"role": "system", "content": sys_prompt}, {"role": "user", "content": "开始执行。"}]
        tools = TOOLS_SUB
    else:
        jobs = scheduler.list()["jobs"]
        jl = "\n".join(f"- {j['id']}｜{j['name']}｜{j['when']}｜下次 {j['next_run']}｜{'暂停中' if not j['enabled'] else '启用'}｜要做的事：{j['prompt']}"
                       for j in jobs) or "（暂无）"
        messages = [{"role": "system", "content": SYSTEM_MAIN.format(now=now_str(), jobs=jl, memory=memory)}, *history,
                    {"role": "user", "content": user_text}]
        tools = TOOLS_MAIN
    shown = {"partial": {}}

    def on_text(idx, txt):
        shown["partial"][idx] = txt
        caption.set_reply("\n".join(said + [t for _, t in sorted(shown["partial"].items()) if t]))

    def thinking():
        if not speaker.busy and not airplay_active():
            write_face("thinking")

    for step in range(int(CONF["MAX_STEPS"])):
        thinking()
        t1 = time.time()
        shown["partial"] = {}
        content, calls = chat_stream(messages, tools, on_text)
        log(f"  🧠 第{step + 1}步 {time.time() - t1:.2f}s → " + (", ".join(f"{c['name']}{c['args']}" for c in calls) or f"纯文字「{content}」"))
        if not calls:                               # 没调工具：把文字当回复
            if content.strip():
                said.append(content.strip()); speaker.say(content.strip())
            break
        messages.append({"role": "assistant", "content": content or "",
                         "tool_calls": [{"id": c["id"], "type": "function",
                                         "function": {"name": c["name"], "arguments": c["args"] or "{}"}} for c in calls]})
        done = False
        acting = any(c["name"] not in ("reply", "finish") for c in calls)   # 这一轮有真正的动作
        for c in calls:
            try:
                args = json.loads(c["args"] or "{}")
            except ValueError:
                args = {}
            if c["name"] in ("reply", "finish") and acting:
                # 跟动作同一轮的回复是没看结果就说的（比如「明天就开始」，其实明天是周六），扣下来
                result = "没有执行：请先看本轮工具的返回结果，下一轮再 reply 和 finish"
            elif c["name"] == "reply":
                text = str(args.get("text", "")).strip()
                if text:
                    said.append(text)
                    speaker.say(text)            # 整段话生成完了才合成
                result = "已经说给家人听了"
            elif c["name"] == "finish":
                done, result = True, "好的"
            else:
                result = run_tool(c["name"], args)
                actions.append(f"{c['name']} {c['args'] or ''}"[:300] + f" → {result[:200]}")
                log(f"  🔧 {c['name']} → {result[:300]}")
            messages.append({"role": "tool", "tool_call_id": c["id"], "content": result})
        caption.set_reply("\n".join(said))
        if done:
            break
    else:
        log("  ⚠️ 步数用完还没 finish")
    log(f"  ✅ 本轮 {time.time() - t0:.1f}s，说了 {len(said)} 句")
    return said
