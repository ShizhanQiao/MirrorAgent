"""Agent 工具：天气、定时任务（增删改查）、对用户说话 reply、结束 finish

天气：Open-Meteo 在海外，偶尔会卡十几秒 → 后台每 20 分钟预取默认城市存缓存，问天气直接用缓存（40 分钟内算新鲜）；
缓存旧了才现查：Open-Meteo（3s 连接 / 6s 读）→ 失败换 wttr.in → 再失败就用 24 小时内的旧缓存并注明时间。
"""
import datetime as dt
import json
import os
import threading
import time

import requests

from common import AGENT, CITY_DEFAULT, log
from scheduler import scheduler

WMO = {0: "晴", 1: "晴间多云", 2: "多云", 3: "阴", 45: "有雾", 48: "有雾", 51: "毛毛雨", 53: "小雨", 55: "小雨",
       56: "冻雨", 57: "冻雨", 61: "小雨", 63: "中雨", 65: "大雨", 66: "冻雨", 67: "冻雨", 71: "小雪", 73: "中雪",
       75: "大雪", 77: "雪粒", 80: "阵雨", 81: "阵雨", 82: "强阵雨", 85: "阵雪", 86: "阵雪", 95: "雷阵雨",
       96: "雷阵雨伴冰雹", 99: "强雷阵雨伴冰雹"}
WEEK = "一二三四五六日"
WWO = {"113": "晴", "116": "多云", "119": "多云", "122": "阴", "143": "有薄雾", "149": "有雾霾", "176": "零星阵雨", "179": "零星阵雪",
       "182": "雨夹雪", "185": "冻毛毛雨", "200": "有雷暴", "227": "吹雪", "230": "暴风雪", "248": "有雾", "260": "冻雾",
       "263": "毛毛雨", "266": "毛毛雨", "281": "冻毛毛雨", "284": "冻毛毛雨", "293": "小雨", "296": "小雨", "299": "中雨",
       "302": "中雨", "305": "大雨", "308": "暴雨", "311": "冻雨", "314": "冻雨", "317": "雨夹雪", "320": "雨夹雪",
       "323": "小雪", "326": "小雪", "329": "中雪", "332": "中雪", "335": "大雪", "338": "大雪", "350": "冰粒",
       "353": "小阵雨", "356": "阵雨", "359": "强阵雨", "362": "阵性雨夹雪", "365": "阵性雨夹雪", "368": "小阵雪",
       "371": "阵雪", "374": "冰粒", "377": "冰粒", "386": "雷阵雨", "389": "强雷阵雨", "392": "雷阵雪", "395": "强雷阵雪"}
_geo_cache = {"广州": (23.13, 113.26, "广州")}
_ALIAS = {"家": CITY_DEFAULT, "家里": CITY_DEFAULT}


TIMEOUT = (3, 6)            # (连接, 读) 秒
FRESH = 40 * 60             # 缓存多久以内直接用
STALE_OK = 24 * 3600        # 实在查不到时，多旧的缓存还能拿来凑合
CACHE_PATH = f"{AGENT}/weather_cache.json"
_wlock = threading.Lock()
_wcache = {}                # 城市 → [查到的时间戳, 结果]


def _norm_city(city):
    c = (city or "").strip().rstrip("市") or CITY_DEFAULT
    return _ALIAS.get(c, c)


def _geo(city):
    if city in _geo_cache:
        return _geo_cache[city]
    r = requests.get("https://geocoding-api.open-meteo.com/v1/search", timeout=TIMEOUT,
                     params={"name": city, "count": 1, "language": "zh"})
    res = (r.json().get("results") or [None])[0]
    if not res:
        raise ValueError(f"找不到城市：{city}")
    _geo_cache[city] = (res["latitude"], res["longitude"], res["name"])
    return _geo_cache[city]


def _day_tag(i, dd):
    tag = ["今天", "明天", "后天"][i] if i < 3 else ""
    return f"{dd.isoformat()}（{tag}星期{WEEK[dd.weekday()]}）"


def _open_meteo(city):
    lat, lon, name = _geo(city)
    r = requests.get("https://api.open-meteo.com/v1/forecast", timeout=TIMEOUT, params={
        "latitude": lat, "longitude": lon, "timezone": "Asia/Shanghai", "forecast_days": 7,
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,"
                 "precipitation_sum,uv_index_max,wind_speed_10m_max",
    })
    r.raise_for_status()
    j = r.json(); c, d = j["current"], j["daily"]
    days = []
    for i, day in enumerate(d["time"]):
        days.append(f"{_day_tag(i, dt.date.fromisoformat(day))}{WMO.get(d['weather_code'][i], '未知')}，"
                    f"{d['temperature_2m_min'][i]:.0f}~{d['temperature_2m_max'][i]:.0f}度，"
                    f"降雨概率{d['precipitation_probability_max'][i]}%，雨量{d['precipitation_sum'][i]}mm，"
                    f"紫外线{d['uv_index_max'][i]}，最大风速{d['wind_speed_10m_max'][i]:.0f}km/h")
    return {"城市": name,
            "现在": f"{WMO.get(c['weather_code'], '未知')}，{c['temperature_2m']:.0f}度，体感{c['apparent_temperature']:.0f}度，"
                    f"湿度{c['relative_humidity_2m']}%，风速{c['wind_speed_10m']:.0f}km/h",
            "未来7天": days}


def _wttr(city):
    """备用源（只有 3 天预报）。知道经纬度就用经纬度，中文城市名 wttr 认得不稳"""
    loc = f"{_geo_cache[city][0]},{_geo_cache[city][1]}" if city in _geo_cache else city
    j = requests.get(f"https://wttr.in/{loc}", timeout=TIMEOUT, params={"format": "j1", "lang": "zh"}).json()
    c = j["current_condition"][0]
    def desc(h):     # wttr 的 lang_zh 经常还是英文 → 按天气代码自己翻
        v = ((h.get("lang_zh") or [{"value": ""}])[0]["value"]).strip()
        return v if v and not v.isascii() else WWO.get(str(h.get("weatherCode")), v or "未知")
    days = []
    for i, w in enumerate(j["weather"]):
        hs = w.get("hourly") or [{}]
        noon = hs[len(hs) // 2]
        days.append(f"{_day_tag(i, dt.date.fromisoformat(w['date']))}{desc(noon)}，{w['mintempC']}~{w['maxtempC']}度，"
                    f"降雨概率{max(int(h.get('chanceofrain', 0)) for h in hs)}%，"
                    f"雨量{sum(float(h.get('precipMM', 0)) for h in hs):.1f}mm，紫外线{w.get('uvIndex', '?')}")
    return {"城市": city,
            "现在": f"{desc(c)}，{c['temp_C']}度，体感{c['FeelsLikeC']}度，湿度{c['humidity']}%，风速{c['windspeedKmph']}km/h",
            "未来3天": days}


def _fetch(city):
    try:
        return _open_meteo(city)
    except Exception as e1:  # noqa: BLE001
        log(f"  天气 open-meteo 失败（{city}）", repr(e1)[:200])
        try:
            return _wttr(city)
        except Exception as e2:  # noqa: BLE001
            log(f"  天气 wttr.in 也失败（{city}）", repr(e2)[:200])
            raise RuntimeError("两个天气服务都连不上") from e2


def _load_cache():
    try:
        _wcache.update(json.load(open(CACHE_PATH, encoding="utf-8")))
    except (OSError, ValueError):
        pass


def _remember(city, res):
    with _wlock:
        _wcache[city] = [time.time(), res]
        try:
            tmp = CACHE_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(_wcache, f, ensure_ascii=False)
            os.replace(tmp, CACHE_PATH)
        except OSError:
            pass
    return res


def get_weather(a):
    city = _norm_city(a.get("city"))
    with _wlock:
        if not _wcache:
            _load_cache()
    hit = _wcache.get(city)
    same_day = hit and time.strftime("%Y-%m-%d", time.localtime(hit[0])) == dt.date.today().isoformat()
    if same_day and time.time() - hit[0] < FRESH:        # 过了零点「今天/明天」就不对了，要重查
        return hit[1]
    try:
        return _remember(city, _fetch(city))
    except Exception as e:  # noqa: BLE001
        if hit and time.time() - hit[0] < STALE_OK:
            return dict(hit[1], 注意=f"天气服务暂时连不上，这是 {time.strftime('%m-%d %H:%M', time.localtime(hit[0]))} 查到的数据，"
                                     f"里面的「今天/明天」以那时为准，说的时候提一句数据是几点的")
        return {"error": f"天气服务暂时连不上（{e}）。不要再重试，直接告诉家人过一会儿再问。"}


PREFETCH = (CITY_DEFAULT,)      # 后台预取默认城市天气，可按需追加通勤城市


def start_weather_prefetch(every=1200):
    """后台每 20 分钟预取默认城市天气（失败 3 分钟后重试）。问天气时就不用现连海外服务器了"""
    def loop():
        with _wlock:
            _load_cache()
        while True:
            try:
                for c in PREFETCH:
                    _remember(c, _fetch(c))
                wait = every
            except Exception as e:  # noqa: BLE001
                log("天气预取失败", repr(e)[:200])
                wait = 180
            time.sleep(wait)
    threading.Thread(target=loop, daemon=True).start()


# ---------------- 工具清单（OpenAI function 格式） ----------------
def _fn(name, desc, props=None, required=()):
    return {"type": "function", "function": {"name": name, "description": desc, "parameters": {
        "type": "object", "properties": props or {}, "required": list(required)}}}


_SCHED_PROPS = {
    "name": {"type": "string", "description": "任务的简短名字，例如「早安天气播报」「提醒关火」"},
    "prompt": {"type": "string", "description": "到点后交给子 Agent 执行的完整指令（子 Agent 看不到现在的对话），"
                                                 "要写清楚做什么、对谁说、说什么风格。子 Agent 能查天气、能说话。"
                                                 "例：「查今天天气，用温暖俏皮的语气给全家做早安播报，提醒穿衣带伞」"
                                                 "「提醒家人：该关火了，汤已经炖了一小时」"},
    "repeat": {"type": "string", "enum": ["once", "daily", "weekdays", "weekends", "weekly"],
               "description": "once 一次性 / daily 每天 / weekdays 工作日 / weekends 周末 / weekly 每周指定几天"},
    "time": {"type": "string", "description": "执行时间 HH:MM，24 小时制"},
    "date": {"type": "string", "description": "仅 once：日期 YYYY-MM-DD；不填则取最近的这个时间（今天没过就今天，过了就明天）"},
    "days": {"type": "array", "items": {"type": "integer"}, "description": "仅 weekly：星期几，1=周一 … 7=周日"},
    "in_minutes": {"type": "number", "description": "「X 分钟后」这种相对时间直接填分钟数（会自动换算成一次性任务），填了就不用填 time/date"},
}

TOOLS_MAIN = [
    _fn("reply", "对家人说话：文字会显示在镜子上并用语音念出来。直接回答问题、确认操作结果、中途告诉对方「稍等我查一下」都用它。"
                 "口语、简短（一般不超过 60 字），不要 markdown、表情符号、列表、括号注释；数字用阿拉伯数字，温度说「度」。",
        {"text": {"type": "string", "description": "要说的话"}}, ["text"]),
    _fn("finish", "本轮结束：该做的都做了、该说的都说了就调用（可以和 reply 在同一轮一起调用）。不需要回应时也直接调用它。"),
    _fn("get_weather", "查询天气：当前实况 + 未来 7 天每日预报（天气、温度范围、降雨概率、雨量、紫外线、风速）。",
        {"city": {"type": "string", "description": "地点，默认取配置的城市（common.py 的 CITY_DEFAULT）"}}),
    _fn("schedule_create", "新建定时任务（闹钟/提醒/每天的播报等）。到点会启动一个子 Agent 按 prompt 执行，并把结果说给家人听。",
        _SCHED_PROPS, ["name", "prompt"]),
    _fn("schedule_list", "查看所有定时任务（编号、名字、什么时候、下次执行时间、要做的事）。"),
    _fn("schedule_update", "修改定时任务：只填要改的字段。",
        dict(_SCHED_PROPS, id={"type": "string", "description": "任务编号，例如 t3"},
             enabled={"type": "boolean", "description": "false 暂停 / true 恢复"}), ["id"]),
    _fn("schedule_cancel", "取消（删除）一个定时任务。", {"id": {"type": "string", "description": "任务编号，例如 t3"}}, ["id"]),
]
SUB_TOOL_NAMES = {"reply", "finish", "get_weather"}
TOOLS_SUB = [t for t in TOOLS_MAIN if t["function"]["name"] in SUB_TOOL_NAMES]

_IMPL = {
    "get_weather": get_weather,
    "schedule_create": scheduler.create,
    "schedule_list": scheduler.list,
    "schedule_update": scheduler.update,
    "schedule_cancel": scheduler.cancel,
}


def run_tool(name, args):
    """执行普通工具（reply / finish 由 Agent 循环自己处理），返回给模型看的字符串"""
    fn = _IMPL.get(name)
    if not fn:
        return json.dumps({"error": f"没有这个工具：{name}"}, ensure_ascii=False)
    try:
        res = fn(args)
    except Exception as e:  # noqa: BLE001
        log(f"  工具 {name} 出错", repr(e))
        res = {"error": str(e)}
    return json.dumps(res, ensure_ascii=False)
