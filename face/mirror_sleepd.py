#!/usr/bin/env python3
"""魔镜休眠管理（暂不接 Agent）

  没人理的时间        表情球      屏幕
  0 ~ T_DROWSY        idle 待命   亮度 100
  T_DROWSY ~ T_NAP    drowsy 犯困 亮度 100
  T_NAP ~ T_DEEP      sleep 小睡  亮度 0（DDC）
  >= T_DEEP           off 不画    DPMS 关屏（显示器提示无信号）
  正在 AirPlay 投屏    off 不画    强制亮屏，计时暂停

"有人理"的来源：
  1. 麦克风：声音比环境底噪高出 MIC_MARGIN_DB 并持续约 0.3 秒（夜间 QUIET 时段不能把深睡叫醒，防止翻身/咳嗽亮屏）
  2. AirPlay：uxplay 端口 7000 上有连接
  3. 手动：touch ~/mirror/face/poke（以后 Agent 也用这个）

配置覆盖：~/mirror/sleep.conf，每行 KEY=VALUE，比如 T_DEEP=900
日志：~/mirror/sleepd.log
"""
import array
import math
import os
import subprocess
import threading
import time

HOME = os.path.expanduser("~")
FACE_DIR = f"{HOME}/mirror/face"
STATE_FILE = f"{FACE_DIR}/state"
POKE_FILE = f"{FACE_DIR}/poke"
CONF_FILE = f"{HOME}/mirror/sleep.conf"
LOG_FILE = f"{HOME}/mirror/sleepd.log"

CONF = {
    "T_DROWSY": 180,        # 秒：没人理 3 分钟开始犯困
    "T_NAP": 300,           # 5 分钟小睡（亮度 0）
    "T_DEEP": 600,          # 10 分钟深睡（关屏）
    "BRIGHT_AWAKE": 100,
    "BRIGHT_NAP": 0,
    "DDC_BUS": 5,
    "MIC": 1,               # 0 = 不用麦克风唤醒
    "MIC_MARGIN_DB": 15,    # 比底噪高多少 dB 算"有人说话"
    "MIC_MIN_DB": -45,      # 绝对下限，再安静的环境也得超过它
    "QUIET": "23:30-07:00", # 这段时间里麦克风不能把深睡叫醒；空字符串 = 不限制
    "AIRPLAY_PORT": 7000,
}


def load_conf():
    try:
        for line in open(CONF_FILE, encoding="utf-8"):
            line = line.split("#", 1)[0].strip()
            if "=" not in line:
                continue
            k, v = (x.strip() for x in line.split("=", 1))
            if k in CONF:
                CONF[k] = type(CONF[k])(v) if not isinstance(CONF[k], str) else v
    except FileNotFoundError:
        pass


def log(*a):
    msg = time.strftime("%m-%d %H:%M:%S ") + " ".join(str(x) for x in a)
    print(msg, flush=True)
    try:
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 1_000_000:
            os.replace(LOG_FILE, LOG_FILE + ".1")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(msg + "\n")
    except OSError:
        pass


def run(*cmd, timeout=15):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).returncode == 0
    except Exception as e:  # noqa: BLE001
        log("cmd fail", cmd, e)
        return False


def in_quiet_hours():
    q = CONF["QUIET"].strip()
    if not q:
        return False
    a, b = q.split("-")
    now = time.strftime("%H:%M")
    return (a <= now < b) if a < b else (now >= a or now < b)


# ---------------- 输出：表情 / 亮度 / DPMS ----------------
def write_face(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        f.write(state + "\n")
    os.replace(tmp, STATE_FILE)


def read_face():
    try:
        return open(STATE_FILE).read().strip()
    except OSError:
        return ""


class Brightness(threading.Thread):
    """DDC 很慢（~1s）且刚亮屏时显示器还没醒会失败 → 后台线程，总是追最新目标值，失败就重试。"""

    def __init__(self):
        super().__init__(daemon=True)
        self.want = None
        self.have = None
        self.ev = threading.Event()

    def set(self, v):
        self.want = v
        self.ev.set()

    def run(self):
        while True:
            self.ev.wait()
            self.ev.clear()
            tries = 0
            while self.want is not None and self.want != self.have and tries < 8:
                v = self.want
                if run("ddcutil", "--bus", str(CONF["DDC_BUS"]), "--noverify", "setvcp", "10", str(v)):
                    self.have = v
                    log("brightness", v)
                else:
                    tries += 1
                    time.sleep(2)


def dpms(on):
    if on:
        run("xset", "dpms", "force", "on")
        run("xset", "-dpms")
        run("xset", "s", "off")
    else:
        run("xset", "+dpms")
        run("xset", "dpms", "0", "0", "0")  # 不要自动计时，只听我们的
        run("xset", "dpms", "force", "off")


# ---------------- 输入：麦克风 / AirPlay / poke ----------------
class Mic(threading.Thread):
    CHUNK = 1600  # 16kHz 下 0.1 秒

    def __init__(self, on_voice):
        super().__init__(daemon=True)
        self.on_voice = on_voice
        self.floor = -55.0
        self.last_report = 0

    def run(self):
        while True:
            if not CONF["MIC"]:
                time.sleep(5)
                continue
            p = subprocess.Popen(["arecord", "-q", "-D", "default", "-f", "S16_LE", "-r", "16000", "-c", "1", "-t", "raw"],
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            try:
                self.loop(p)
            except Exception as e:  # noqa: BLE001
                log("mic error", e)
            p.kill()
            time.sleep(3)

    def loop(self, p):
        hits = []
        started = time.time()
        while True:
            b = p.stdout.read(self.CHUNK * 2)
            if len(b) < self.CHUNK * 2:
                raise RuntimeError("arecord ended")
            a = array.array("h", b)
            rms = math.sqrt(sum(x * x for x in a) / len(a)) or 1.0
            db = 20 * math.log10(rms / 32768)
            if time.time() - started < 1.5:  # 刚开麦的爆音不算
                continue
            # 底噪：往下跟得快，往上跟得很慢（说话不会把底噪抬上去）
            self.floor = self.floor + 0.3 * (db - self.floor) if db < self.floor else self.floor + 0.01
            th = max(self.floor + CONF["MIC_MARGIN_DB"], CONF["MIC_MIN_DB"])
            hits = (hits + [db > th])[-5:]
            if sum(hits) >= 3:
                hits = []
                self.on_voice(db, th)


def airplay_active():
    try:
        out = subprocess.run(["ss", "-Htn", "state", "established", f"( sport = :{CONF['AIRPLAY_PORT']} )"],
                             capture_output=True, text=True, timeout=5).stdout
        return bool(out.strip())
    except Exception:  # noqa: BLE001
        return False


def _xout(*cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
    except Exception:  # noqa: BLE001
        return ""


class Windows:
    """窗口对账：每秒看一眼实际窗口状态，按当前模式摆正（幂等，不开线程，不会互相打架）
       投屏中：uxplay 窗口置顶全屏，表情球最小化
       其他：  表情球恢复显示并全屏"""

    def __init__(self):
        self.raised = set()
        self.missing_since = 0.0
        self.last_restart = 0.0

    def check_face_alive(self, mode):
        """浏览器渲染进程崩了（跑久了偶发 segfault）→ 窗口标题变成「加载页面失败」，找不到 Mirror Face 窗口
           连续 8 秒找不到 → 重启 falkon（深睡/投屏中先不动，等醒来/投屏结束再修；90 秒内最多一次）"""
        if self.face_ids():
            self.missing_since = 0.0
            return
        now = time.time()
        if not self.missing_since:
            self.missing_since = now
            return
        if now - self.missing_since < 8 or now - self.last_restart < 90 or mode in ("deep", "mirror"):
            return
        titles = [l.split(None, 3)[-1] for l in _xout("wmctrl", "-l").splitlines() if "alkon" in l]
        log(f"表情页不见了（窗口：{titles or '无'}）→ 重启 falkon")
        self.last_restart, self.missing_since = now, 0.0
        subprocess.Popen(["setsid", "-f", "bash", os.path.expanduser("~/bin/mirror-face.sh")],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    @staticmethod
    def face_ids():
        return _xout("xdotool", "search", "--name", "Mirror Face").split()

    @staticmethod
    def uxplay_ids():
        pids = set(_xout("pgrep", "-x", "uxplay").split())
        ids = []
        for line in _xout("wmctrl", "-lp").splitlines():
            f = line.split(None, 4)
            if len(f) >= 3 and f[2] in pids:
                ids.append(f[0])
        return ids

    def reconcile(self, mirroring):
        if mirroring:
            ux = self.uxplay_ids()
            for w in ux:
                if w not in self.raised:
                    run("wmctrl", "-i", "-r", w, "-b", "add,above,fullscreen")
                    run("wmctrl", "-i", "-a", w)
                    self.raised.add(w)
            if ux:
                for w in self.face_ids():
                    if "HIDDEN" not in _xout("xprop", "-id", w, "_NET_WM_STATE"):
                        run("xdotool", "windowminimize", w)
        else:
            self.raised.clear()
            for w in self.face_ids():
                st = _xout("xprop", "-id", w, "_NET_WM_STATE")
                if "HIDDEN" in st or "FULLSCREEN" not in st:
                    log("表情球窗口不在前台 → 恢复")
                    run("wmctrl", "-i", "-a", w)
                    run("xdotool", "windowmap", w)
                    run("wmctrl", "-i", "-r", w, "-b", "add,fullscreen")


# ---------------- 主循环 ----------------
def main():
    os.environ.setdefault("DISPLAY", ":0")
    load_conf()
    log("start", CONF)
    bright = Brightness()
    bright.start()

    last_activity = time.time()
    mode = None
    lock = threading.Lock()

    def on_voice(db, th):
        nonlocal last_activity
        with lock:
            if mode == "deep" and in_quiet_hours():
                return
            if time.time() - last_activity > 5:
                log(f"voice {db:.1f}dB (阈值 {th:.1f}) → 有人")
            last_activity = time.time()

    Mic(on_voice).start()
    wins = Windows()
    poke_mtime = os.path.getmtime(POKE_FILE) if os.path.exists(POKE_FILE) else 0
    airplay = False
    tick = 0

    while True:
        tick += 1
        if os.path.exists(POKE_FILE):
            m = os.path.getmtime(POKE_FILE)
            if m != poke_mtime:
                poke_mtime = m
                last_activity = time.time()
                log("poke → 有人")
        if tick % 4 == 0:
            a = airplay_active()
            if a != airplay:
                log("airplay", "开始投屏" if a else "结束投屏")
                airplay = a
        if airplay:
            last_activity = time.time()

        idle = time.time() - last_activity
        if airplay:
            new = "mirror"
        elif idle < CONF["T_DROWSY"]:
            new = "awake"
        elif idle < CONF["T_NAP"]:
            new = "drowsy"
        elif idle < CONF["T_DEEP"]:
            new = "nap"
        else:
            new = "deep"

        if new != mode:
            log(f"{mode} → {new}（{int(idle)}s 没人理）")
            if mode == "deep" or mode is None:
                dpms(True)
            if new == "awake":
                if read_face() in ("off", "sleep", "drowsy", ""):  # 唤醒程序可能已经写了 listening，别覆盖
                    write_face("idle")
                bright.set(CONF["BRIGHT_AWAKE"])
            elif new == "drowsy":
                write_face("drowsy")
                bright.set(CONF["BRIGHT_AWAKE"])
            elif new == "nap":
                write_face("sleep")
                bright.set(CONF["BRIGHT_NAP"])
            elif new == "deep":
                write_face("off")
                bright.set(CONF["BRIGHT_AWAKE"])  # 先恢复亮度再关屏，下次亮屏直接是 100
                time.sleep(2)
                dpms(False)
            elif new == "mirror":
                write_face("off")
                bright.set(CONF["BRIGHT_AWAKE"])
            with lock:
                mode = new
        if tick % 2 == 0:
            wins.reconcile(mode == "mirror")
            wins.check_face_alive(mode)
        time.sleep(0.5)


if __name__ == "__main__":
    main()
