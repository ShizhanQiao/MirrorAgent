# MirrorAgent 🪞

> 一面有「情绪皮肤」、会「做梦」整理长期记忆的纯语音 AI 魔镜 —— 从 3030 铝型材推车、单向透视玻璃到 ReAct 语音大脑与小黄球交互全流程手作。

全网大多数智能魔镜还停留在「树莓派挂个网页显示时间和天气」的阶段。
**MirrorAgent** 的做法不一样：把类似 Claude Code 的长期记忆架构（`MEMORY.md` + 夜间 `dream.py` 自我复盘整理）和流式 ReAct Agent，装进一台 15 年前的二手 J1900 迷你主机和一块单向镜后面——**零摄像头、纯语音交互、隐私友好**，越用越懂全家的生活习惯。

> 🎬 成片视频正在剪辑中，发布后会在此补上链接。  
> 关注全网同名 **@爱学习的乔同学**，看更多 AI 工程与硬件 DIY 实战。

## ✨ 核心特性

- **纯语音唤醒与免唤醒追问**：本地 Silero VAD 断句 + 音量峰值归一化 + 云端 ASR + 拼音容错唤醒词「魔镜魔镜」。一句话直达（如「魔镜魔镜，明天会下雨吗」）或先唤后说均可，答完后保留 8 秒免唤醒追问窗口；同时附带纯离线唤醒备选实现（`face/mirror_wake.py`，sherpa-onnx KWS + Paraformer）
- **流式 ReAct 大脑 + 自主定时管家**：基于 DeepSeek 流式 Function Calling，回复文本实时流式上屏，整段生成完毕后通过火山引擎豆包 Seed-TTS 2.0 双向流式 WebSocket 边收边播（首包约 0.75s）。支持语音创建、查询、修改、取消一次性 / 每日 / 工作日 / 周末 / 每周定时任务，到点自动拉起子 Agent 查天气、念提醒
- **会「做梦」的长期记忆（`MEMORY.md` + `dream.py`）**：全局家庭长期记忆 `MEMORY.md` 自动注入每轮对话与定时任务；白天所有对话按天写入 `conversations/YYYY-MM-DD.jsonl`；每天凌晨 04:00 由 `systemd` 定时器触发 `dream.py`（DeepSeek 深度思考模式），像人睡觉整理白天记忆一样自动去重、用日期锚点更新事实、丢弃废话，并做防误删校验与历史版本备份（`memory_history/`）
- **原创「小黄球」情绪皮肤（纯 HTML/CSS）**：零视频素材、零版权风险，针对 J1900 低性能集显深度优化（独立合成图层 + 仅动画 `transform`/`opacity`）。完整涵盖开机光环启动、满屏蹦跶游走、倾听声波扩散、歪头思考、张嘴播报、犯困点头打哈欠、安睡吹鼻涕泡飘 Zzz 等状态，对话时自动上移并展示流式暖黄大字幕
- **三级休眠 + iPhone AirPlay 无线投屏**：`mirror_sleepd.py` 综合麦克风环境声、交互信号与 AirPlay 连接状态自动流转（待命 → 犯困 → 小睡 DDC 降背光 → 深睡 DPMS 关屏），夜间静默时段防误亮屏；支持 iPhone 一键投屏（`uxplay`），投屏期间自动静音唤醒词并置顶投屏窗口，结束自动恢复小黄球；内置浏览器渲染进程崩溃守护
- **三级兜底天气工具**：Open-Meteo 7 天预报 + 后台每 20 分钟预取本地缓存 + `wttr.in` 备用源 + 24 小时旧缓存兜底，告别海外接口偶发超时

## 🏗️ 系统架构

```text
                      ┌──────────────────────────────────────────────────┐
                      │           J1900 迷你主机（Ubuntu + X11）          │
                      │                                                  │
 麦克风 (arecord) ───►│  mirror_voice.py                                 │
                      │   ├ Silero VAD 断句 → 峰值归一化 → DeepSeek ASR  │
                      │   ├ 唤醒词「魔镜」+ 追问窗口 + 会话历史管理       │
                      │   ├ agent.py (DeepSeek 流式 ReAct + Tool Call)   │
                      │   │   ├─ tools.py      天气(预取+双源兜底)/任务   │
                      │   │   └─ scheduler.py  持久化定时任务 → 子 Agent  │
                      │   └ tts_stream.py (豆包双向 WS → aplay 边收边播) │
                      │          │                         │             │
                      │    写 state/caption.json     按天落盘对话 jsonl   │
                      │          ▼                         ▼             │
 单向镜后竖屏 ◄───────│  face.html (Falkon 全屏)     dream.py (04:00 定时)│
 (1080×1920)          │   └ 小黄球动画 + 流式字幕      └ 更新 MEMORY.md   │
                      │          ▲                                       │
 iPhone AirPlay ─────►│  mirror-airplay.sh (uxplay :7000)                │
                      │  mirror_sleepd.py (DDC 亮度 / DPMS / 窗口对账)    │
                      └──────────────────────────────────────────────────┘
```

各模块之间通过极简的文件状态通信（`face/state`、`face/caption.json`、`face/poke`、`face/mute_until`），彼此解耦、任意进程重启不影响全局，排查问题直接 `cat` 文件即可。

## 📂 目录结构

```text
MirrorAgent/
├── agent/                          # 语音大脑、工具、定时任务与长期记忆
│   ├── mirror_voice.py             # 主程序：VAD 断句 + 唤醒 + 对话循环 + 定时调度
│   ├── agent.py                    # DeepSeek 流式 ReAct Agent（主 Agent & 定时任务子 Agent）
│   ├── tools.py                    # 天气查询（后台预取 + 双源兜底）与定时任务 CRUD 工具
│   ├── scheduler.py                # JSON 持久化定时任务调度器（支持补跑与历史记录）
│   ├── dream.py                    # 夜间记忆整理（「做梦」：复盘对话 → 安全更新 MEMORY.md）
│   ├── tts_stream.py               # 豆包 Seed-TTS 2.0 双向流式 WebSocket → aplay 裸 PCM 播放
│   ├── common.py                   # 公共工具：路径、日志、字幕写入、投屏/静音检测
│   ├── agent.conf                  # 唤醒词拼音容错、VAD 阈值、模型与会话窗口参数
│   ├── MEMORY.md.example           # 家庭长期记忆模板（复制为 MEMORY.md 使用）
│   └── systemd/                    # 凌晨 04:00 自动执行 dream.py 的 user timer 配置
├── face/                           # 镜面视觉交互、休眠守护与投屏脚本
│   ├── face.html                   # 纯 HTML/CSS「小黄球」表情页 + MirrorAgent 开机动画 + 字幕
│   ├── mirror_sleepd.py            # 三级休眠（DDC 亮度 / DPMS 关屏）、AirPlay 窗口对账、崩溃恢复
│   ├── mirror-face.sh              # 本地 HTTP 服务 (:8810) + Falkon 全屏 + 隐藏鼠标启动脚本
│   ├── mirror-wake.sh              # mirror_voice.py 守护脚本
│   ├── mirror-sleepd.sh            # mirror_sleepd.py 守护脚本
│   ├── mirror-airplay.sh           # uxplay AirPlay 投屏接收端守护脚本
│   ├── mirror-boot.sh              # 手动重播 MirrorAgent 开机动画脚本
│   ├── mirror-wifi-switch.sh       # USB 双频网卡（RTL8811CU）切换与断网自愈看门狗模板
│   ├── mirror_wake.py              # 可选：纯本地离线唤醒实现（sherpa-onnx KWS + Paraformer）
│   ├── mirror_morning.py           # 可选：独立早安天气播报脚本（已被 scheduler.py 替代）
│   └── voice/                      # 预合成的唤醒应答（wake_1~6.wav）与离线兜底音频
├── tts_tools/                      # 火山引擎豆包双向流式 TTS 协议与批量合成工具
│   ├── synth.py                    # 命令行批量合成 WAV 脚本
│   └── protocols/                  # 火山引擎 WebSocket 二进制帧协议封装
├── docs/
│   └── mirror-frame-assembly.svg   # 3030 铝型材魔镜推车装配图
├── .env.example                    # API Key 环境变量模板
├── requirements.txt                # Python 依赖清单
└── LICENSE                         # MIT 协议
```

## 🚀 快速开始

### 1. 零硬件零 Key 预览小黄球表情

直接在浏览器打开 `face/face.html`（建议用本地服务或直接拖进 Chrome/Firefox，竖屏预览效果最佳）：

```bash
python3 -m http.server 8810 --directory face
# 浏览器访问 http://127.0.0.1:8810/face.html
```

支持键盘快捷键直接体验全部情绪与彩蛋：
- `0` 隐藏 · `1` 安睡吹泡 · `2` 犯困打哈欠 · `3` 待命游走 · `4` 倾听声波 · `5` 歪头思考 · `6` 张嘴说话
- `b` 或 `7` 重播 MirrorAgent 开机动画 · `8` 隐私友好认证徽章 · `9` 睡前晚安彩蛋

### 2. 部署到镜子主机（Ubuntu / Debian X11）

默认部署根目录为 `~/mirror`，守护脚本放在 `~/bin`。

#### ① 安装系统依赖

```bash
sudo apt update
sudo apt install -y python3-venv falkon wmctrl xdotool x11-xserver-utils \
  unclutter ddcutil alsa-utils pipewire-bin uxplay \
  gstreamer1.0-plugins-base gstreamer1.0-plugins-good \
  gstreamer1.0-plugins-bad gstreamer1.0-libav
# 允许当前用户免 sudo 使用 ddcutil 调亮度（需重新登录生效）
sudo usermod -aG i2c "$USER"
```

#### ② 拷贝代码并安装 Python 依赖

```bash
git clone https://github.com/ShizhanQiao/MirrorAgent.git ~/mirror
cd ~/mirror
python3 -m venv venv
~/mirror/venv/bin/pip install -r requirements.txt
```

#### ③ 下载 Silero VAD 模型

```bash
mkdir -p ~/mirror/vad
curl -L -o ~/mirror/vad/silero_vad.onnx \
  https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx
```

#### ④ 配置凭证、城市与家庭长期记忆

```bash
cp ~/mirror/.env.example ~/mirror/.env
chmod 600 ~/mirror/.env
# 编辑 ~/mirror/.env 填入你的 API Key

cp ~/mirror/agent/MEMORY.md.example ~/mirror/agent/MEMORY.md
# 按自己家的实际情况填写初始记忆（之后每天凌晨由 dream.py 自动维护）
```

需要的 API 凭证：

| 变量名 | 用途 | 获取方式 |
|---|---|---|
| `deepseek_api_key` | 云端 ASR 识别 + `deepseek-flash` 对话 + `deepseek-v4-pro` 夜间整理记忆 | DeepSeek 开放平台 |
| `tts_key` | 火山引擎豆包双向流式语音合成 2.0（`seed-tts-2.0`） | 火山引擎 · 语音技术 |

其他可选定制：
- 默认天气城市：修改 `agent/common.py` 中的 `CITY_DEFAULT`（及 `agent/tools.py` 中的 `PREFETCH`）
- 唤醒词容错与对话窗口：修改 `agent/agent.conf`
- 休眠时间与夜间免打扰时段：在 `~/mirror/sleep.conf` 中覆盖 `face/mirror_sleepd.py` 的默认参数（如 `T_DROWSY`、`T_NAP`、`T_DEEP`、`QUIET=23:30-07:00`）

#### ⑤ 配置守护脚本与夜间「做梦」定时器

```bash
mkdir -p ~/bin
cp ~/mirror/face/mirror-face.sh ~/mirror/face/mirror-wake.sh \
   ~/mirror/face/mirror-sleepd.sh ~/mirror/face/mirror-airplay.sh \
   ~/mirror/face/mirror-boot.sh ~/bin/
chmod +x ~/bin/mirror-*.sh

# 启用每天凌晨 04:00 自动整理长期记忆
mkdir -p ~/.config/systemd/user
cp ~/mirror/agent/systemd/mirror-dream.service \
   ~/mirror/agent/systemd/mirror-dream.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now mirror-dream.timer
```

桌面自启（如 LXQt / XFCE 的 `~/.config/autostart/`）或手动拉起：

```bash
~/bin/mirror-face.sh
nohup ~/bin/mirror-sleepd.sh >/dev/null 2>&1 &
nohup ~/bin/mirror-wake.sh >/dev/null 2>&1 &
nohup ~/bin/mirror-airplay.sh >/dev/null 2>&1 &
```

#### ⑥ 免麦克风调试与演练

```bash
# 直接向 Agent 发一句话（同步上屏字幕 + 播放 TTS，不走麦克风）
~/mirror/venv/bin/python ~/mirror/agent/mirror_voice.py --say "明天需要带伞吗"

# 演练夜间记忆整理（只打印模型想怎么改，不写回 MEMORY.md）
~/mirror/venv/bin/python ~/mirror/agent/dream.py --dry

# 用豆包 TTS 批量合成自定义提示音
~/mirror/venv/bin/python ~/mirror/tts_tools/synth.py ~/mirror/face/voice \
  wake_1=我在 wake_2=我在呢 err_net=网络有点卡，待会再问我吧 task_fail=定时提醒刚才没连上网
```

## 🛠️ 硬件方案与铝型材装配图

本项目实机基于极低成本的「草台可移动」方案搭建：

- **主机**：二手 J1900 迷你工控机（Ubuntu 24.04 LTS + LXQt + X11）
- **屏幕与镜面**：1080p 竖装显示器（`xrandr --rotate right`）+ 450×1550 mm 玻璃贴单向透视膜
- **音频**：免驱 USB 麦克风（未接摄像头画面，纯语音）+ 主板 3.5mm 外接小音箱
- **网络**：外置天线双频 USB 网卡（RTL8811CU，解决镜面银层遮挡板载 2.4G WiFi 信号的问题）
- **框架**：3030 喷砂黑铝型材推车 + 脚轮 + EVA 防刮垫条 + 木背板

![魔镜推车 3030 铝型材装配图](docs/mirror-frame-assembly.svg)

> ⚠️ **装框避坑提示**：装配图里底轨和前后立柱十字交叉搭接处，**普通带定位凸块的角码装不上，两块 T 型板并排也会互相重叠**。实测解法是在这 4 个十字交叉点直接换用**无定位块（平底无导向槽）角码**，T 型板可以整个省掉。

## 🧗 踩坑集锦（实机血泪浓缩）

1. **J1900 渲染性能地雷**：第一版小黄球用了纯 SVG 动画，QtWebEngine 每帧全屏重栅格化导致 CPU 飙到 240%；拆成独立 HTML 图层、只动画 `transform` 和 `opacity` 后降到 ~40%，深睡切 `off` 归零
2. **远场小声麦克风识别翻车**：镜后麦克风录到的人声偏小，原样上传「魔镜魔镜」会被听成「我知我知」；上传 ASR 前做峰值归一化到 `0.7`（上限 30 倍增益）后，识别准确率立竿见影
3. **ReAct 同轮「抢答」陷阱**：模型有时会把 `schedule_create` 和 `reply` 塞进同一轮输出，还没看到调度器返回的真实下次执行日期就胡乱播报；代码在 `acting` 轮强制拦截 `reply`/`finish`，逼模型看完工具返回值再开口
4. **浏览器长跑偶发段错误**：QtWebEngine 连续运行十几个小时后偶发渲染进程 segfault，窗口停在「加载页面失败」；`mirror_sleepd.py` 每秒巡检 `Mirror Face` 窗口，连续 8 秒找不到即自动 `setsid` 重启 `falkon`
5. **单向镜银层是 WiFi 屏蔽罩**：板载 2.4G 网卡（无外置天线）装进镜子后频繁断连；换成带天线的 RTL8811CU USB 双频网卡走 5G，再配合 `mirror-wifi-switch.sh` 逐级重连/重启 NetworkManager/重载驱动看门狗，彻底稳定
6. **回声自听与 AirPlay 抢画面**：播报期间必须写 `mute_until` 并在播完额外静音 0.7s（抵消房间混响），否则魔镜会跟自己聊起来；监测 `uxplay` 7000 端口活跃时自动屏蔽语音、最小化表情页并置顶投屏窗口
7. **海外天气接口偶发卡死**：Open-Meteo 偶发跨境超时拖垮整轮交互；改为后台每 20 分钟预取本地缓存 + `Open-Meteo` → `wttr.in`（中文名不稳改传经纬度）→ 24 小时旧缓存三级兜底

## 🙏 致谢

[DeepSeek](https://www.deepseek.com) · [火山引擎豆包语音](https://www.volcengine.com/product/tts) · [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) · [Silero VAD](https://github.com/snakers4/silero-vad) · [UxPlay](https://github.com/FDH2/UxPlay) · [Open-Meteo](https://open-meteo.com) · [wttr.in](https://wttr.in) · [Falkon](https://www.falkon.org) · [ddcutil](https://www.ddcutil.com)

## 📜 License

[MIT](LICENSE) © 2026 Shizhan Qiao（爱学习的乔同学）
