#!/usr/bin/env bash
# monitor.sh - Mỗi chu kỳ ghi một dòng CSV: số kết nối TCP phía server theo
# trạng thái (dùng ss), số file descriptor, số luồng và tổng thời gian CPU
# (mili giây, user + system) mà tiến trình server đã dùng. Cột cpu_ms gần như
# không tăng khi server đang chờ (kể cả khi có hàng trăm client kết nối) là
# bằng chứng không busy-wait.
#
#   ./monitor.sh <port> <pid server> [chu kỳ giây] > bang_chung/bc2_theo_doi.csv
#
# Dừng bằng Ctrl+C, hoặc tự dừng khi server thoát.
set -u

PORT=${1:?"usage: $0 <port> <pid> [period]"}
PID=${2:?"usage: $0 <port> <pid> [period]"}
PERIOD=${3:-1}

TICKS_PER_SEC=$(getconf CLK_TCK)

count_state() {     # count_state <trạng thái ss>
    ss -tn state "$1" "( sport = :$PORT )" | tail -n +2 | wc -l
}

echo "thoi_gian,established,close_wait,time_wait,listen,so_fd,so_luong,cpu_ms"
while kill -0 "$PID" 2>/dev/null; do
    est=$(count_state established)
    cw=$(count_state close-wait)
    tw=$(count_state time-wait)
    lst=$(ss -tln "( sport = :$PORT )" | tail -n +2 | wc -l)
    fds=$(ls "/proc/$PID/fd" 2>/dev/null | wc -l)
    threads=$(awk '/^Threads:/ {print $2}' "/proc/$PID/status" 2>/dev/null)
    # trường 14, 15 của /proc/PID/stat: utime, stime (đơn vị tick)
    cpu=$(awk -v hz="$TICKS_PER_SEC" '{print int(($14 + $15) * 1000 / hz)}' "/proc/$PID/stat" 2>/dev/null)
    echo "$(date +%H:%M:%S),$est,$cw,$tw,$lst,$fds,${threads:-0},${cpu:-0}"
    sleep "$PERIOD"
done
