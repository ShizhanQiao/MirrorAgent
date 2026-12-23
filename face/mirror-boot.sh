#!/bin/bash
# 随时重播 MirrorAgent 开机动画（播完约 6.5 秒自动切回小黄球）
TOKEN="boot $(date +%s%N)"
touch ~/mirror/face/poke
printf '%s\n' "$TOKEN" > ~/mirror/face/state
(
  sleep 7
  [ "$(cat ~/mirror/face/state 2>/dev/null)" = "$TOKEN" ] && printf 'idle\n' > ~/mirror/face/state
) >/dev/null 2>&1 &
