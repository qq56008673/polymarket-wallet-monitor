#!/bin/bash
cd "$(dirname "$0")"
set -a
if [ -f .env.runtime ]; then
  # shellcheck disable=SC1091
  source .env.runtime
fi
set +a
mkdir -p data
while true; do
  [ -f MONITOR_STOP ] && exit 0
  python3 monitor.py --config config.json --paper >> data/monitor.log 2>&1
  code=$?
  echo "[$(TZ=Asia/Shanghai date '+%Y/%m/%d %H:%M:%S')] 守护脚本：monitor.py --paper 退出(码 $code)，5 秒后重启" >> data/monitor.log
  sleep 5
done
