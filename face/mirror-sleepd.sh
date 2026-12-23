#!/bin/bash
# 休眠管理守护：崩了自动拉起
export DISPLAY=${DISPLAY:-:0}
pkill -f "python3 .*mirror_sleepd.py" ; sleep 1
while true; do
  python3 ~/mirror/face/mirror_sleepd.py >> /tmp/mirror-sleepd.out 2>&1
  sleep 3
done
