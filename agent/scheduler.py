"""定时任务：存 ~/mirror/agent/schedules.json，后台线程每 5 秒看一眼，到点交给子 Agent 执行

一条任务：
  {"id": "t3", "name": "早安天气播报", "prompt": "交给子 Agent 的完整指令",
   "repeat": "once|daily|weekdays|weekends|weekly", "time": "07:05", "date": "2026-11-21"（仅 once）,
   "days": [1, 3, 5]（仅 weekly，1=周一）, "enabled": true, "next": 1763680000.0, "created": "...", "last_run": "..."}
"""
import datetime as dt
import json
import os
import threading
import time

from common import AGENT, log

PATH = f"{AGENT}/schedules.json"
HISTORY = f"{AGENT}/schedules_done.jsonl"
REPEATS = ("once", "daily", "weekdays", "weekends", "weekly")
WEEK = "一二三四五六日"
LATE_OK = 600          # 设备刚开机/网络慢，晚 10 分钟以内的任务照样执行，再晚就算错过


def _parse_time(s):
    s = str(s).strip().replace("：", ":")
    h, m = s.split(":")[:2]
    h, m = int(h), int(m)
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError(f"时间不对：{s}")
    return h, m


def compute_next(job, after=None):
    """下一次执行的时间戳；一次性任务过了就返回 None"""
    now = dt.datetime.fromtimestamp(after or time.time())
    h, m = _parse_time(job["time"])
    if job["repeat"] == "once":
        d = dt.date.fromisoformat(job["date"])
        t = dt.datetime.combine(d, dt.time(h, m))
        return t.timestamp() if t > now else None
    days = {"daily": range(1, 8), "weekdays": range(1, 6), "weekends": (6, 7)}.get(job["repeat"]) or job.get("days") or []
    days = {int(x) for x in days}
    if not days:
        raise ValueError("weekly 需要 days，例如 [1,3,5]")
    for i in range(0, 8):
        d = now.date() + dt.timedelta(days=i)
        t = dt.datetime.combine(d, dt.time(h, m))
        if t > now and d.isoweekday() in days:
            return t.timestamp()
    return None


def describe(job):
    r = job["repeat"]
    when = {"once": job.get("date", ""), "daily": "每天", "weekdays": "工作日", "weekends": "周末",
            "weekly": "每周" + "、".join(WEEK[int(d) - 1] for d in job.get("days", []))}[r]
    nxt = dt.datetime.fromtimestamp(job["next"]).strftime("%m-%d %H:%M") if job.get("next") else "无"
    return {"id": job["id"], "name": job["name"], "when": f"{when} {job['time']}", "enabled": job.get("enabled", True),
            "next_run": nxt, "prompt": job["prompt"]}


class Scheduler:
    def __init__(self):
        self.lock = threading.RLock()
        self.jobs = []
        self.seq = 0
        self.runner = None           # 由主程序注入：runner(job) 到点执行
        self._load()

    # ---------- 存取 ----------
    def _load(self):
        self.mtime = os.path.getmtime(PATH) if os.path.exists(PATH) else 0
        try:
            d = json.load(open(PATH, encoding="utf-8"))
            self.jobs, self.seq = d.get("jobs", []), d.get("seq", 0)
        except (OSError, ValueError):
            self.jobs, self.seq = [], 0

    def _save(self):
        tmp = PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"seq": self.seq, "jobs": self.jobs}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, PATH)
        self.mtime = os.path.getmtime(PATH)

    def _sync(self):
        """别的进程（调试用的 --say）改过文件 → 重新读"""
        if os.path.exists(PATH) and os.path.getmtime(PATH) != self.mtime:
            self._load()

    def _find(self, jid):
        self._sync()
        for j in self.jobs:
            if j["id"] == str(jid).strip():
                return j
        raise KeyError(f"没有编号为 {jid} 的定时任务")

    # ---------- 增删改查（工具调用） ----------
    @staticmethod
    def _apply(job, a):
        """把工具参数合并进任务（create/update 共用）"""
        if a.get("in_minutes") not in (None, ""):
            t = dt.datetime.now() + dt.timedelta(minutes=float(a["in_minutes"]))
            job.update(repeat="once", date=t.date().isoformat(), time=t.strftime("%H:%M"))
        for k in ("name", "prompt", "time", "date", "repeat", "days", "enabled"):
            if a.get(k) not in (None, "", []):
                job[k] = a[k]
        if job.get("repeat") not in REPEATS:
            raise ValueError(f"repeat 只能是 {REPEATS}")
        _parse_time(job.get("time", ""))
        if job["repeat"] == "once":
            if not job.get("date"):   # 没给日期：今天还没到就今天，过了就明天
                h, m = _parse_time(job["time"])
                now = dt.datetime.now()
                d = now.date() if dt.datetime.combine(now.date(), dt.time(h, m)) > now else now.date() + dt.timedelta(days=1)
                job["date"] = d.isoformat()
            dt.date.fromisoformat(job["date"])
        else:
            job.pop("date", None)
        if job["repeat"] == "weekly":
            job["days"] = sorted({int(x) for x in job.get("days", [])})
        else:
            job.pop("days", None)
        job["next"] = compute_next(job)
        if job["next"] is None:
            raise ValueError("这个时间已经过去了")
        return job

    def create(self, a):
        with self.lock:
            self._sync()
            if not a.get("name") or not a.get("prompt"):
                raise ValueError("name 和 prompt 必填")
            job = self._apply({"enabled": True, "repeat": "once"}, a)
            self.seq += 1
            job["id"] = f"t{self.seq}"
            job["created"] = time.strftime("%Y-%m-%d %H:%M")
            self.jobs.append(job)
            self._save()
            log("⏰ 新建定时任务", describe(job))
            return {"ok": True, "job": describe(job)}

    def update(self, a):
        with self.lock:
            job = self._find(a.get("id", ""))
            new = self._apply(dict(job), a)
            job.clear(); job.update(new)
            self._save()
            log("⏰ 修改定时任务", describe(job))
            return {"ok": True, "job": describe(job)}

    def cancel(self, a):
        with self.lock:
            job = self._find(a.get("id", ""))
            self.jobs.remove(job)
            self._save()
            self._history(job, "取消")
            log("⏰ 取消定时任务", describe(job))
            return {"ok": True, "cancelled": describe(job)}

    def list(self, _a=None):
        with self.lock:
            self._sync()
            return {"now": time.strftime("%Y-%m-%d %H:%M"), "jobs": [describe(j) for j in sorted(self.jobs, key=lambda j: j.get("next") or 9e12)]}

    def ensure(self, name, a):
        """开机时保证某个默认任务存在（只在第一次建，之后用户删了就不再加回来）"""
        with self.lock:
            marker = f"{AGENT}/.seeded_{name}"
            if os.path.exists(marker):
                return
            if not any(j["name"] == name for j in self.jobs):
                self.create(dict(a, name=name))
            open(marker, "w").close()

    def _history(self, job, what):
        try:
            with open(HISTORY, "a", encoding="utf-8") as f:
                f.write(json.dumps({"t": time.strftime("%Y-%m-%d %H:%M:%S"), "what": what, **describe(job)}, ensure_ascii=False) + "\n")
        except OSError:
            pass

    # ---------- 到点执行 ----------
    def loop(self):
        while True:
            time.sleep(5)
            due = []
            with self.lock:
                self._sync()
                now = time.time()
                changed = False
                for job in list(self.jobs):
                    if not job.get("enabled", True) or not job.get("next") or job["next"] > now:
                        continue
                    late = now - job["next"]
                    if late <= LATE_OK:
                        due.append(dict(job))
                        job["last_run"] = time.strftime("%Y-%m-%d %H:%M")
                    else:
                        log(f"⏰ 错过了 {job['name']}（晚了 {late / 60:.0f} 分钟，不补）")
                    nxt = compute_next(job, after=max(now, job["next"]) + 1) if job["repeat"] != "once" else None
                    if nxt is None:
                        self.jobs.remove(job)
                        self._history(job, "完成" if late <= LATE_OK else "错过")
                    else:
                        job["next"] = nxt
                    changed = True
                if changed:
                    self._save()
            for job in due:
                log(f"⏰ 到点：{job['id']} {job['name']}")
                threading.Thread(target=self.runner, args=(job,), daemon=True).start()

    def start(self):
        threading.Thread(target=self.loop, daemon=True).start()


scheduler = Scheduler()
