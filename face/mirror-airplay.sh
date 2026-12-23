#!/bin/bash
# iPhone 屏幕镜像接收端（AirPlay，uxplay）。iPhone 控制中心 → 屏幕镜像 → 选「魔镜」
# -nh 名字后不加主机名；-fs 全屏；-p 固定端口 TCP 7000/7001/7100 UDP 6000/6001/7011（方便防火墙和休眠管理识别）
export DISPLAY=${DISPLAY:-:0}
exec >> /tmp/mirror-airplay.log 2>&1
pgrep -f "^/bin/bash /home/[^ ]*/bin/mirror-airplay.sh" | grep -vx $$ | xargs -r kill ; pkill -x uxplay ; sleep 1
while true; do
  if command -v uxplay >/dev/null; then
    echo "===== $(date) uxplay start ====="
    uxplay -n 魔镜 -nh -fs -p -s 720x1280@30 -fps 30 -avdec -vs xvimagesink ${UXPLAY_EXTRA}
  fi
  sleep 5
done
