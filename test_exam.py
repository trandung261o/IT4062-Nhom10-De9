#!/usr/bin/env python3
"""
test_exam.py - Kiểm thử tự động server EXAM/1 (đề 9).

Cách chạy:
    python3 test_exam.py --run ./server          # tự chạy server trên port trống
    python3 test_exam.py --run ./server --load 200 --full
    python3 test_exam.py 5600                    # server đang chạy sẵn ở port 5600
                                                 # (thư mục đề phải có e1.txt mẫu)

--full  : chạy thêm kịch bản hết giờ (~12 s), vào lại sau khi hết giờ (~12 s),
          phát hiện client im lặng 30 s (~35 s) và MAX_CLIENTS (cần ulimit -n >= 1200).
Mỗi kịch bản in một dòng: mã, mô tả, PASS / FAIL / SKIP.
"""
import argparse
import itertools
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

HELLO, LIST, CREATE, JOIN, START, ANSWER, SUBMIT, TIME, QUIT, RESUME = range(1, 11)
OK, ERR, ROOMS, PAPER, EVENT, ANS_ACK, RESULT, TIME_LEFT, ANSWERS = range(0x81, 0x8A)
IDLE_TIMEOUT_SEC = 30          # SO_RCVTIMEO của server (proto.h)
MAX_PAYLOAD = 65536
E1_KEY = "BCBCCBCBBC"          # đáp án đúng của exams/e1.txt
E1_COUNT = len(E1_KEY)
TIMEOUT = 5.0

HOST = "127.0.0.1"
PORT = 0
SERVER_PROC = None
SERVER_LOG = []
RESULTS = []
NAME_SEQ = itertools.count(1)      # tên duy nhất cho client phụ


# ---------------------------------------------------------------- tiện ích
def frame(mtype, payload=b""):
    if isinstance(payload, str):
        payload = payload.encode()
    return struct.pack("!IB", len(payload), mtype) + payload


class Conn:
    def __init__(self):
        self.sock = socket.create_connection((HOST, PORT), timeout=TIMEOUT)

    def send(self, mtype, payload=b""):
        self.sock.sendall(frame(mtype, payload))

    def raw(self, data):
        self.sock.sendall(data)

    def _recv_exact(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise EOFError("closed")
            buf += chunk
        return buf

    def recv(self, timeout=TIMEOUT):
        self.sock.settimeout(timeout)
        length, mtype = struct.unpack("!IB", self._recv_exact(5))
        payload = self._recv_exact(length) if length else b""
        return mtype, payload.decode("utf-8", "replace")

    def expect(self, mtype, payload=None, prefix=None, timeout=TIMEOUT):
        t, p = self.recv(timeout)
        if t != mtype:
            raise AssertionError(f"expected type 0x{mtype:02x}, got 0x{t:02x} '{p}'")
        if payload is not None and p != payload:
            raise AssertionError(f"expected '{payload}', got '{p}'")
        if prefix is not None and not p.startswith(prefix):
            raise AssertionError(f"expected prefix '{prefix}', got '{p}'")
        return p

    def expect_skip_events(self, mtype, payload=None, timeout=TIMEOUT):
        """Như expect nhưng bỏ qua EVENT xen giữa. Dùng ở kịch bản nhiều người:
        EVENT JOINED do luồng của người vào sau gửi có thể tới sau PAPER."""
        while True:
            t, p = self.recv(timeout)
            if t != EVENT:
                break
        if t != mtype or (payload is not None and p != payload):
            raise AssertionError(f"expected 0x{mtype:02x} '{payload}', got 0x{t:02x} '{p}'")
        return p

    def is_closed(self, timeout=TIMEOUT):
        self.sock.settimeout(timeout)
        try:
            return self.sock.recv(1) == b""
        except (ConnectionResetError, BrokenPipeError):
            return True
        except socket.timeout:
            return False

    def close(self):
        self.sock.close()

    def abort(self):
        """Ngắt đột ngột bằng RST (giống client bị kill / rớt mạng)."""
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        self.sock.close()


def login(name):
    c = Conn()
    c.send(HELLO, name)
    c.expect(OK, "WELCOME")
    return c


def room_ids():
    c = login(f"lister{next(NAME_SEQ)}")
    c.send(LIST)
    p = c.expect(ROOMS)
    c.send(QUIT)
    c.close()
    return [line.split()[0] for line in p.split("\n") if line]


def wait_log(text, timeout=5.0, count=1, also=""):
    """Chờ tới khi log server có ít nhất count dòng chứa text (và chứa also)
    (chỉ khi --run; nối vào server có sẵn thì chỉ chờ 0,5 s)."""
    if SERVER_PROC is None:
        time.sleep(0.5)
        return True
    deadline = time.time() + timeout
    while time.time() < deadline:
        if sum(text in l and also in l for l in SERVER_LOG) >= count:
            return True
        time.sleep(0.05)
    return False


def start_exam(owner_name, room, seconds, members=()):
    """Tạo phòng EXAM, cho members vào, bắt đầu; trả về (rid, owner, [member])."""
    a = login(owner_name)
    a.send(CREATE, f"EXAM e1 {seconds} {room}")
    rid = a.expect(OK)
    conns = []
    for name in members:
        c = login(name)
        c.send(JOIN, rid)
        c.expect(OK, rid)
        c.expect(EVENT, f"JOINED {owner_name}")
        for prev in conns:
            c.expect(EVENT, f"JOINED {prev[0]}")
        for _, other in [(owner_name, a)] + conns:
            other.expect(EVENT, f"JOINED {name}")
        conns.append((name, c))
    a.send(START)
    a.expect(OK, "STARTED")
    a.expect(PAPER)
    for _, c in conns:
        c.expect(PAPER)
    return rid, a, [c for _, c in conns]


def check(code, desc, fn):
    try:
        fn()
        status = "PASS"
        detail = ""
    except SkipTest as e:
        status, detail = "SKIP", str(e)
    except Exception as e:  # noqa: BLE001 - in mọi lỗi kiểm thử
        status, detail = "FAIL", f"{type(e).__name__}: {e}"
    RESULTS.append(status)
    print(f"{code:5} {desc:62} {status} {detail}", flush=True)


class SkipTest(Exception):
    pass


def server_alive():
    c = login(f"alive{next(NAME_SEQ)}")
    c.send(QUIT)
    c.expect(OK, "BYE")
    c.close()


def fd_count():
    if SERVER_PROC is None:
        return None
    return len(os.listdir(f"/proc/{SERVER_PROC.pid}/fd"))


def fd_count_settled(limit=None, timeout=5.0):
    """Đếm fd của server sau khi các kết nối vừa đóng đã được server dọn xong.
    Máy chậm (máy ảo ít CPU) cần thêm thời gian để mọi luồng client chạy hết
    chuỗi dọn dẹp, nên đếm lặp lại: tới khi <= limit (nếu có), hoặc tới khi
    số fd đứng yên 0,5 s, tối đa timeout giây."""
    if SERVER_PROC is None:
        return None
    deadline = time.time() + timeout
    last, stable_since = fd_count(), time.time()
    while time.time() < deadline:
        if limit is not None and last <= limit:
            return last
        if limit is None and time.time() - stable_since >= 0.5:
            return last
        time.sleep(0.1)
        now = fd_count()
        if now != last:
            last, stable_since = now, time.time()
    return last


# ---------------------------------------------------------------- kịch bản
def t_hello():
    c = login("an")
    c.send(QUIT)
    c.expect(OK, "BYE")
    assert c.is_closed()


def t_hello_dup():
    a = login("dup")
    b = Conn()
    b.send(HELLO, "dup")
    b.expect(ERR, prefix="200 ")
    a.close()
    b.close()


def t_hello_invalid():
    c = Conn()
    for bad in ["a b", "x" * 17, "", "tên"]:
        c.send(HELLO, bad.encode("utf-8"))
        t, p = c.recv()
        assert t == ERR and p[:3] in ("200", "100"), (bad, p)
    c.send(HELLO, "ok_name1")
    c.expect(OK, "WELCOME")
    c.close()


def t_state():
    c = Conn()
    c.send(LIST)
    c.expect(ERR, prefix="103 ")
    c.send(HELLO, "st1")
    c.expect(OK, "WELCOME")
    c.send(HELLO, "st2")
    c.expect(ERR, prefix="103 ")
    c.send(SUBMIT)
    c.expect(ERR, prefix="103 ")
    c.close()


def t_unknown_type():
    c = login("unk")
    c.send(0x7F, "abc")
    c.expect(ERR, prefix="101 ")
    c.send(LIST)
    c.expect(ROOMS)
    c.close()


def t_control_byte():
    c = login("ctl")
    c.send(JOIN, b"1\x00")
    c.expect(ERR, prefix="100 ")
    c.send(LIST, "x")
    c.expect(ERR, prefix="100 ")
    c.close()


def t_too_big():
    c = login("big")
    c.raw(struct.pack("!IB", MAX_PAYLOAD + 1, LIST))
    c.expect(ERR, prefix="102 ")
    assert c.is_closed(), "server did not close"
    server_alive()


def t_too_big_huge():
    c = Conn()
    c.raw(b"\xff\xff\xff\xff\x01")
    c.expect(ERR, prefix="102 ")
    assert c.is_closed()
    server_alive()


def t_fragmented():
    c = Conn()
    for b in frame(HELLO, "frag"):
        c.raw(bytes([b]))
        time.sleep(0.01)
    c.expect(OK, "WELCOME")
    c.close()


def t_coalesced():
    c = Conn()
    c.raw(frame(HELLO, "coal") + frame(LIST) + frame(0x55) + frame(TIME))
    c.expect(OK, "WELCOME")
    c.expect(ROOMS)
    c.expect(ERR, prefix="101 ")
    c.expect(ERR, prefix="103 ")
    c.close()


def t_mid_frame_close():
    for data in [b"\x00\x00", frame(HELLO, "midname")[:7], struct.pack("!IB", 1000, HELLO) + b"x" * 500]:
        c = Conn()
        c.raw(data)
        c.close()
    time.sleep(0.2)
    server_alive()


def t_create_errors():
    c = login("cre")
    cases = [
        ("EXAM e1 60", "100"),               # thiếu trường
        ("EXAM e1 abc r1", "100"),           # số không phải số
        ("EXAM  e1 60 r1", "100"),           # trường rỗng
        ("TEST e1 60 r1", "205"),            # mode sai
        ("EXAM e1 5 r1", "205"),             # < 10 s
        ("PRACTICE e1 30 r1", "205"),        # PRACTICE phải 0
        ("EXAM ../e1 60 r1", "205"),         # chặn path traversal
        ("EXAM e1 60 bad-name", "205"),      # tên phòng sai
        ("EXAM nope 60 r1", "204"),          # không có đề
    ]
    if SERVER_PROC is not None:
        cases.append(("EXAM bad 60 r1", "204"))  # file đề sai định dạng
    for payload, code in cases:
        c.send(CREATE, payload)
        c.expect(ERR, prefix=code + " ")
    c.close()


def t_join_errors():
    c = login("joe")
    c.send(JOIN, "999999")
    c.expect(ERR, prefix="201 ")
    c.send(JOIN, "abc")
    c.expect(ERR, prefix="100 ")
    c.close()


def t_exam_flow():
    an = login("an1")
    an.send(CREATE, "EXAM e1 60 phong1")
    rid = an.expect(OK)
    binh = login("binh1")
    binh.send(JOIN, rid)
    binh.expect(OK, rid)
    binh.expect(EVENT, "JOINED an1")         # danh sách người đã ở trong phòng
    an.expect(EVENT, "JOINED binh1")

    binh.send(ANSWER, "1 B")
    binh.expect(ERR, prefix="103 ")          # WAITING
    binh.send(TIME)
    binh.expect(ERR, prefix="103 ")
    binh.send(START)
    binh.expect(ERR, prefix="203 ")          # không phải chủ phòng

    an.send(START)
    an.expect(OK, "STARTED")
    for c in (an, binh):
        p = c.expect(PAPER)
        lines = p.split("\n")
        assert lines[0] == f"e1 {E1_COUNT} 60", lines[0]
        assert len(lines) == E1_COUNT + 1
        assert lines[1].startswith("1|") and lines[1].count("|") == 5
    an.send(START)
    an.expect(ERR, prefix="103 ")

    late = login("late1")
    late.send(JOIN, rid)
    late.expect(ERR, prefix="202 ")

    binh.send(ANSWER, "1 C")
    binh.expect(ANS_ACK, "SAVED 1")
    binh.send(ANSWER, "1 B")                 # ghi đè
    binh.expect(ANS_ACK, "SAVED 1")
    binh.send(ANSWER, "2 C")
    binh.expect(ANS_ACK, "SAVED 2")
    binh.send(ANSWER, "99 B")
    binh.expect(ERR, prefix="206 ")
    binh.send(ANSWER, "0 B")
    binh.expect(ERR, prefix="206 ")
    binh.send(ANSWER, "3 E")
    binh.expect(ERR, prefix="206 ")
    binh.send(ANSWER, "3 b")
    binh.expect(ERR, prefix="206 ")
    binh.send(ANSWER, "3")
    binh.expect(ERR, prefix="100 ")
    binh.send(TIME)
    secs = int(binh.expect(TIME_LEFT))
    assert 55 <= secs <= 60, secs

    binh.send(SUBMIT)
    binh.expect(RESULT, f"2 {E1_COUNT} SUBMITTED")
    binh.send(ANSWER, "1 B")
    binh.expect(ERR, prefix="103 ")          # đã về LOBBY
    binh.send(LIST)
    assert rid in binh.expect(ROOMS)

    an.send(SUBMIT)
    an.expect(RESULT, f"0 {E1_COUNT} SUBMITTED")
    time.sleep(0.2)
    assert rid not in room_ids(), "room not removed after all graded"
    for c in (an, binh, late):
        c.close()


def t_disconnect_resume():
    rid, a, (b,) = start_exam("dra", "drroom", 600, ["drb"])
    b.send(ANSWER, "1 B")
    b.expect(ANS_ACK, "SAVED 1")
    b.send(ANSWER, "3 A")
    b.expect(ANS_ACK, "SAVED 3")
    b.abort()                                # RST: rớt mạng giữa giờ thi
    assert wait_log("drb offline, answers kept"), "no offline log"
    a.send(SUBMIT)
    a.expect(RESULT, f"0 {E1_COUNT} SUBMITTED")
    time.sleep(0.2)
    assert rid in room_ids(), "room must stay open while drb is offline"

    x = Conn()
    x.send(HELLO, "drb")                     # tên đang được giữ chỗ cho drb
    x.expect(ERR, prefix="200 ")
    x.send(RESUME, f"{rid} drb")             # vẫn CONNECTED: RESUME được
    x.expect(OK, "RESUMED")
    head = x.expect(PAPER).split("\n")[0].split()
    assert head[:2] == ["e1", str(E1_COUNT)] and 590 <= int(head[2]) <= 600, head
    x.expect(ANSWERS, "1 B\n3 A")           # đáp án đã lưu còn nguyên
    x.send(TIME)
    assert 590 <= int(x.expect(TIME_LEFT)) <= 600
    x.send(ANSWER, "2 C")
    x.expect(ANS_ACK, "SAVED 2")
    x.send(SUBMIT)                           # 1 B đúng, 2 C đúng, 3 A sai
    x.expect(RESULT, f"2 {E1_COUNT} SUBMITTED")
    time.sleep(0.2)
    assert rid not in room_ids(), "room should finish when all graded"
    a.close()
    x.close()


def t_owner_leaves():
    a = login("owa")
    a.send(CREATE, "EXAM e1 60 owroom")
    rid = a.expect(OK)
    b = login("owb")
    b.send(JOIN, rid)
    b.expect(OK, rid)
    b.expect(EVENT, "JOINED owa")
    a.expect(EVENT, "JOINED owb")
    c = login("owc")
    c.send(JOIN, rid)
    c.expect(OK, rid)
    c.expect(EVENT, "JOINED owa")            # theo thứ tự vào phòng
    c.expect(EVENT, "JOINED owb")
    a.expect(EVENT, "JOINED owc")
    b.expect(EVENT, "JOINED owc")
    a.close()
    for x in (b, c):
        x.expect(EVENT, "LEFT owa")
        x.expect(EVENT, "OWNER owb")         # người vào sớm nhất lên thay
    c.send(START)
    c.expect(ERR, prefix="203 ")
    b.send(START)                            # b vào sớm nhất -> chủ phòng mới
    b.expect(OK, "STARTED")
    b.expect(PAPER)
    c.expect(PAPER)
    b.send(QUIT)
    b.expect(OK, "BYE")
    c.send(QUIT)
    c.expect(OK, "BYE")
    time.sleep(0.2)
    assert rid not in room_ids()


def t_practice():
    p = login("pra")
    p.send(CREATE, "PRACTICE e1 0 luyen1")
    rid = p.expect(OK)
    paper = p.expect(PAPER)
    assert paper.split("\n")[0] == f"e1 {E1_COUNT} 0"
    p.send(ANSWER, "1 C")
    p.expect(ANS_ACK, "WRONG 1 B")
    p.send(ANSWER, "1 B")
    p.expect(ANS_ACK, "CORRECT 1")
    p.send(TIME)
    p.expect(TIME_LEFT, "0")
    p.send(START)
    p.expect(ERR, prefix="103 ")
    q = login("prb")
    q.send(JOIN, rid)
    q.expect(OK, rid)
    q.expect(PAPER)
    q.expect(EVENT, "JOINED pra")
    p.expect(EVENT, "JOINED prb")
    p.send(SUBMIT)
    p.expect(RESULT, f"1 {E1_COUNT} SUBMITTED")
    q.expect(EVENT, "LEFT pra")
    assert rid in room_ids()
    q.close()
    time.sleep(0.2)
    assert rid not in room_ids(), "empty practice room not removed"
    p.close()


def t_timeout():
    rid, a, (b,) = start_exam("toa", "toroom", 10, ["tob"])
    a.send(ANSWER, "1 B")
    a.expect(ANS_ACK, "SAVED 1")
    b.send(SUBMIT)
    b.expect(RESULT, f"0 {E1_COUNT} SUBMITTED")
    t0 = time.time()
    a.expect(RESULT, f"1 {E1_COUNT} TIMEOUT", timeout=15)   # a im lặng
    waited = time.time() - t0
    assert 8 <= waited <= 12, f"waited {waited:.1f}s"
    a.send(ANSWER, "2 B")
    a.expect(ERR, prefix="103 ")
    time.sleep(0.2)
    assert rid not in room_ids()
    a.close()
    b.close()


def t_quit_in_room():
    a = login("qa")
    a.send(CREATE, "EXAM e1 60 qroom")
    rid = a.expect(OK)
    a.send(QUIT)
    a.expect(OK, "BYE")
    assert a.is_closed()
    time.sleep(0.2)
    assert rid not in room_ids()


def t_load(n):
    def worker(i, c, out):
        try:
            while True:                      # bỏ qua EVENT JOINED của người vào sau
                t, p = c.recv(timeout=20)
                if t == PAPER:
                    break
                assert t == EVENT, (t, p)
            for q in range(1, E1_COUNT + 1):
                c.send(ANSWER, f"{q} {E1_KEY[q - 1] if i % 2 == 0 else 'A'}")
                c.expect_skip_events(ANS_ACK, f"SAVED {q}", timeout=20)
            c.send(SUBMIT)
            out[i] = c.expect_skip_events(RESULT, timeout=20)
        except Exception as e:  # noqa: BLE001
            out[i] = f"error {e}"

    before = fd_count_settled()
    owner = login("ld0")
    owner.send(CREATE, "EXAM e1 600 load")
    rid = owner.expect(OK)
    clients = []
    for i in range(1, n):
        c = login(f"ld{i}")
        c.send(JOIN, rid)
        c.expect(OK, rid)
        clients.append(c)
    # chủ phòng nhận n-1 EVENT JOINED
    for _ in range(n - 1):
        owner.expect(EVENT, prefix="JOINED ")
    t0 = time.time()
    owner.send(START)
    owner.expect(OK, "STARTED")
    everyone = [owner] + clients
    out = [None] * n
    threads = [threading.Thread(target=worker, args=(i, c, out)) for i, c in enumerate(everyone)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed = time.time() - t0
    bad = [r for r in out if r is None or r.startswith("error")]
    assert not bad, f"{len(bad)} client(s) failed: {bad[:3]}"
    for i, r in enumerate(out):
        # chỉ số chẵn trả lời đúng hết; lẻ chọn toàn 'A' (e1 không có đáp án A)
        want = f"{E1_COUNT if i % 2 == 0 else 0} {E1_COUNT} SUBMITTED"
        assert r == want, (i, r)
    for c in everyone:
        c.close()
    time.sleep(0.5)
    assert rid not in room_ids()
    after = fd_count_settled(limit=before)
    if before is not None:
        assert after <= before, f"fd leak: before {before}, after {after}"
    print(f"      load: {n} clients, PAPER+10 ANSWER+SUBMIT in {elapsed:.2f}s, "
          f"server fds before/after = {before}/{after}", flush=True)


def t_max_clients():
    import resource
    soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft < 1200:
        raise SkipTest(f"ulimit -n = {soft} < 1200")
    conns = []
    try:
        for _ in range(512):
            conns.append(Conn())
        time.sleep(0.3)
        extra = Conn()
        extra.expect(ERR, prefix="104 ")
        assert extra.is_closed()
        extra.close()
    finally:
        for c in conns:
            c.close()
    time.sleep(0.5)
    server_alive()


def t_resume_errors():
    c = Conn()
    c.send(RESUME, "abc rex")
    c.expect(ERR, prefix="100 ")
    c.send(RESUME, "1")
    c.expect(ERR, prefix="100 ")
    c.send(RESUME, "1 bad-name")
    c.expect(ERR, prefix="200 ")
    c.send(RESUME, "999999 ghost")
    c.expect(ERR, prefix="208 ")             # không có phòng

    rid, a, (b,) = start_exam("rea", "reroom", 600, ["reb"])
    c.send(RESUME, f"{rid} reb")             # reb đang online: không được cướp chỗ
    c.expect(ERR, prefix="208 ")
    c.send(RESUME, f"{rid} nobody")          # không có tên trong phòng
    c.expect(ERR, prefix="208 ")

    w = login("rew")                         # phòng WAITING: rời là rời hẳn
    w.send(CREATE, "EXAM e1 60 rewait")
    rid_w = w.expect(OK)
    w2 = login("rew2")
    w2.send(JOIN, rid_w)
    w2.expect(OK, rid_w)
    w2.abort()
    w.expect(EVENT, "JOINED rew2")
    w.expect(EVENT, "LEFT rew2")
    c.send(RESUME, f"{rid_w} rew2")
    c.expect(ERR, prefix="208 ")

    p = login("rep")                         # phòng PRACTICE: không giữ chỗ
    p.send(CREATE, "PRACTICE e1 0 repr")
    rid_p = p.expect(OK)
    p.expect(PAPER)
    p.abort()
    time.sleep(0.2)
    c.send(RESUME, f"{rid_p} rep")
    c.expect(ERR, prefix="208 ")

    c.send(HELLO, "rec_ok")                  # RESUME hỏng: vẫn CONNECTED, chưa có tên
    c.expect(OK, "WELCOME")
    c.send(RESUME, f"{rid} reb")             # đã HELLO thì không RESUME nữa
    c.expect(ERR, prefix="103 ")
    for x in (a, b, w):
        x.send(QUIT)
        x.expect(OK, "BYE")
    c.close()


def t_quit_running():
    rid, a, (b,) = start_exam("qra", "qrroom", 600, ["qrb"])
    b.send(ANSWER, "1 B")
    b.expect(ANS_ACK, "SAVED 1")
    b.send(QUIT)                             # chủ động thoát: chấm luôn
    b.expect(OK, "BYE")
    assert wait_log("qrb quit, graded 1/10"), "no quit-graded log"
    c = Conn()
    c.send(RESUME, f"{rid} qrb")
    c.expect(ERR, prefix="208 ")
    c.send(HELLO, "qrb")                     # tên không còn bị giữ chỗ
    c.expect(OK, "WELCOME")
    a.send(SUBMIT)
    a.expect(RESULT, f"0 {E1_COUNT} SUBMITTED")
    time.sleep(0.2)
    assert rid not in room_ids()
    a.close()
    c.close()


def t_resume_after_timeout():
    rid, a, (b,) = start_exam("rta", "rtroom", 10, ["rtb"])
    b.send(ANSWER, "1 B")
    b.expect(ANS_ACK, "SAVED 1")
    b.abort()
    a.expect(RESULT, f"0 {E1_COUNT} TIMEOUT", timeout=15)
    assert wait_log(f"[room {rid}] time is up, 1 result(s) sent, 1 kept for offline")
    time.sleep(0.2)
    assert rid not in room_ids(), "room is removed at time-up as before"
    c = Conn()
    c.send(RESUME, f"{rid} rtb")             # quay lại sau khi đã bị thu bài
    c.expect(RESULT, f"1 {E1_COUNT} TIMEOUT")
    c.send(LIST)                             # đã về LOBBY
    c.expect(ROOMS)
    d = Conn()
    d.send(RESUME, f"{rid} rtb")             # kết quả chỉ được nhận một lần
    d.expect(ERR, prefix="208 ")
    for x in (a, c, d):
        x.close()


def t_idle_detect():
    rid, a, (b,) = start_exam("ida", "idroom", 300, ["idb"])
    a.send(SUBMIT)                           # a về sảnh: im lặng ở sảnh không sao
    a.expect(RESULT, f"0 {E1_COUNT} SUBMITTED")
    b.send(ANSWER, "1 B")
    b.expect(ANS_ACK, "SAVED 1")
    t0 = time.time()                         # b im lặng, không đóng socket (máy treo)
    assert wait_log("silent 30 s during exam", timeout=IDLE_TIMEOUT_SEC + 8), "not detected"
    waited = time.time() - t0
    assert IDLE_TIMEOUT_SEC - 1 <= waited <= IDLE_TIMEOUT_SEC + 5, f"{waited:.1f}s"
    assert b.is_closed(), "server should close the silent connection"
    assert wait_log("idb offline, answers kept")
    a.send(LIST)                             # a im lặng > 30 s ở sảnh vẫn còn kết nối
    a.expect(ROOMS)
    x = Conn()
    x.send(RESUME, f"{rid} idb")
    x.expect(OK, "RESUMED")
    x.expect(PAPER)
    x.expect(ANSWERS, "1 B")
    x.send(SUBMIT)
    x.expect(RESULT, f"1 {E1_COUNT} SUBMITTED")
    print(f"      idle: phát hiện sau {waited:.1f}s im lặng", flush=True)
    for c in (a, b, x):
        c.close()


def t_resume_many(n):
    """n thí sinh cùng rớt mạng rồi cùng vào lại một lúc."""
    before = fd_count_settled()
    owner = login("rm0")
    owner.send(CREATE, "EXAM e1 600 rmroom")
    rid = owner.expect(OK)
    members = []
    for i in range(1, n + 1):
        c = login(f"rm{i}")
        c.send(JOIN, rid)
        c.expect(OK, rid)
        members.append(c)
    for _ in range(n):
        owner.expect(EVENT, prefix="JOINED ")
    owner.send(START)
    owner.expect(OK, "STARTED")
    owner.expect_skip_events(PAPER)

    def plan(i):                             # đáp án riêng của từng người
        return {q: "ABCD"[(i + q) % 4] for q in range(1, 4)}

    def first_half(i, c, out):
        try:
            while c.recv(timeout=20)[0] != PAPER:
                pass                         # bỏ qua EVENT JOINED
            for q, ch in plan(i).items():
                c.send(ANSWER, f"{q} {ch}")
                c.expect_skip_events(ANS_ACK, f"SAVED {q}", timeout=20)
            c.abort()
            out[i] = "ok"
        except Exception as e:  # noqa: BLE001
            out[i] = f"error {e}"

    def second_half(i, out):
        try:
            x = Conn()
            x.send(RESUME, f"{rid} rm{i}")
            x.expect(OK, "RESUMED")
            x.expect(PAPER)
            want = "\n".join(f"{q} {ch}" for q, ch in plan(i).items())
            x.expect(ANSWERS, want)
            x.send(ANSWER, f"4 {E1_KEY[3]}")
            x.expect(ANS_ACK, "SAVED 4")
            x.send(SUBMIT)
            score = 1 + sum(E1_KEY[q - 1] == ch for q, ch in plan(i).items())
            x.expect(RESULT, f"{score} {E1_COUNT} SUBMITTED")
            x.close()
            out[i] = "ok"
        except Exception as e:  # noqa: BLE001
            out[i] = f"error {e}"

    for phase in (first_half, None, second_half):
        if phase is None:
            assert wait_log(f"[room {rid}] rm", also="offline, answers kept",
                            timeout=10, count=n), "not all offline"
            continue
        out = [None] * (n + 1)
        args = [(i, members[i - 1], out) if phase is first_half else (i, out) for i in range(1, n + 1)]
        threads = [threading.Thread(target=phase, args=a) for a in args]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        bad = [r for r in out[1:] if r != "ok"]
        assert not bad, f"{phase.__name__}: {len(bad)} failed: {bad[:3]}"
    owner.send(SUBMIT)
    owner.expect_skip_events(RESULT, f"0 {E1_COUNT} SUBMITTED")
    owner.close()
    time.sleep(0.3)
    assert rid not in room_ids()
    after = fd_count_settled(limit=before)
    if before is not None:
        assert after <= before, f"fd leak: before {before}, after {after}"


def t_server_alive_end():
    server_alive()
    if SERVER_PROC is not None:
        assert SERVER_PROC.poll() is None, "server died"


# ---------------------------------------------------------------- chạy
def start_server(path):
    global PORT, SERVER_PROC
    exam_dir = tempfile.mkdtemp(prefix="exams_")
    here = os.path.dirname(os.path.abspath(__file__))
    shutil.copy(os.path.join(here, "exams", "e1.txt"), exam_dir)
    with open(os.path.join(exam_dir, "bad.txt"), "w") as f:
        f.write("Q|thieu truong|A|B|C\n")
    s = socket.socket()
    s.bind((HOST, 0))
    PORT = s.getsockname()[1]
    s.close()
    SERVER_PROC = subprocess.Popen([path, str(PORT), exam_dir], stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True)

    def reader():
        for line in SERVER_PROC.stdout:
            SERVER_LOG.append(line.rstrip("\n"))
    threading.Thread(target=reader, daemon=True).start()
    for _ in range(50):
        if any(l.startswith("Server started") for l in SERVER_LOG):
            return exam_dir
        time.sleep(0.1)
    raise SystemExit("server did not start")


def main():
    global PORT
    ap = argparse.ArgumentParser()
    ap.add_argument("port", nargs="?", type=int)
    ap.add_argument("--run", metavar="SERVER")
    ap.add_argument("--load", type=int, default=200)
    ap.add_argument("--full", action="store_true")
    ap.add_argument("--log", action="store_true", help="in log server khi kết thúc")
    args = ap.parse_args()

    exam_dir = None
    if args.run:
        exam_dir = start_server(args.run)
    elif args.port:
        PORT = args.port
    else:
        ap.error("cần <port> hoặc --run ./server")

    check("K01", "HELLO hợp lệ -> OK WELCOME; QUIT -> OK BYE, đóng", t_hello)
    check("K02", "HELLO trùng tên -> ERR 200", t_hello_dup)
    check("K03", "HELLO tên sai (dấu cách, 17 ký tự, rỗng, UTF-8) -> ERR", t_hello_invalid)
    check("K04", "Lệnh sai trạng thái -> ERR 103, giữ kết nối", t_state)
    check("K05", "TYPE lạ -> ERR 101, luồng vẫn đồng bộ", t_unknown_type)
    check("K06", "Byte điều khiển / payload thừa -> ERR 100", t_control_byte)
    check("K07", "LEN = MAX_PAYLOAD+1 -> ERR 102 rồi đóng", t_too_big)
    check("K08", "LEN = 0xFFFFFFFF -> ERR 102 rồi đóng, không cấp phát", t_too_big_huge)
    check("K09", "Khung gửi từng byte cách 10 ms -> ghép đúng", t_fragmented)
    check("K10", "4 khung dính trong một send -> trả lời đủ, đúng thứ tự", t_coalesced)
    check("K11", "Client đóng giữa header / payload -> server vẫn phục vụ", t_mid_frame_close)
    check("K12", "CREATE sai tham số -> 100/204/205", t_create_errors)
    check("K13", "JOIN phòng không có -> 201, id sai cú pháp -> 100", t_join_errors)
    check("K14", "Phiên thi EXAM đầy đủ (SPEC 8.2)", t_exam_flow)
    check("K15", "Rớt mạng khi thi -> offline, giữ đáp án, RESUME làm tiếp", t_disconnect_resume)
    check("K16", "Chủ phòng thoát khi WAITING -> LEFT, chuyển chủ phòng", t_owner_leaves)
    check("K17", "Chế độ PRACTICE (SPEC 8.4)", t_practice)
    check("K18", "QUIT khi đang ở phòng WAITING -> phòng bị xóa", t_quit_in_room)
    if args.full:
        check("K19", "Hết giờ: thí sinh im lặng nhận RESULT TIMEOUT", t_timeout)
    else:
        check("K19", "Hết giờ (dùng --full)", lambda: (_ for _ in ()).throw(SkipTest("--full")))
    check("K20", f"Tải: {args.load} thí sinh một phòng, không rò fd", lambda: t_load(args.load))
    if args.full:
        check("K21", "Quá MAX_CLIENTS -> ERR 104 rồi đóng", t_max_clients)
    else:
        check("K21", "MAX_CLIENTS (dùng --full)", lambda: (_ for _ in ()).throw(SkipTest("--full")))
    check("K23", "RESUME sai: cú pháp, phòng, tên, người đang online, WAITING", t_resume_errors)
    check("K24", "QUIT khi đang thi -> chấm luôn, không RESUME được", t_quit_running)
    if args.full:
        check("K25", "Rớt mạng rồi hết giờ: RESUME nhận RESULT TIMEOUT", t_resume_after_timeout)
        check("K26", f"Im lặng {IDLE_TIMEOUT_SEC} s khi thi -> coi là rớt mạng", t_idle_detect)
    else:
        check("K25", "RESUME sau khi hết giờ (dùng --full)", lambda: (_ for _ in ()).throw(SkipTest("--full")))
        check("K26", "Phát hiện im lặng (dùng --full)", lambda: (_ for _ in ()).throw(SkipTest("--full")))
    check("K27", "50 thí sinh cùng rớt mạng rồi cùng RESUME", lambda: t_resume_many(50))
    check("K22", "Server còn sống sau mọi kịch bản (chạy cuối)", t_server_alive_end)

    failed = RESULTS.count("FAIL")
    print(f"\nPASS {RESULTS.count('PASS')}  FAIL {failed}  SKIP {RESULTS.count('SKIP')}")
    if SERVER_PROC is not None:
        time.sleep(0.5)                      # để luồng hẹn giờ vừa được đánh thức kịp thoát
        SERVER_PROC.terminate()
        SERVER_PROC.wait()
        shutil.rmtree(exam_dir, ignore_errors=True)
        if args.log:
            print("\n".join(SERVER_LOG))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
