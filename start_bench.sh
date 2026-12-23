#!/usr/bin/env bash
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$DIR/logs"

if [[ "${1:-}" == "--daemon" ]]; then
    nohup /usr/bin/env -u PYTHONHOME /usr/bin/python3 "$DIR/server.py" --host 0.0.0.0 --port 8688 >"$DIR/logs/server.log" 2>&1 &
    echo $! >"$DIR/logs/server.pid"
    echo "Jetson 协议性能测试台已在后台启动: http://127.0.0.1:8688"
else
    exec /usr/bin/env -u PYTHONHOME /usr/bin/python3 "$DIR/server.py" --host 0.0.0.0 --port 8688
fi
