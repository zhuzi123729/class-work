#!/usr/bin/env bash
# 一键启动：Ryu + Mininet + HTTPS WebUI（三个 GNOME 终端标签页）
# 用法：
#   ./start_all.sh            # 启动
#   ./start_all.sh --dry-run  # 只打印将执行的命令，不启动
set -u

DIR="$(cd "$(dirname "$0")" && pwd)"
CODE="$DIR/code"
IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
[ -n "$IP" ] || IP="127.0.0.1"

RYU_ENV="BCAST_WEIGHT=${BCAST_WEIGHT:-unit}"
if [ "${BCAST_WEIGHT:-unit}" = "stats" ]; then
  RYU_ENV="$RYU_ENV BCAST_STATS_INTERVAL=${BCAST_STATS_INTERVAL:-3} BCAST_STATS_ALPHA=${BCAST_STATS_ALPHA:-0.35} BCAST_STATS_REF=${BCAST_STATS_REF:-0} BCAST_WEIGHT_MIN=${BCAST_WEIGHT_MIN:-1} BCAST_WEIGHT_MAX=${BCAST_WEIGHT_MAX:-10}"
fi
RYU_CMD="cd '$CODE'; $RYU_ENV ryu-manager --observe-links task7_bcast.py"
MN_CMD="cd '$CODE'; sudo mn --custom '$CODE/mytopo.py' --topo mytopo --controller=remote,ip=127.0.0.1,port=6653 --switch ovsk,protocols=OpenFlow13 --mac"
WEB_CMD="cd '$CODE'; python3 webui.py"

if [ "${1:-}" = "--dry-run" ]; then
  echo "[dry-run] Ryu:    $RYU_CMD"
  echo "[dry-run] Mininet: $MN_CMD"
  echo "[dry-run] WebUI:  $WEB_CMD"
  echo "[dry-run] HTTPS:  https://$IP:8443/"
  exit 0
fi

# 端口检查，避免和上一轮残留冲突
for port in 6653 8080 8443; do
  if ss -ltn 2>/dev/null | grep -q ":$port\$"; then
    echo "端口 $port 已被占用。先执行：./stop_all.sh"
    exit 1
  fi
done

if ! command -v gnome-terminal >/dev/null 2>&1; then
  echo "没有 gnome-terminal，无法自动开标签页。请手动开三个终端执行："
  echo "  1) $RYU_CMD"
  echo "  2) $MN_CMD"
  echo "  3) $WEB_CMD"
  echo "然后浏览器打开 https://$IP:8443/"
  exit 1
fi

# Mininet 会在自己的标签页里提示 sudo 密码。
# 这里不再提前 `sudo -v`，避免从桌面/非交互环境启动时脚本直接退出。

# 注意：每个 gnome-terminal 调用只能有一个 `-- COMMAND`。
# 不能把多个 `--tab ... -- bash -c ...` 串在同一个调用里，
# 否则第一个 `--` 之后的参数会全部传给第一个标签页的 bash，
# 结果只启动 Ryu，Mininet/WebUI 不会启动。
gnome-terminal --window --title="1-Ryu" -- \
  bash -c "$RYU_CMD; echo; echo '[Ryu 已退出，按回车关闭]'; read"
sleep 1
gnome-terminal --tab --title="2-Mininet" -- \
  bash -c "$MN_CMD; echo; echo '[Mininet 已退出，按回车关闭]'; read"
sleep 1
gnome-terminal --tab --title="3-WebUI" -- \
  bash -c "$WEB_CMD; echo; echo '[WebUI 已退出，按回车关闭]'; read"

echo "============================================================"
echo " 已打开三个标签页：1-Ryu / 2-Mininet / 3-WebUI"
echo " 在 2-Mininet 里先执行：px ping -c1 -W1 10.0.0.254"
echo " 浏览器打开：https://$IP:8443/"
echo " 网页输入：以 h1 为源建树"
echo "============================================================"
notify-send "SDN 广播实验" "HTTPS: https://$IP:8443/" 2>/dev/null || true
