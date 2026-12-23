#!/bin/bash
# 启动魔镜表情页：本地静态 HTTP 服务（127.0.0.1:8810）+ falkon 全屏 + 隐藏鼠标指针
# mirror_sleepd.py 检测到浏览器渲染进程崩溃时也会调用 ~/bin/mirror-face.sh 自动恢复
export DISPLAY=${DISPLAY:-:0}
FACE_DIR="$HOME/mirror/face"

# 1. 确保本地 HTTP 服务运行（给 face.html 轮询 state / caption.json 用）
if ! pgrep -f "http.server 8810" >/dev/null 2>&1; then
  nohup python3 -m http.server 8810 --bind 127.0.0.1 --directory "$FACE_DIR" >/tmp/mirror-http.log 2>&1 &
  sleep 0.5
fi

# 2. 隐藏鼠标指针（可选依赖 unclutter）
if command -v unclutter >/dev/null 2>&1 && ! pgrep -x unclutter >/dev/null 2>&1; then
  nohup unclutter -idle 0.5 -root >/dev/null 2>&1 &
fi

# 3. 重启 falkon 全屏打开表情页
pkill -x falkon 2>/dev/null || true
sleep 0.5
nohup falkon --fullscreen "http://127.0.0.1:8810/face.html" >/tmp/mirror-face.log 2>&1 &
