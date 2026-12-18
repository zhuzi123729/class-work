#!/usr/bin/env bash
# 一键停止：WebUI + Ryu + Mininet/OVS 清理
# 用法：
#   ./stop_all.sh
#   ./stop_all.sh --dry-run
set +e

if [ "${1:-}" = "--dry-run" ]; then
  echo "[dry-run] pkill -f '[w]ebui.py'"
  echo "[dry-run] pkill -f '[r]yu-manager --observe-links task7_bcast.py'"
  echo "[dry-run] sudo mn -c"
  exit 0
fi

echo "[1/3] 停止 WebUI ..."
pkill -f "[w]ebui.py" 2>/dev/null
sleep 1

echo "[2/3] 停止 Ryu ..."
pkill -f "[r]yu-manager --observe-links task7_bcast.py" 2>/dev/null
sleep 1

echo "[3/3] 清理 Mininet / OVS ..."
sudo mn -c

echo "完成。检查端口："
ss -ltn 2>/dev/null | grep -E ':8080|:6653|:8443' || echo "  8080/6653/8443 已释放"
