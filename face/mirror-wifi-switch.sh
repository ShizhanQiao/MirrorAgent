#!/bin/bash
# 把镜子的主网络从板载 2.4G 网卡（如 wlp3s0）切到 USB 双频网卡（如 RTL8811CU，wlx…）
# 用法：先填写下面的 WiFi 连接参数，再在镜子本地执行：
#   sudo nohup bash mirror-wifi-switch.sh &
# 策略：新网卡先连 5G → 不通就连 2.4G → 还不通就恢复旧网卡
set -u

LOG=/var/log/mirror-wifi-switch.log
exec >>"$LOG" 2>&1
echo "===== $(date) switch start ====="

# ===== 按自己的网络环境修改以下参数 =====
OLD="${OLD_CON_UUID:-YOUR_OLD_NM_CONNECTION_UUID}"   # 用 `nmcli con show` 查看板载网卡连接 UUID
OLD_IF="${OLD_IF:-wlp3s0}"
SSID_5G="${SSID_5G:-YourWiFi-5G}"
SSID_24G="${SSID_24G:-YourWiFi}"
STATIC_IP="${STATIC_IP:-192.168.1.160/24}"
GATEWAY="${GATEWAY:-192.168.1.1}"
DNS_SERVERS="${DNS_SERVERS:-192.168.1.1 223.5.5.5}"
# =========================================

NEWIF=$(ls /sys/class/net | grep '^wlx' | head -1)
[ -z "$NEWIF" ] && { echo "没找到 USB 网卡（wlx*），退出"; exit 1; }
PSK=$(nmcli -s -g 802-11-wireless-security.psk con show "$OLD")
[ -z "$PSK" ] && { echo "读不到旧连接的 WiFi 密码（请检查 OLD_CON_UUID），退出"; exit 1; }

ok() { for i in $(seq 1 20); do ping -c1 -W2 -I "$NEWIF" "$GATEWAY" >/dev/null 2>&1 && return 0; sleep 2; done; return 1; }

# 旧网卡：绑定到板载接口，不自动连（当备用，由看门狗在 USB 网卡消失时拉起）
nmcli con mod "$OLD" connection.interface-name "$OLD_IF" connection.autoconnect no
nmcli con down "$OLD"
sleep 2

nmcli con delete mirror-usb >/dev/null 2>&1
nmcli con add type wifi ifname "$NEWIF" con-name mirror-usb ssid "$SSID_5G" \
  wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$PSK" \
  ipv4.method manual ipv4.addresses "$STATIC_IP" ipv4.gateway "$GATEWAY" ipv4.dns "$DNS_SERVERS" \
  ipv6.method auto 802-11-wireless.powersave 2 \
  connection.autoconnect yes connection.autoconnect-retries 0 connection.auth-retries 10

USED=""
if nmcli con up mirror-usb && ok; then
  USED="5G"
else
  echo "5G 连不上（可能 5G 密码不同或无 5G），改连 2.4G"
  nmcli con mod mirror-usb 802-11-wireless.ssid "$SSID_24G"
  if nmcli con up mirror-usb && ok; then USED="2.4G"; fi
fi

if [ -z "$USED" ]; then
  echo "新网卡都连不上 → 恢复旧网卡"
  nmcli con delete mirror-usb
  nmcli con mod "$OLD" connection.interface-name "" connection.autoconnect yes
  nmcli con up "$OLD"
  exit 1
fi
echo "新网卡已连上 $USED"
nmcli -f IN-USE,SSID,BSSID,CHAN,SIGNAL,RATE dev wifi list ifname "$NEWIF" | grep -E "IN-USE|^\*"

# 看门狗：盯新网卡；新网卡拔掉/坏了就拉起旧网卡兜底
cat > /usr/local/bin/mirror-wifi-watchdog.sh <<EOF
#!/bin/bash
# 每分钟：ping 网关。连续失败逐级升级：1-2 次重连 → 3-4 次重启 NetworkManager → 5 次起重载网卡驱动
# USB 网卡不在了 → 启用板载网卡兜底；USB 网卡回来了 → 切回去
F=/run/mirror-wifi-fails
OLD="${OLD}"
OLD_IF="${OLD_IF}"
GATEWAY="${GATEWAY}"
NEWIF=\$(ls /sys/class/net | grep '^wlx' | head -1)
if [ -z "\$NEWIF" ]; then
  nmcli -t -f UUID con show --active | grep -q "\$OLD" || { logger -t mirror-wifi "USB 网卡不在，启用板载网卡兜底"; nmcli con mod "\$OLD" connection.interface-name "\$OLD_IF"; nmcli con up "\$OLD"; }
  exit 0
fi
if nmcli -t -f UUID con show --active | grep -q "\$OLD"; then
  logger -t mirror-wifi "USB 网卡回来了，切回 mirror-usb"; nmcli con down "\$OLD"; nmcli con up mirror-usb; exit 0
fi
if ping -c2 -W3 -I "\$NEWIF" "\$GATEWAY" >/dev/null 2>&1; then echo 0 > \$F; exit 0; fi
n=\$(( \$(cat \$F 2>/dev/null || echo 0) + 1 )); echo \$n > \$F
logger -t mirror-wifi "ping 网关失败 第 \$n 次"
if   [ \$n -le 2 ]; then nmcli con up mirror-usb
elif [ \$n -le 4 ]; then systemctl restart NetworkManager
else modprobe -r rtw88_8821cu; sleep 2; modprobe rtw88_8821cu; sleep 5; nmcli con up mirror-usb; echo 2 > \$F
fi
EOF
chmod +x /usr/local/bin/mirror-wifi-watchdog.sh
echo 0 > /run/mirror-wifi-fails
echo "看门狗已更新"
echo "===== $(date) switch done ====="
