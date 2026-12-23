"""公共小工具：路径、日志、key、表情状态、屏幕字幕、投屏检测、静音文件"""
import json
import os
import subprocess
import threading
import time

HOME = os.path.expanduser("~")
MIRROR = f"{HOME}/mirror"
FACE = f"{MIRROR}/face"
AGENT = f"{MIRROR}/agent"
VOICE = f"{FACE}/voice"
LOG = f"{MIRROR}/agent.log"
MUTE_FILE = f"{FACE}/mute_until"
CITY_DEFAULT = "广州"                      # 默认查询天气的城市，按所在城市修改
MEMORY = f"{AGENT}/MEMORY.md"              # 全局长期记忆：每轮对话注入 system prompt，夜里 dream.py 整理
CONV_DIR = f"{AGENT}/conversations"        # 每天一个 YYYY-MM-DD.jsonl，记录跟魔镜的每轮对话，给 dream.py 用

_log_lock = threading.Lock()


def read_memory():
    try:
        return open(MEMORY, encoding="utf-8").read().strip()
    except OSError:
        return ""


def record_turn(kind, user, said, actions=()):
    """记一轮对话。kind：chat（家人对魔镜说话）/ job（定时任务）/ debug（--say 调试，做梦时忽略）"""
    try:
        os.makedirs(CONV_DIR, exist_ok=True)
        rec = {"t": time.time(), "time": time.strftime("%Y-%m-%d %H:%M:%S"), "kind": kind,
               "user": user, "said": list(said), "actions": list(actions)}
        with _log_lock, open(f"{CONV_DIR}/{time.strftime('%Y-%m-%d')}.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError as e:
        log("记录对话失败", repr(e))


def log(*a):
    msg = time.strftime("%m-%d %H:%M:%S ") + " ".join(map(str, a))
    print(msg, flush=True)
    with _log_lock:
        try:
            if os.path.exists(LOG) and os.path.getsize(LOG) > 2_000_000:
                os.replace(LOG, LOG + ".1")
            with open(LOG, "a", encoding="utf-8") as f:
                f.write(msg + "\n")
        except OSError:
            pass


def env(key):
    for line in open(f"{MIRROR}/.env", encoding="utf-8"):
        if line.startswith(key + "="):
            return line.split("=", 1)[1].strip().strip("'\"")
    raise KeyError(key)


def _atomic_write(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def write_face(state):
    _atomic_write(f"{FACE}/state", state + "\n")


def read_face():
    try:
        return open(f"{FACE}/state").read().strip()
    except OSError:
        return ""


def poke():
    """告诉 sleepd 有人在（亮屏、重置犯困计时）"""
    _atomic_write(f"{FACE}/poke", str(time.time()))


def mute_for(seconds):
    """让麦克风在这段时间内不听（防止自己的声音把自己叫醒）"""
    until = time.time() + seconds
    try:
        old = float(open(MUTE_FILE).read().strip() or 0)
    except (OSError, ValueError):
        old = 0
    _atomic_write(MUTE_FILE, str(max(old, until)))


def external_mute():
    try:
        return time.time() < float(open(MUTE_FILE).read().strip() or 0)
    except (OSError, ValueError):
        return False


_ap_cache = [0.0, False]


def airplay_active():
    """iPhone 正在投屏（uxplay 的 7000 端口有连接）。1 秒缓存"""
    if time.time() - _ap_cache[0] < 1:
        return _ap_cache[1]
    try:
        out = subprocess.run(["ss", "-Htn", "state", "established", "( sport = :7000 )"],
                             capture_output=True, text=True, timeout=3).stdout
        v = bool(out.strip())
    except Exception:  # noqa: BLE001
        v = False
    _ap_cache[:] = [time.time(), v]
    return v


class Caption:
    """屏幕字幕：写 ~/mirror/face/caption.json，表情页每 150ms 拉一次。
    投屏时不写（表情页本来就藏着）。"""
    PATH = f"{FACE}/caption.json"

    def __init__(self):
        self.lock = threading.Lock()
        self.seq = 0
        self.data = {"seq": 0, "show": False, "who": "", "user": "", "reply": ""}
        self.clear_at = 0.0
        threading.Thread(target=self._clearer, daemon=True).start()
        self._flush()

    def _flush(self):
        try:
            _atomic_write(self.PATH, json.dumps(self.data, ensure_ascii=False))
        except OSError:
            pass

    def new(self, user="", who="你"):
        with self.lock:
            self.seq += 1
            self.clear_at = 0
            self.data = {"seq": self.seq, "show": not airplay_active(), "who": who, "user": user, "reply": ""}
            self._flush()

    def set_user(self, user):
        with self.lock:
            self.data["user"] = user
            self.data["show"] = not airplay_active()
            self._flush()

    def set_reply(self, reply):
        with self.lock:
            if self.data.get("reply") != reply:
                self.data["reply"] = reply
                self._flush()

    def hide_later(self, seconds=6):
        with self.lock:
            self.clear_at = time.time() + seconds

    def _clearer(self):
        while True:
            time.sleep(0.5)
            with self.lock:
                if self.clear_at and time.time() > self.clear_at:
                    self.clear_at = 0
                    self.data["show"] = False
                    self._flush()


caption = Caption.__new__(Caption)   # 真正初始化放到 init_caption()，避免 import 时就写文件


def init_caption():
    Caption.__init__(caption)
