#!/usr/bin/env python3
"""
loadtest.py - Sinh tải và kiểm tra độ bền server EXAM/1 (Đề 9).

Chạy song song cùng lúc:
  * nhiều phòng EXAM, mỗi phòng 20..100 thí sinh với vai trò trộn lẫn:
    nộp sớm, để hết giờ, ngắt đột ngột, gửi sai định dạng, gửi từng byte,
    gộp nhiều khung trong một lần gửi, cắt khung thành mảnh, ngắt giữa khung;
  * vài phòng PRACTICE;
  * các kịch bản độ bền độc lập R1..R9 (kiểu bài tuần 5 của thầy).
Sau đó kiểm tra: server còn sống, mọi phòng đã đóng, không còn kết nối
ESTABLISHED/CLOSE_WAIT phía server, số fd và số luồng của server trở về ban đầu.

Ví dụ:
    python3 loadtest.py 5600 --pid $(pgrep -x server) | tee bang_chung/bc3_loadtest.txt
    python3 loadtest.py 5600 --rooms 4 --min 20 --max 100 --seconds 15 --seed 7

Thoát với mã 0 nếu mọi kịch bản PASS, 1 nếu có FAIL.
"""
import argparse
import collections
import os
import random
import socket
import struct
import threading
import time

# ---------------------------------------------------------------- giao thức
HELLO, LIST, CREATE, JOIN, START, ANSWER, SUBMIT, TIME, QUIT = range(1, 10)
OK, ERR, ROOMS, PAPER, EVENT, ANS_ACK, RESULT, TIME_LEFT = range(0x81, 0x89)
MAX_PAYLOAD = 65536
MAX_CLIENTS = 512
HEARTBEAT_SEC = 10             # proto.h: đang thi phải gửi gì đó ít nhất mỗi 30 s
IO_TIMEOUT = 30.0
CHOICES = "ABCD"

HOST = "127.0.0.1"
PORT = 0
ARGS = None
KEY = ""                       # đáp án đúng của đề
RUN_ID = ""                    # tiền tố tên để chạy nhiều lần không trùng
_name_lock = threading.Lock()
_name_seq = 0
_conn_count = 0                # tổng số kết nối TCP script đã mở (đối chiếu với pcap)


def frame(mtype, payload=b""):
    if isinstance(payload, str):
        payload = payload.encode()
    return struct.pack("!IB", len(payload), mtype) + payload


def unique_name(prefix):
    global _name_seq
    with _name_lock:
        _name_seq += 1
        return f"{prefix}{RUN_ID}{_name_seq}"[:16]


class Closed(Exception):
    pass


class Conn:
    def __init__(self):
        global _conn_count
        self.sock = socket.create_connection((HOST, PORT), timeout=IO_TIMEOUT)
        self.events = []
        with _name_lock:
            _conn_count += 1

    def send(self, mtype, payload=b""):
        self.sock.sendall(frame(mtype, payload))

    def raw(self, data):
        self.sock.sendall(data)

    def _exact(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise Closed("server closed")
            buf += chunk
        return buf

    def recv(self, timeout=IO_TIMEOUT):
        self.sock.settimeout(timeout)
        length, mtype = struct.unpack("!IB", self._exact(5))
        if length > MAX_PAYLOAD:
            raise AssertionError(f"server LEN {length} > MAX_PAYLOAD")
        payload = self._exact(length) if length else b""
        return mtype, payload.decode("utf-8", "replace")

    def recv_skip_events(self, timeout=IO_TIMEOUT):
        """Nhận thông điệp kế tiếp, cất EVENT sang một bên."""
        deadline = time.time() + timeout
        while True:
            t, p = self.recv(max(0.1, deadline - time.time()))
            if t != EVENT:
                return t, p
            self.events.append(p)

    def expect(self, mtype, payload=None, prefix=None, timeout=IO_TIMEOUT):
        t, p = self.recv_skip_events(timeout)
        if t != mtype or (payload is not None and p != payload) or \
                (prefix is not None and not p.startswith(prefix)):
            want = payload if payload is not None else (prefix or "")
            raise AssertionError(f"expected 0x{mtype:02x} '{want}', got 0x{t:02x} '{p}'")
        return p

    def closed_by_server(self, timeout=5.0):
        self.sock.settimeout(timeout)
        try:
            return self.sock.recv(1) == b""
        except (ConnectionResetError, BrokenPipeError):
            return True
        except socket.timeout:
            return False

    def abort(self):
        """Ngắt đột ngột: SO_LINGER 0 làm close() gửi RST."""
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        except OSError:
            pass
        self.sock.close()

    def close(self):
        self.sock.close()


def login(prefix):
    c = Conn()
    c.send(HELLO, unique_name(prefix))
    c.expect(OK, "WELCOME")
    return c


def quit_cleanly(c):
    c.send(QUIT)
    c.expect(OK, "BYE")
    if not c.closed_by_server():
        raise AssertionError("server did not close after BYE")
    c.close()


# ---------------------------------------------------------------- thống kê
class Stats:
    def __init__(self):
        self.lock = threading.Lock()
        self.rows = collections.OrderedDict()   # code -> [desc, pass, fail, [errors], [notes]]

    def declare(self, code, desc):
        with self.lock:
            self.rows.setdefault(code, [desc, 0, 0, [], []])

    def ok(self, code, note=None):
        with self.lock:
            self.rows[code][1] += 1
            if note:
                self.rows[code][4].append(note)

    def fail(self, code, err):
        with self.lock:
            self.rows[code][2] += 1
            self.rows[code][3].append(err)

    def run(self, code, fn, *args):
        try:
            note = fn(*args)
            self.ok(code, note)
        except Exception as e:  # noqa: BLE001 - ghi mọi lỗi thành FAIL
            self.fail(code, f"{type(e).__name__}: {e}")

    def report(self):
        total_fail = 0
        print("\n" + "=" * 96)
        print(f"{'Mã':6}{'Kịch bản':58}{'Lần':>6}{'PASS':>7}{'FAIL':>7}  KẾT QUẢ")
        print("-" * 96)
        for code, (desc, p, f, errs, notes) in self.rows.items():
            total_fail += f
            verdict = "SKIP" if p + f == 0 else ("PASS" if f == 0 else "FAIL")
            print(f"{code:6}{desc[:57]:58}{p + f:>6}{p:>7}{f:>7}  {verdict}")
            for n in sorted(set(notes))[:3]:
                print(f"{'':12}- {n}")
            for e in errs[:3]:
                print(f"{'':12}! {e}")
        print("-" * 96)
        n_pass = sum(1 for r in self.rows.values() if r[2] == 0 and r[1] > 0)
        n_skip = sum(1 for r in self.rows.values() if r[1] + r[2] == 0)
        n_run = len(self.rows) - n_skip
        print(f"TỔNG: {n_pass}/{n_run} kịch bản PASS, {total_fail} lần FAIL, {n_skip} SKIP")
        return total_fail == 0 and n_pass == n_run


STATS = Stats()

# ---------------------------------------------------------------- vai trò thí sinh EXAM
ROLES = {
    "E1": ("NOP_SOM", "Thí sinh nộp sớm: điểm đúng, SUBMITTED"),
    "E2": ("HET_GIO", "Thí sinh im lặng: RESULT TIMEOUT đúng hạn, đúng điểm"),
    "E3": ("NGAT_DOT_NGOT", "Ngắt đột ngột (RST) giữa giờ thi"),
    "E4": ("SAI_DINH_DANG", "Gửi dữ liệu sai giữa giờ thi: đúng mã lỗi, điểm không đổi"),
    "E5": ("TUNG_BYTE", "Mọi khung ANSWER gửi từng byte"),
    "E6": ("GOP_KHUNG", "10 ANSWER + SUBMIT gộp trong một lần gửi"),
    "E7": ("CAT_NHO", "Chuỗi khung bị cắt thành mảnh ngẫu nhiên"),
    "E8": ("NGAT_GIUA_KHUNG", "Gửi nửa khung ANSWER rồi đóng"),
}
ROLE_CYCLE = ["E1", "E2", "E1", "E5", "E6", "E7", "E4", "E3", "E1", "E8", "E2"]


def random_answers(rng, n_questions):
    """Chọn ngẫu nhiên một tập câu và lựa chọn; trả dict q -> choice."""
    qs = rng.sample(range(1, n_questions + 1), rng.randint(1, n_questions))
    return {q: rng.choice(CHOICES) for q in qs}


def expected_score(answers):
    return sum(1 for q, ch in answers.items() if KEY[q - 1] == ch)


def wait_paper(c, seconds):
    p = c.expect(PAPER)
    t = time.time()
    head = p.split("\n")[0].split()
    if len(head) != 3 or head[0] != ARGS.exam or int(head[1]) != len(KEY) \
            or int(head[2]) != seconds:
        raise AssertionError(f"bad PAPER head '{p.splitlines()[0]}'")
    if len(p.split("\n")) != len(KEY) + 1:
        raise AssertionError("PAPER line count")
    return p, t


def answer_normally(c, answers):
    for q, ch in answers.items():
        c.send(ANSWER, f"{q} {ch}")
        c.expect(ANS_ACK, f"SAVED {q}")


def submit_and_check(c, answers):
    c.send(SUBMIT)
    c.expect(RESULT, f"{expected_score(answers)} {len(KEY)} SUBMITTED")


def answer_frames(answers):
    return b"".join(frame(ANSWER, f"{q} {ch}") for q, ch in answers.items())


def expect_acks(c, answers):
    for q in answers:
        c.expect(ANS_ACK, f"SAVED {q}")


def wait_result_with_heartbeat(c, want, seconds):
    """Chờ RESULT nhưng vẫn gửi TIME mỗi HEARTBEAT_SEC giây như client thật,
    để server không coi thí sinh im lặng (> 30 s) là rớt mạng."""
    end = time.time() + seconds + 15
    pending = 0                                  # TIME đã gửi, chưa có trả lời
    result = None
    while result is None:
        left = end - time.time()
        if left <= 0:
            raise AssertionError("no RESULT before deadline")
        try:
            t, p = c.recv_skip_events(min(HEARTBEAT_SEC, left))
        except socket.timeout:
            c.send(TIME)
            pending += 1
            continue
        if t == RESULT:
            result = p
        elif pending and (t == TIME_LEFT or (t == ERR and p[:3] in ("103", "207"))):
            pending -= 1
        else:
            raise AssertionError(f"unexpected 0x{t:02x} '{p}' while waiting RESULT")
    for _ in range(pending):                     # TIME gửi trước RESULT nhưng tới sau
        t, p = c.recv_skip_events()
        if not (t == TIME_LEFT or (t == ERR and p[:3] in ("103", "207"))):
            raise AssertionError(f"unexpected 0x{t:02x} '{p}' after RESULT")
    if result != want:
        raise AssertionError(f"expected RESULT '{want}', got '{result}'")


def role_body(code, c, rng, seconds, paper_info):
    """Hành vi của thí sinh sau khi đã ở trong phòng (trước PAPER)."""
    paper, t_paper = wait_paper(c, seconds)
    paper_info.append((t_paper, paper))
    answers = random_answers(rng, len(KEY))
    name = ROLES[code][0]

    if name == "NOP_SOM":
        answer_normally(c, answers)
        c.send(TIME)
        left = int(c.expect(TIME_LEFT))
        if not 0 < left <= seconds:
            raise AssertionError(f"TIME_LEFT {left}")
        time.sleep(rng.uniform(0, min(2.0, seconds / 4)))
        submit_and_check(c, answers)
        quit_cleanly(c)
    elif name == "HET_GIO":
        answer_normally(c, answers)
        wait_result_with_heartbeat(c, f"{expected_score(answers)} {len(KEY)} TIMEOUT", seconds)
        waited = time.time() - t_paper
        if not seconds - 1.5 <= waited <= seconds + 2.0 * ARGS.slow:
            raise AssertionError(f"TIMEOUT after {waited:.1f}s, expected ~{seconds}s")
        c.send(ANSWER, "1 A")                   # đã về LOBBY
        c.expect(ERR, prefix="103 ")
        quit_cleanly(c)
        return f"RESULT TIMEOUT sau {waited:.1f}s (hạn {seconds}s)"
    elif name == "NGAT_DOT_NGOT":
        answer_normally(c, dict(list(answers.items())[:3]))
        c.abort()
    elif name == "SAI_DINH_DANG":
        answer_normally(c, answers)
        bad = [
            (frame(ANSWER, "99 B"), "206"), (frame(ANSWER, "0 A"), "206"),
            (frame(ANSWER, "1 E"), "206"), (frame(ANSWER, "1 b"), "206"),
            (frame(ANSWER, "abc"), "100"), (frame(ANSWER, "1  B"), "100"),
            (frame(ANSWER, b"1 \x01"), "100"), (frame(0x42, "rac"), "101"),
            (frame(0xFF, b"\x00\xff"), "101"), (frame(START), "103"),
            (frame(JOIN, "1"), "103"), (frame(SUBMIT, "x"), "100"),
        ]
        for data, code_err in bad:
            c.raw(data)
            c.expect(ERR, prefix=code_err + " ")
        submit_and_check(c, answers)            # đáp án đã lưu không bị đổi
        quit_cleanly(c)
    elif name == "TUNG_BYTE":
        for q, ch in answers.items():
            for b in frame(ANSWER, f"{q} {ch}"):
                c.raw(bytes([b]))
                time.sleep(0.001)
            c.expect(ANS_ACK, f"SAVED {q}")
        submit_and_check(c, answers)
        quit_cleanly(c)
    elif name == "GOP_KHUNG":
        c.raw(answer_frames(answers) + frame(SUBMIT))
        expect_acks(c, answers)
        c.expect(RESULT, f"{expected_score(answers)} {len(KEY)} SUBMITTED")
        quit_cleanly(c)
    elif name == "CAT_NHO":
        data = answer_frames(answers) + frame(SUBMIT)
        pos = 0
        while pos < len(data):
            step = rng.choice([1, 2, 3, 4, 5, 7, 11, 14])
            c.raw(data[pos:pos + step])
            pos += step
            time.sleep(0.002)
        expect_acks(c, answers)
        c.expect(RESULT, f"{expected_score(answers)} {len(KEY)} SUBMITTED")
        quit_cleanly(c)
    elif name == "NGAT_GIUA_KHUNG":
        whole = frame(ANSWER, "1 A")
        c.raw(whole[:rng.randint(1, len(whole) - 1)])
        time.sleep(0.05)
        c.close()
    return None


# ---------------------------------------------------------------- một phòng EXAM
def exam_room(room_no, size, seconds, rng_seed):
    rng = random.Random(rng_seed)
    code_room = "P1"
    paper_info = []
    owner_role = rng.choice(["E1", "E2"])
    member_roles = [ROLE_CYCLE[(i + room_no) % len(ROLE_CYCLE)] for i in range(size - 1)]
    rng.shuffle(member_roles)
    room_id_box = []
    room_ready = threading.Event()
    threads = []

    def owner():
        c = login(f"o{room_no}_")
        c.send(CREATE, f"EXAM {ARGS.exam} {seconds} lt{RUN_ID}r{room_no}")
        rid = c.expect(OK)
        room_id_box.append(rid)
        room_ready.set()
        # chờ đủ size-1 người vào phòng
        joined = 0
        deadline = time.time() + IO_TIMEOUT
        while joined < size - 1:
            t, p = c.recv(max(0.1, deadline - time.time()))
            if t != EVENT or not p.startswith("JOINED "):
                raise AssertionError(f"owner got 0x{t:02x} '{p}' while waiting joins")
            joined += 1
        c.send(START)
        c.expect(OK, "STARTED")
        return role_body(owner_role, c, rng_owner, seconds, paper_info)

    def member(role):
        room_ready.wait(IO_TIMEOUT)
        if not room_id_box:
            raise AssertionError("room not created")
        c = login(f"m{room_no}_")
        c.send(JOIN, room_id_box[0])
        c.expect(OK, room_id_box[0])
        return role_body(role, c, random.Random(rng.random()), seconds, paper_info)

    rng_owner = random.Random(rng.random())
    t = threading.Thread(target=STATS.run, args=(owner_role, owner))
    threads.append(t)
    for role in member_roles:
        threads.append(threading.Thread(target=STATS.run, args=(role, member, role)))
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    # Kiểm tra cấp phòng: mọi người nhận đề giống nhau, gần như cùng lúc
    def room_check():
        if len(paper_info) != size:
            raise AssertionError(f"{len(paper_info)}/{size} received PAPER")
        papers = {p for _, p in paper_info}
        if len(papers) != 1:
            raise AssertionError("PAPER differs between members")
        for line in next(iter(papers)).split("\n")[1:]:
            if line.count("|") != 5:
                raise AssertionError("PAPER line must have 6 fields (no answer key)")
        times = [t for t, _ in paper_info]
        spread = max(times) - min(times)
        if spread > ARGS.max_spread * ARGS.slow:
            raise AssertionError(f"PAPER spread {spread:.3f}s > {ARGS.max_spread * ARGS.slow}s")
        return f"phòng {size} người: PAPER lệch tối đa {spread * 1000:.0f} ms"

    STATS.run(code_room, room_check)
    return room_id_box[0] if room_id_box else None


# ---------------------------------------------------------------- một phòng PRACTICE
def practice_room(room_no, size, rng_seed):
    rng = random.Random(rng_seed)
    code = "P2"
    room_id_box = []
    ready = threading.Event()

    def practice_flow(c, abrupt, local_rng, wait_joins=0):
        p = c.expect(PAPER)
        if p.split("\n")[0] != f"{ARGS.exam} {len(KEY)} 0":
            raise AssertionError(f"bad practice PAPER head {p.splitlines()[0]}")
        # người tạo phòng đợi đủ người vào rồi mới nộp (nộp xong phòng rỗng sẽ bị xóa)
        joined = 0
        deadline = time.time() + IO_TIMEOUT
        while joined < wait_joins:
            t, ev = c.recv(max(0.1, deadline - time.time()))
            if t != EVENT:
                raise AssertionError(f"creator got 0x{t:02x} '{ev}' while waiting joins")
            joined += ev.startswith("JOINED ")
        final = {}
        for q in range(1, len(KEY) + 1):
            ch = local_rng.choice(CHOICES)
            c.send(ANSWER, f"{q} {ch}")
            want = f"CORRECT {q}" if KEY[q - 1] == ch else f"WRONG {q} {KEY[q - 1]}"
            c.expect(ANS_ACK, want)
            final[q] = ch
        c.send(TIME)
        c.expect(TIME_LEFT, "0")
        if abrupt:
            c.abort()
            return
        submit_and_check(c, final)
        quit_cleanly(c)

    def creator():
        c = login(f"pc{room_no}_")
        c.send(CREATE, f"PRACTICE {ARGS.exam} 0 lp{RUN_ID}r{room_no}")
        room_id_box.append(c.expect(OK))
        ready.set()
        practice_flow(c, False, random.Random(rng.random()), wait_joins=size - 1)

    def joiner(i):
        ready.wait(IO_TIMEOUT)
        c = login(f"pj{room_no}_")
        c.send(JOIN, room_id_box[0])
        c.expect(OK, room_id_box[0])
        practice_flow(c, i == 0, random.Random(rng.random()))

    threads = [threading.Thread(target=STATS.run, args=(code, creator))]
    threads += [threading.Thread(target=STATS.run, args=(code, joiner, i)) for i in range(size - 1)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    return room_id_box[0] if room_id_box else None


# ---------------------------------------------------------------- kịch bản độ bền R1..R9
def r1_byte_by_byte():
    c = Conn()
    for b in frame(HELLO, unique_name("r1_")):
        c.raw(bytes([b]))
        time.sleep(0.02)
    c.expect(OK, "WELCOME")
    quit_cleanly(c)


def r2_many_in_one_send():
    c = Conn()
    c.raw(frame(HELLO, unique_name("r2_")) + frame(LIST) + frame(TIME) + frame(0x42) + frame(QUIT))
    c.expect(OK, "WELCOME")
    c.expect(ROOMS)
    c.expect(ERR, prefix="103 ")
    c.expect(ERR, prefix="101 ")
    c.expect(OK, "BYE")
    if not c.closed_by_server():
        raise AssertionError("not closed after QUIT")
    c.close()


def r3_pieces():
    c = Conn()
    data = frame(HELLO, unique_name("r3_")) + b"".join(frame(LIST) for _ in range(50)) \
        + frame(0x55, "x" * 5000) + frame(TIME)
    pieces = [3, 14, 11, 4096, 60000]
    pos = 0
    i = 0
    while pos < len(data):
        n = pieces[i % len(pieces)]
        c.raw(data[pos:pos + n])
        pos += n
        i += 1
        time.sleep(0.01)
    c.expect(OK, "WELCOME")
    for _ in range(50):
        c.expect(ROOMS)
    c.expect(ERR, prefix="101 ")
    c.expect(ERR, prefix="103 ")
    quit_cleanly(c)


def r4_flood_no_read():
    c = Conn()
    c.raw(frame(HELLO, unique_name("r4_")) + frame(LIST) * 3000)
    c.abort()                                   # đóng ngay, không đọc trả lời


def r5_close_in_header():
    c = Conn()
    c.raw(b"\x00\x00")
    c.close()


def r6_close_in_payload():
    c = Conn()
    c.raw(struct.pack("!IB", 1000, HELLO) + b"x" * 500)
    c.close()


def r7_too_large():
    c = Conn()
    c.raw(struct.pack("!IB", MAX_PAYLOAD + 1, HELLO))
    c.expect(ERR, prefix="102 ")
    if not c.closed_by_server():
        raise AssertionError("server did not close after ERR 102")
    c.close()


def r8_stalled_header():
    """Một client gửi 3 byte header rồi treo 4 s; client khác vẫn được phục vụ ngay."""
    stalled = Conn()
    stalled.raw(b"\x00\x00\x00")
    time.sleep(0.2)
    t0 = time.time()
    other = login("r8_")
    quit_cleanly(other)
    latency = time.time() - t0
    time.sleep(4)
    stalled.raw(b"\x02\x01ab")                  # hoàn tất khung HELLO "ab"... (tên có thể trùng)
    t, _ = stalled.recv()
    if t not in (OK, ERR):
        raise AssertionError("stalled client got no reply")
    stalled.close()
    if latency > 1.0 * ARGS.slow:
        raise AssertionError(f"other client waited {latency:.2f}s")
    return f"client khác được phục vụ sau {latency * 1000:.0f} ms"


def r9_fuzz():
    rng = random.Random()
    c = Conn()
    n = 200
    data = b""
    for _ in range(n):
        if rng.random() < 0.5:
            mtype = rng.randint(0x0A, 0x7F)             # loại lạ -> 101
        else:
            mtype = rng.randint(1, 8)                   # loại đúng, payload có \x00 -> 100
        payload = bytes(rng.randrange(256) for _ in range(rng.randint(1, 64))) + b"\x00"
        data += frame(mtype, payload)
    c.raw(data)
    for _ in range(n):
        p = c.expect(ERR)
        if p[:3] not in ("100", "101"):
            raise AssertionError(f"unexpected ERR {p}")
    c.send(HELLO, unique_name("r9_"))                    # luồng vẫn đồng bộ
    c.expect(OK, "WELCOME")
    quit_cleanly(c)


ROBUST = [
    ("R1", "Gửi khung HELLO từng byte, cách 20 ms", r1_byte_by_byte),
    ("R2", "5 khung trong một lần send: trả lời đủ, đúng thứ tự", r2_many_in_one_send),
    ("R3", "Chuỗi khung cắt thành mảnh 3,14,11,4096,60000 byte", r3_pieces),
    ("R4", "Gửi 3000 khung rồi đóng ngay, không đọc trả lời", r4_flood_no_read),
    ("R5", "Đóng kết nối giữa header (2/5 byte)", r5_close_in_header),
    ("R6", "Đóng kết nối giữa payload (500/1000 byte)", r6_close_in_payload),
    ("R7", "LEN = MAX_PAYLOAD + 1: ERR 102 rồi đóng", r7_too_large),
    ("R8", "Header treo 4 s không chặn client khác", r8_stalled_header),
    ("R9", "200 khung rác (loại lạ, byte \\0): ERR 100/101, vẫn đồng bộ", r9_fuzz),
]


# ---------------------------------------------------------------- kiểm tra sau tải
def list_room_ids():
    c = login("ls_")
    c.send(LIST)
    p = c.expect(ROOMS)
    quit_cleanly(c)
    return {line.split()[0] for line in p.split("\n") if line}


def proc_tcp_states(port):
    """Đếm trạng thái các socket TCP có cổng cục bộ = port (phía server)."""
    states = collections.Counter()
    names = {"01": "ESTABLISHED", "06": "TIME_WAIT", "08": "CLOSE_WAIT", "0A": "LISTEN",
             "09": "LAST_ACK", "07": "CLOSE", "04": "FIN_WAIT1", "05": "FIN_WAIT2"}
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(path) as f:
                next(f)
                for line in f:
                    parts = line.split()
                    if int(parts[1].split(":")[1], 16) == port:
                        states[names.get(parts[3], parts[3])] += 1
        except OSError:
            pass
    return states


def proc_snapshot(pid):
    if not pid:
        return None
    fds = len(os.listdir(f"/proc/{pid}/fd"))
    threads = 0
    with open(f"/proc/{pid}/status") as f:
        for line in f:
            if line.startswith("Threads:"):
                threads = int(line.split()[1])
    return fds, threads


def main():
    global HOST, PORT, ARGS, KEY, RUN_ID
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("port", type=int)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--rooms", type=int, default=4, help="số phòng EXAM song song")
    ap.add_argument("--min", type=int, default=20, help="số thí sinh tối thiểu mỗi phòng")
    ap.add_argument("--max", type=int, default=100, help="số thí sinh tối đa mỗi phòng")
    ap.add_argument("--practice-rooms", type=int, default=2)
    ap.add_argument("--practice-size", type=int, default=10)
    ap.add_argument("--seconds", type=int, default=15, help="thời lượng phòng EXAM (>= 10)")
    ap.add_argument("--exam", default="e1")
    ap.add_argument("--key", default="BCBCCBCBBC", help="đáp án đúng của đề")
    ap.add_argument("--repeat", type=int, default=3, help="số lần chạy mỗi kịch bản R1..R9")
    ap.add_argument("--pid", type=int, help="PID server để đo fd/luồng (Linux /proc)")
    ap.add_argument("--max-spread", type=float, default=1.0,
                    help="độ lệch tối đa (s) thời điểm nhận PAPER trong một phòng")
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--slow", type=float, default=1.0,
                    help="hệ số nới ngưỡng thời gian khi server chạy dưới valgrind (gợi ý 5)")
    ARGS = ap.parse_args()
    HOST, PORT, KEY = ARGS.host, ARGS.port, ARGS.key
    seed = ARGS.seed if ARGS.seed is not None else int(time.time())
    rng = random.Random(seed)
    RUN_ID = f"{seed % 1000}"

    sizes = [rng.randint(ARGS.min, ARGS.max) for _ in range(ARGS.rooms)]
    total = sum(sizes) + ARGS.practice_rooms * ARGS.practice_size + 3 * len(ROBUST) * ARGS.repeat
    print(f"loadtest: server {HOST}:{PORT}, seed {seed}, đề {ARGS.exam} ({len(KEY)} câu)")
    print(f"  {ARGS.rooms} phòng EXAM {ARGS.seconds}s, số thí sinh {sizes}; "
          f"{ARGS.practice_rooms} phòng PRACTICE x {ARGS.practice_size}; "
          f"R1..R9 x {ARGS.repeat}; tối đa ~{total} kết nối đồng thời")
    if total > MAX_CLIENTS - 20:
        raise SystemExit(f"quá nhiều kết nối ({total}) so với MAX_CLIENTS={MAX_CLIENTS}; giảm --rooms/--max")

    for code, (name, desc) in ROLES.items():
        STATS.declare(code, f"{name}: {desc}")
    STATS.declare("P1", "Phòng EXAM: mọi người nhận cùng PAPER gần như đồng thời")
    STATS.declare("P2", "Phòng PRACTICE: CORRECT/WRONG đúng đáp án, RESULT đúng")
    for code, desc, _ in ROBUST:
        STATS.declare(code, desc)
    for code, desc in [("S1", "Sau tải: server còn sống"), ("S2", "Sau tải: mọi phòng đã đóng"),
                       ("S3", "Sau tải: không còn ESTABLISHED/CLOSE_WAIT phía server"),
                       ("S4", "Sau tải: số fd và số luồng server về ban đầu (cần --pid)")]:
        STATS.declare(code, desc)

    before = proc_snapshot(ARGS.pid)
    t0 = time.time()
    room_ids = []
    workers = []

    def exam_worker(i):
        room_ids.append(exam_room(i, sizes[i], ARGS.seconds, rng.random()))

    def practice_worker(i):
        room_ids.append(practice_room(i, ARGS.practice_size, rng.random()))

    for i in range(ARGS.rooms):
        workers.append(threading.Thread(target=exam_worker, args=(i,)))
    for i in range(ARGS.practice_rooms):
        workers.append(threading.Thread(target=practice_worker, args=(i,)))
    for _ in range(ARGS.repeat):
        for code, _desc, fn in ROBUST:
            workers.append(threading.Thread(target=STATS.run, args=(code, fn)))
    for w in workers:
        w.start()
    peak = None
    while any(w.is_alive() for w in workers):
        st = proc_tcp_states(PORT).get("ESTABLISHED", 0)
        peak = st if peak is None or st > peak else peak
        time.sleep(0.5)
    for w in workers:
        w.join()
    elapsed = time.time() - t0

    # ---- kiểm tra sau tải
    def s1():
        c = login("s1_")
        quit_cleanly(c)

    def s2():
        mine = {r for r in room_ids if r}
        for _ in range(30):
            left = mine & list_room_ids()
            if not left:
                return f"{len(mine)} phòng đã tạo, 0 phòng còn lại"
            time.sleep(0.2)
        raise AssertionError(f"rooms still listed: {sorted(left)}")

    def s3():
        for _ in range(30):
            st = proc_tcp_states(PORT)
            if st.get("ESTABLISHED", 0) == 0 and st.get("CLOSE_WAIT", 0) == 0:
                return f"đỉnh {peak} kết nối ESTABLISHED; sau tải: {dict(st)}"
            time.sleep(0.2)
        raise AssertionError(f"socket states on :{PORT}: {dict(st)}")

    def s4():
        for _ in range(30):
            after = proc_snapshot(ARGS.pid)
            if after[0] <= before[0] and after[1] <= before[1]:
                return f"fd {before[0]} -> {after[0]}, luồng {before[1]} -> {after[1]}"
            time.sleep(0.2)
        raise AssertionError(f"fd {before[0]} -> {after[0]}, threads {before[1]} -> {after[1]}")

    time.sleep(0.5)
    STATS.run("S1", s1)
    STATS.run("S2", s2)
    STATS.run("S3", s3)
    if before is not None:
        STATS.run("S4", s4)                     # không có --pid: S4 in SKIP

    print(f"\nThời gian chạy tải: {elapsed:.1f}s; tổng số kết nối TCP script đã mở: {_conn_count}")
    ok = STATS.report()
    raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    main()
