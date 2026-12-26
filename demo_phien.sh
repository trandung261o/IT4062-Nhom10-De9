#!/usr/bin/env bash
# demo_phien.sh - Phiên thi mẫu theo SPEC 8.2 bằng ./client thật, dùng khi bắt
# gói bằng tcpdump. Chạy trên server MỚI khởi động (phòng đầu tiên có id 1).
#
#   ./demo_phien.sh <port>     (mất khoảng 15 giây)
#
# an tạo phòng EXAM 10 giây, binh vào, an bắt đầu; binh trả lời câu 1,
# gửi một đáp án sai (99), nộp bài; an im lặng và bị thu bài khi hết giờ.
set -u
PORT=${1:?"usage: $0 <port>"}
HOST=127.0.0.1

{ printf 'hello an\ncreate EXAM e1 10 phong1\n'; sleep 2
  printf 'start\n'; sleep 13; } | ./client "$HOST" "$PORT" > demo_an.txt 2>&1 &
AN=$!
sleep 0.5
{ printf 'hello binh\njoin 1\n'; sleep 3
  printf 'answer 1 B\nanswer 99 B\ntime\nsubmit\n'; sleep 1; } | ./client "$HOST" "$PORT" > demo_binh.txt 2>&1 &
BINH=$!

wait "$AN" "$BINH"
echo "----- màn hình của an -----";   cat demo_an.txt
echo "----- màn hình của binh -----"; cat demo_binh.txt
rm -f demo_an.txt demo_binh.txt
