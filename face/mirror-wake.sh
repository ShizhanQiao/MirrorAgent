#!/bin/bash
# 语音主程序（唤醒 + Agent + 定时任务）守护：崩了自动拉起
pgrep -f "^/bin/bash /home/[^ ]*/bin/mirror-wake.sh" | grep -vx $$ | xargs -r kill
pkill -f "[m]irror_wake.py"; pkill -f "[m]irror_voice.py"; sleep 1
while true; do
  ~/mirror/venv/bin/python ~/mirror/agent/mirror_voice.py >> /tmp/mirror-voice.out 2>&1
  sleep 3
done
