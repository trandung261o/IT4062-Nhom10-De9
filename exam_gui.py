#!/usr/bin/env python3
"""
exam_gui.py - Giao diện làm bài cho giao thức EXAM/1 (Tkinter, chỉ dùng thư
viện chuẩn của Python).

Cách chạy (Windows, Linux, macOS đều được):
    python exam_gui.py                      # nhập địa chỉ server trên màn hình
    python exam_gui.py 192.168.1.20 5600    # điền sẵn địa chỉ và cổng

Tổ chức luồng (cùng ý tưởng với client.c, Lec05 slide 36-43):
  * Luồng chính chạy giao diện Tk và là luồng DUY NHẤT gửi thông điệp và
    chạm vào widget. Tk không an toàn khi nhiều luồng cùng vẽ.
  * Mỗi kết nối có một luồng đọc riêng: chỉ recv() từng khung rồi đẩy vào
    hàng đợi queue.Queue (đã có khóa sẵn bên trong). Luồng chính cứ 100 ms
    lấy hàng đợi ra xử lý.
  * Việc connect() cũng chạy ở luồng phụ để cửa sổ không bị đứng khi server
    chậm trả lời; kết quả cũng đi qua hàng đợi.

Ghép trả lời với yêu cầu: server trả lời theo đúng thứ tự yêu cầu, nên mỗi
yêu cầu gửi đi được ghi tên vào hàng chờ self.pending; OK, ERR, ROOMS,
TIME_LEFT, ANS_ACK và RESULT SUBMITTED lấy tên ở đầu hàng chờ để biết mình
là trả lời của lệnh nào. PAPER (khi START), EVENT và RESULT TIMEOUT là
thông điệp server tự đẩy, không lấy hàng chờ.

Mất kết nối khi đang thi (SPEC: RESUME):
  * Đang thi, cứ 5 s gửi TIME (vừa chỉnh đồng hồ, vừa là nhịp tim để server
    không coi mình im lặng quá 30 s).
  * 15 s không nhận được gì từ server thì coi như mất kết nối (server treo,
    dây mạng đứt: không có FIN).
  * Mất kết nối thì cứ 2 s thử kết nối lại và gửi RESUME <phòng> <tên>, tối
    đa 60 s (server cần tới 30 s mới nhận ra kết nối cũ đã chết, trong lúc đó
    RESUME bị ERR 208). Thành công thì nhận lại PAPER và ANSWERS, tô lại đáp án.
  * Phòng đang thi được ghi vào file ~/.exam_gui_resume.json. Lỡ đóng cửa sổ
    hay máy khởi động lại thì mở lại chương trình, màn hình đầu có nút
    "Làm tiếp bài thi".
"""
import json
import os
import queue
import socket
import struct
import sys
import threading
import time
import tkinter as tk
from collections import deque
from tkinter import messagebox, ttk

# ---------------------------------------------------------------- giao thức (proto.h)
HELLO, LIST, CREATE, JOIN, START, ANSWER, SUBMIT, TIME, QUIT, RESUME = range(0x01, 0x0B)
OK, ERR, ROOMS, PAPER, EVENT, ANS_ACK, RESULT, TIME_LEFT, ANSWERS = range(0x81, 0x8A)
HEADER = struct.Struct("!IB")          # LEN uint32 thứ tự byte mạng + TYPE 1 byte
MAX_PAYLOAD = 65536
NAME_MAX_LEN = 16
CHOICES = "ABCD"

ERR_TEXT = {
    100: "Lệnh sai cú pháp",
    101: "Loại thông điệp không hợp lệ",
    102: "Thông điệp quá lớn",
    103: "Lệnh không hợp lệ ở trạng thái hiện tại",
    104: "Server đang quá tải",
    200: "Tên không hợp lệ hoặc đang có người dùng",
    201: "Không có phòng này",
    202: "Không vào được phòng (phòng đã bắt đầu thi hoặc đã đầy)",
    203: "Chỉ chủ phòng mới được bắt đầu",
    204: "Không có đề này hoặc đề sai định dạng",
    205: "Tham số tạo phòng không hợp lệ",
    206: "Câu trả lời không hợp lệ",
    207: "Bài thi đã kết thúc",
    208: "Không vào lại được phòng thi",
}

# ---------------------------------------------------------------- thời gian (ms / s)
POLL_MS = 100                  # lấy hàng đợi mạng
TICK_MS = 250                  # vẽ lại đồng hồ
HEARTBEAT_MS = 5000            # đang thi: gửi TIME
LIST_REFRESH_MS = 3000         # ở sảnh: tự LIST
RETRY_MS = 2000                # kết nối lại / RESUME lại
CONNECT_TIMEOUT = 5            # giây
SERVER_SILENT_SEC = 15         # đang thi mà im lặng lâu vậy thì coi là mất kết nối
RESUME_GIVE_UP_SEC = 60        # thử RESUME tối đa
WARN_SECONDS = 60              # đồng hồ đổi màu đỏ

RESUME_FILE = os.path.join(os.path.expanduser("~"), ".exam_gui_resume.json")
RESUME_FILE_MAX_AGE = 3 * 3600

# ---------------------------------------------------------------- màu, chữ
C_BG = "#f6f4ef"
C_CARD = "#ffffff"
C_TEXT = "#1f2328"
C_MUTED = "#6b7280"
C_ACCENT = "#1d4ed8"
C_ACCENT_DARK = "#1e3a8a"
C_OK = "#15803d"
C_OK_BG = "#dcfce7"
C_BAD = "#b91c1c"
C_BAD_BG = "#fee2e2"
C_PENDING_BG = "#fef3c7"
C_SELECTED_BG = "#dbeafe"
C_BORDER = "#d1d5db"
FONT = "Segoe UI" if sys.platform.startswith("win") else "DejaVu Sans"


def err_message(payload):
    """'206 Invalid answer' -> (206, 'Câu trả lời không hợp lệ')."""
    code_text = payload.split(" ", 1)[0]
    code = int(code_text) if code_text.isdigit() else 0
    return code, ERR_TEXT.get(code, payload)


def valid_name(name):
    return 0 < len(name) <= NAME_MAX_LEN and all(c.isascii() and (c.isalnum() or c == "_")
                                                   for c in name)


# ---------------------------------------------------------------- một kết nối
class Connection:
    """Một kết nối TCP tới server. Luồng đọc riêng đẩy mỗi khung nhận được vào
    hàng đợi; chỉ luồng chính gửi, nên gửi không cần khóa."""

    def __init__(self, sock, gen, events):
        self.sock = sock
        self.gen = gen                 # số thế hệ: bỏ qua sự kiện của kết nối cũ
        self.events = events
        self.closed = False
        threading.Thread(target=self._reader, daemon=True).start()

    def _recv_exact(self, n):
        """Nhận đủ n byte (recv_all): TCP là dòng byte, một lần recv có thể thiếu."""
        buf = bytearray()
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("server đã đóng kết nối")
            buf += chunk
        return bytes(buf)

    def _reader(self):
        try:
            while True:
                length, mtype = HEADER.unpack(self._recv_exact(HEADER.size))
                if length > MAX_PAYLOAD:       # không tin LEN (Lec04 slide 36)
                    raise ConnectionError("server gửi LEN quá lớn")
                payload = self._recv_exact(length) if length else b""
                self.events.put(("msg", self.gen, mtype, payload.decode("utf-8", "replace")))
        except (OSError, ConnectionError) as e:
            self.events.put(("closed", self.gen, str(e)))

    def send(self, mtype, text=""):
        data = text.encode("utf-8")
        self.sock.sendall(HEADER.pack(len(data), mtype) + data)

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)   # luồng đọc đang recv() sẽ thoát
        except OSError:
            pass
        self.sock.close()


# ---------------------------------------------------------------- ứng dụng
class ExamApp(tk.Tk):
    def __init__(self, host="127.0.0.1", port=5600):
        super().__init__()
        self.title("Thi trắc nghiệm trực tuyến – EXAM/1")
        self.geometry("980x660")
        self.minsize(760, 540)
        self.configure(bg=C_BG)
        self._setup_style()

        self.events = queue.Queue()
        self.gen = 0
        self.conn = None
        self.pending = deque()         # tên các yêu cầu đang chờ trả lời, theo thứ tự gửi
        self.host, self.port = host, port

        # trạng thái phiên
        self.phase = "login"           # login, lobby, waiting, exam, result, reconnect
        self.name = ""
        self.room_id = None
        self.room_name = ""
        self.mode = None               # "EXAM" hoặc "PRACTICE"
        self.owner = None
        self.members = []              # tên người khác trong phòng chờ, theo thứ tự vào
        self.rooms = []
        self.leaving_room = False      # QUIT để rời phòng chờ rồi HELLO lại
        self.after_connect = None      # việc làm ngay khi kết nối xong: "hello" / "resume"

        # bài làm
        self.paper = None              # {"exam_id", "questions": [{"no","text","options"}]}
        self.current = 0
        self.answers = {}              # số câu -> 'A'..'D' (lựa chọn mới nhất)
        self.saved = set()             # câu server đã xác nhận lưu
        self.feedback = {}             # luyện tập: số câu -> (đúng?, đáp án đúng)
        self.deadline = None           # time.monotonic() lúc hết giờ (theo server báo)
        self.last_rx = time.monotonic()
        self.reconnect_until = None
        self.submitting = False
        self.answers_locked = False

        self.body = tk.Frame(self, bg=C_BG)
        self.body.pack(fill="both", expand=True)
        self.status = tk.StringVar()
        tk.Label(self, textvariable=self.status, bg="#e5e7eb", fg=C_MUTED, anchor="w",
                 padx=12, font=(FONT, 9)).pack(fill="x", side="bottom")

        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.bind("<Key>", self.on_key)
        self.show_login()
        self.after(POLL_MS, self.poll_network)
        self.after(TICK_MS, self.tick)
        self.after(HEARTBEAT_MS, self.heartbeat)
        self.after(LIST_REFRESH_MS, self.auto_list)

    # ------------------------------------------------------------ kiểu chữ
    def _setup_style(self):
        st = ttk.Style(self)
        st.theme_use("clam")
        st.configure(".", font=(FONT, 10), background=C_BG, foreground=C_TEXT)
        st.configure("TFrame", background=C_BG)
        st.configure("Card.TFrame", background=C_CARD)
        st.configure("TLabel", background=C_BG)
        st.configure("Card.TLabel", background=C_CARD)
        st.configure("Title.TLabel", font=(FONT, 20, "bold"))
        st.configure("H2.TLabel", font=(FONT, 13, "bold"))
        st.configure("Muted.TLabel", foreground=C_MUTED)
        st.configure("TButton", padding=(12, 6))
        st.configure("Accent.TButton", background=C_ACCENT, foreground="white")
        st.map("Accent.TButton", background=[("active", C_ACCENT_DARK), ("disabled", "#cbd5e1")],
               foreground=[("disabled", "#64748b")])
        st.configure("Treeview", rowheight=26, font=(FONT, 10))
        st.configure("Treeview.Heading", font=(FONT, 10, "bold"))

    def clear(self):
        for w in self.body.winfo_children():
            w.destroy()

    def set_status(self, text):
        self.status.set(text)

    # ------------------------------------------------------------ mạng
    def connect_async(self, then):
        """Kết nối ở luồng phụ; xong thì đẩy ("connected", gen, sock) vào hàng đợi."""
        self.gen += 1
        gen, host, port = self.gen, self.host, self.port
        self.after_connect = then

        def work():
            try:
                s = socket.create_connection((host, port), timeout=CONNECT_TIMEOUT)
                s.settimeout(None)                 # sau khi nối: recv chặn bình thường
                self.events.put(("connected", gen, s))
            except OSError as e:
                self.events.put(("connect_failed", gen, str(e)))
        threading.Thread(target=work, daemon=True).start()

    def drop_connection(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None
        self.pending.clear()

    def send(self, mtype, text="", tag=None):
        """Gửi một lệnh; tag là tên ghi vào hàng chờ trả lời (None nếu không chờ)."""
        if self.conn is None:
            return False
        try:
            self.conn.send(mtype, text)
        except OSError as e:
            self.on_closed(str(e))
            return False
        if tag is not None:
            self.pending.append(tag)
        return True

    def poll_network(self):
        try:
            while True:
                ev = self.events.get_nowait()
                kind, gen = ev[0], ev[1]
                if gen != self.gen:            # sự kiện của kết nối cũ
                    if kind == "connected":
                        ev[2].close()
                    continue
                if kind == "connected":
                    self.on_connected(ev[2])
                elif kind == "connect_failed":
                    self.on_connect_failed(ev[2])
                elif kind == "msg":
                    self.last_rx = time.monotonic()
                    self.on_message(ev[2], ev[3])
                elif kind == "closed":
                    self.on_closed(ev[2])
        except queue.Empty:
            pass
        self.after(POLL_MS, self.poll_network)

    def on_connected(self, sock):
        self.conn = Connection(sock, self.gen, self.events)
        self.pending.clear()
        self.last_rx = time.monotonic()
        if self.after_connect == "resume":
            self.send(RESUME, f"{self.room_id} {self.name}", "RESUME")
        else:
            self.send(HELLO, self.name, "HELLO")

    def on_connect_failed(self, reason):
        if self.phase == "reconnect":
            self.retry_resume(f"chưa kết nối được ({reason})")
            return
        self.leaving_room = False
        self.set_status(f"Không kết nối được tới {self.host}:{self.port}: {reason}")
        self.show_login()

    def on_closed(self, reason):
        self.drop_connection()
        self.gen += 1                          # bỏ qua mọi sự kiện còn lại của kết nối này
        if self.leaving_room:                  # QUIT để rời phòng chờ: nối lại, HELLO
            self.leaving_room = False
            self.reset_room()
            self.connect_async("hello")
            return
        if self.phase in ("exam", "reconnect") and self.mode == "EXAM" and not self.submitting:
            self.start_reconnect()
            return
        if self.phase == "login":
            return
        self.set_status(f"Mất kết nối tới server: {reason}")
        messagebox.showwarning("Mất kết nối", f"Mất kết nối tới server.\n({reason})")
        self.reset_room()
        self.show_login()

    # ------------------------------------------------------------ xử lý thông điệp
    def on_message(self, mtype, text):
        if mtype == EVENT:
            self.on_event(text)
        elif mtype == PAPER:
            self.on_paper(text)
        elif mtype == ANSWERS:
            self.on_answers(text)
        elif mtype == RESULT:
            # RESULT ... SUBMITTED là trả lời của SUBMIT; RESULT ... TIMEOUT là
            # server tự đẩy khi hết giờ, hoặc là trả lời của RESUME sau khi hết giờ.
            if text.endswith("SUBMITTED") and self.pending and self.pending[0] == "SUBMIT":
                self.pending.popleft()
            elif text.endswith("TIMEOUT") and self.pending and self.pending[0] == "RESUME":
                self.pending.popleft()
            self.on_result(text)
        else:
            tag = self.pending.popleft() if self.pending else None
            if mtype == ERR:
                self.on_error(tag, text)
            elif mtype == OK:
                self.on_ok(tag, text)
            elif mtype == ROOMS:
                self.on_rooms(text)
            elif mtype == TIME_LEFT:
                if text.isdigit() and self.mode == "EXAM" and self.phase == "exam":
                    self.deadline = time.monotonic() + int(text)
            elif mtype == ANS_ACK:
                self.on_ack(text)

    def on_ok(self, tag, text):
        if tag == "HELLO":
            self.set_status(f"Đã kết nối {self.host}:{self.port} với tên {self.name}")
            self.show_lobby()
            self.request_list()
        elif tag in ("CREATE", "JOIN"):
            self.room_id = text
            if tag == "CREATE":
                self.owner = self.name
            if self.mode == "EXAM":
                self.show_waiting()
            else:
                self.set_status("Đang nhận đề luyện tập…")
        elif tag == "START":
            self.set_status("Đã bắt đầu, đang phát đề…")
        elif tag == "RESUME":
            self.set_status("Đã vào lại phòng thi, đang nhận lại đề và đáp án…")

    def on_error(self, tag, text):
        code, msg = err_message(text)
        if tag == "TIME":                      # TIME tự gửi đúng lúc bài vừa bị thu
            return
        if tag == "HELLO":
            self.drop_connection()
            self.gen += 1
            self.show_login()
            self.set_status(msg)
            messagebox.showerror("Không vào được", msg)
        elif tag == "RESUME":
            if code == 208 and self.reconnect_until and time.monotonic() < self.reconnect_until:
                # kết nối cũ có thể chưa bị server phát hiện là đứt (tối đa 30 s)
                self.retry_resume("server chưa nhả chỗ cũ", resend=True)
            else:
                self.give_up_resume(msg)
        elif tag == "ANSWER":
            self.set_status(msg)
            if code == 207:
                self.lock_answers("Bài thi đã kết thúc, đang chờ kết quả…")
        elif tag == "SUBMIT":
            self.submitting = False
            self.set_status(msg)
        elif tag is None:                      # ví dụ ERR 104 ngay khi kết nối
            self.set_status(msg)
            messagebox.showerror("Lỗi", msg)
        else:
            self.set_status(msg)
            messagebox.showerror("Lỗi", msg)

    def on_rooms(self, text):
        self.rooms = []
        for line in text.split("\n"):
            f = line.split(" ", 4)
            if len(f) == 5:
                self.rooms.append({"id": f[0], "mode": f[1], "state": f[2],
                                   "members": f[3], "name": f[4]})
        if self.phase == "lobby":
            self.refresh_lobby()

    def on_event(self, text):
        kind, _, who = text.partition(" ")
        if kind == "JOINED":
            if self.owner is None:             # người đầu tiên trong danh sách là chủ phòng
                self.owner = who
            if who != self.name and who not in self.members:
                self.members.append(who)
            self.set_status(f"{who} đã vào phòng")
        elif kind == "LEFT":
            if who in self.members:
                self.members.remove(who)
            self.set_status(f"{who} đã rời phòng")
        elif kind == "OWNER":
            self.owner = who
            self.set_status(f"{who} trở thành chủ phòng")
        if self.phase == "waiting":
            self.refresh_waiting()

    def on_paper(self, text):
        lines = text.split("\n")
        head = lines[0].split()
        if len(head) != 3 or not head[1].isdigit() or not head[2].isdigit():
            self.set_status("Đề nhận được sai định dạng")
            return
        questions = []
        for line in lines[1:]:
            f = line.split("|")
            if len(f) == 6 and f[0].isdigit():
                questions.append({"no": int(f[0]), "text": f[1], "options": f[2:6]})
        resuming = self.phase == "reconnect"
        self.paper = {"exam_id": head[0], "questions": questions}
        seconds = int(head[2])
        if self.mode is None:
            self.mode = "EXAM" if seconds > 0 else "PRACTICE"
        if self.mode == "EXAM":
            self.deadline = time.monotonic() + seconds
            self.save_resume_file()
        else:
            self.deadline = None
        if not resuming:
            self.current = 0
            self.answers, self.saved, self.feedback = {}, set(), {}
        self.reconnect_until = None
        self.submitting = False
        self.phase = "exam"
        self.show_exam()
        if resuming:
            self.set_status("Đã vào lại phòng thi. Đồng hồ vẫn chạy trong lúc mất kết nối.")
        else:
            self.set_status(f"Đề {head[0]}: {len(questions)} câu")

    def on_answers(self, text):
        """ANSWERS (sau RESUME): đáp án server đang giữ, mỗi dòng "<câu> <A-D>"."""
        self.answers, self.saved = {}, set()
        for line in text.split("\n"):
            f = line.split()
            if len(f) == 2 and f[0].isdigit() and f[1] in CHOICES:
                self.answers[int(f[0])] = f[1]
                self.saved.add(int(f[0]))
        if self.phase == "exam":
            self.refresh_exam()
            self.set_status(f"Đã khôi phục {len(self.saved)} câu đã trả lời. Làm tiếp bài nhé.")

    def on_ack(self, text):
        f = text.split()
        if len(f) < 2 or not f[1].isdigit():
            return
        q = int(f[1])
        self.saved.add(q)
        if f[0] == "CORRECT":
            self.feedback[q] = (True, self.answers.get(q))
        elif f[0] == "WRONG" and len(f) == 3:
            self.feedback[q] = (False, f[2])
        if self.phase == "exam":
            self.refresh_exam()

    def on_result(self, text):
        f = text.split()
        if len(f) != 3:
            return
        self.delete_resume_file()
        self.submitting = False
        self.reconnect_until = None
        self.phase = "result"
        self.show_result(int(f[0]), int(f[1]), f[2])

    # ------------------------------------------------------------ vào lại khi mất kết nối
    def start_reconnect(self):
        if self.phase != "reconnect":
            self.phase = "reconnect"
            self.reconnect_until = time.monotonic() + RESUME_GIVE_UP_SEC
            self.lock_answers("Mất kết nối – đang kết nối lại… Bài làm vẫn được giữ trên server.",
                              banner=True)
        self.connect_async("resume")

    def retry_resume(self, why, resend=False):
        if self.reconnect_until is None or time.monotonic() >= self.reconnect_until:
            self.give_up_resume("Hết thời gian chờ kết nối lại")
            return
        left = int(self.reconnect_until - time.monotonic())
        self.show_banner(f"Mất kết nối – đang thử lại ({why}), còn thử {left} s…")
        if resend:
            self.after(RETRY_MS, lambda: self.send(RESUME, f"{self.room_id} {self.name}", "RESUME"))
        else:
            self.after(RETRY_MS, lambda: self.connect_async("resume")
                       if self.phase == "reconnect" else None)

    def give_up_resume(self, msg):
        self.reconnect_until = None
        self.drop_connection()
        self.gen += 1
        self.delete_resume_file()
        messagebox.showerror("Không vào lại được",
                             f"{msg}.\nNếu bài đã hết giờ, server đã tự thu bài từ các đáp án đã lưu.")
        self.reset_room()
        self.show_login()

    # ------------------------------------------------------------ hẹn giờ của giao diện
    def tick(self):
        if self.phase == "exam" and self.mode == "EXAM" and self.deadline is not None:
            left = max(0, int(self.deadline - time.monotonic() + 0.999))
            self.update_clock(left)
            if left == 0 and not self.answers_locked:
                self.lock_answers("Hết giờ – server đang thu bài…")
            if time.monotonic() - self.last_rx > SERVER_SILENT_SEC and self.conn is not None:
                self.set_status("Server không phản hồi – coi như mất kết nối")
                self.conn.close()              # luồng đọc báo "closed" -> kết nối lại
        self.after(TICK_MS, self.tick)

    def heartbeat(self):
        """Đang thi có giới hạn giờ: hỏi TIME (chỉnh đồng hồ + nhịp tim)."""
        if self.phase == "exam" and self.mode == "EXAM" and not self.submitting:
            self.send(TIME, "", "TIME")
        self.after(HEARTBEAT_MS, self.heartbeat)

    def auto_list(self):
        if self.phase == "lobby":
            self.request_list()
        self.after(LIST_REFRESH_MS, self.auto_list)

    def request_list(self):
        if "LIST" not in self.pending:
            self.send(LIST, "", "LIST")

    # ------------------------------------------------------------ file nhớ phòng đang thi
    def save_resume_file(self):
        data = {"host": self.host, "port": self.port, "room": self.room_id,
                "name": self.name, "room_name": self.room_name, "saved_at": time.time()}
        try:
            with open(RESUME_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f)
        except OSError:
            pass

    @staticmethod
    def load_resume_file():
        try:
            with open(RESUME_FILE, encoding="utf-8") as f:
                data = json.load(f)
            if time.time() - data.get("saved_at", 0) > RESUME_FILE_MAX_AGE:
                return None
            return data
        except (OSError, ValueError):
            return None

    @staticmethod
    def delete_resume_file():
        try:
            os.remove(RESUME_FILE)
        except OSError:
            pass

    def reset_room(self):
        self.room_id, self.room_name, self.mode, self.owner = None, "", None, None
        self.members, self.paper = [], None
        self.answers, self.saved, self.feedback = {}, set(), {}
        self.deadline, self.reconnect_until, self.submitting = None, None, False

    # ============================================================ MÀN HÌNH 1: đăng nhập
    def show_login(self):
        self.phase = "login"
        self.clear()
        wrap = ttk.Frame(self.body)
        wrap.place(relx=0.5, rely=0.45, anchor="center")
        ttk.Label(wrap, text="Thi trắc nghiệm trực tuyến", style="Title.TLabel").pack(pady=(0, 4))
        ttk.Label(wrap, text="IT4062 · Đề 9 · giao thức EXAM/1", style="Muted.TLabel").pack(pady=(0, 18))

        card = ttk.Frame(wrap, style="Card.TFrame", padding=24)
        card.pack()
        self.v_host = tk.StringVar(value=self.host)
        self.v_port = tk.StringVar(value=str(self.port))
        self.v_name = tk.StringVar(value=self.name)
        for row, (label, var, width) in enumerate([("Địa chỉ server", self.v_host, 24),
                                                   ("Cổng", self.v_port, 8),
                                                   ("Tên của bạn", self.v_name, 24)]):
            ttk.Label(card, text=label, style="Card.TLabel").grid(row=row, column=0, sticky="w", pady=6)
            e = ttk.Entry(card, textvariable=var, width=width, font=(FONT, 11))
            e.grid(row=row, column=1, sticky="w", padx=(12, 0), pady=6)
            if label == "Tên của bạn":
                e.focus_set()
                e.bind("<Return>", lambda _e: self.do_login())
        ttk.Label(card, text="Tên: 1–16 ký tự, chỉ chữ không dấu, số và dấu _",
                  style="Card.TLabel", foreground=C_MUTED, font=(FONT, 9)).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(2, 12))
        ttk.Button(card, text="Vào sảnh", style="Accent.TButton",
                   command=self.do_login).grid(row=4, column=0, columnspan=2, sticky="ew")

        saved = self.load_resume_file()
        if saved:
            box = tk.Frame(wrap, bg=C_PENDING_BG, padx=16, pady=12)
            box.pack(fill="x", pady=(18, 0))
            tk.Label(box, bg=C_PENDING_BG, fg=C_TEXT, font=(FONT, 10), justify="left",
                     text=f"Bạn có bài thi đang làm dở: phòng {saved['room']}"
                          f" {saved.get('room_name') or ''}, tên {saved['name']}\n"
                          f"(server {saved['host']}:{saved['port']})").pack(anchor="w")
            row = tk.Frame(box, bg=C_PENDING_BG)
            row.pack(anchor="w", pady=(8, 0))
            ttk.Button(row, text="Làm tiếp bài thi", style="Accent.TButton",
                       command=lambda: self.do_resume_saved(saved)).pack(side="left")
            ttk.Button(row, text="Bỏ qua", command=self.forget_saved).pack(side="left", padx=8)

    def forget_saved(self):
        self.delete_resume_file()
        self.show_login()

    def read_server_fields(self):
        host = self.v_host.get().strip()
        port = self.v_port.get().strip()
        if not host or not port.isdigit() or not 1 <= int(port) <= 65535:
            messagebox.showerror("Sai thông tin", "Địa chỉ hoặc cổng server không hợp lệ")
            return False
        self.host, self.port = host, int(port)
        return True

    def do_login(self):
        if not self.read_server_fields():
            return
        name = self.v_name.get().strip()
        if not valid_name(name):
            messagebox.showerror("Tên không hợp lệ", "Tên gồm 1–16 ký tự: chữ không dấu, số hoặc _")
            return
        self.name = name
        self.reset_room()
        self.set_status(f"Đang kết nối {self.host}:{self.port}…")
        self.connect_async("hello")

    def do_resume_saved(self, saved):
        self.host, self.port = saved["host"], int(saved["port"])
        self.name, self.room_id = saved["name"], str(saved["room"])
        self.room_name, self.mode = saved.get("room_name", ""), "EXAM"
        self.paper = None
        self.phase = "reconnect"
        self.reconnect_until = time.monotonic() + RESUME_GIVE_UP_SEC
        self.show_connecting(f"Đang vào lại phòng thi {self.room_id}…")
        self.connect_async("resume")

    def show_connecting(self, text):
        self.clear()
        f = ttk.Frame(self.body)
        f.place(relx=0.5, rely=0.45, anchor="center")
        self.banner_label = ttk.Label(f, text=text, style="H2.TLabel")
        self.banner_label.pack()
        ttk.Label(f, text="Bài làm của bạn vẫn được giữ trên server.", style="Muted.TLabel").pack(pady=8)

    # ============================================================ MÀN HÌNH 2: sảnh
    def show_lobby(self):
        self.phase = "lobby"
        self.clear()
        top = ttk.Frame(self.body, padding=(20, 16, 20, 8))
        top.pack(fill="x")
        ttk.Label(top, text=f"Xin chào, {self.name}", style="Title.TLabel").pack(side="left")
        ttk.Button(top, text="Thoát", command=self.do_logout).pack(side="right")
        ttk.Button(top, text="Tạo phòng", style="Accent.TButton",
                   command=self.open_create_dialog).pack(side="right", padx=8)

        mid = ttk.Frame(self.body, padding=(20, 0, 20, 8))
        mid.pack(fill="both", expand=True)
        ttk.Label(mid, text="Danh sách phòng (tự cập nhật mỗi 3 giây). Bấm đúp để vào phòng.",
                  style="Muted.TLabel").pack(anchor="w", pady=(0, 6))
        cols = ("id", "name", "mode", "state", "members")
        self.tree = ttk.Treeview(mid, columns=cols, show="headings", selectmode="browse")
        for c, text, w in [("id", "Số phòng", 90), ("name", "Tên phòng", 260), ("mode", "Chế độ", 140),
                           ("state", "Trạng thái", 160), ("members", "Số người", 100)]:
            self.tree.heading(c, text=text)
            self.tree.column(c, width=w, anchor="w")
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<Double-1>", lambda _e: self.do_join())

        bottom = ttk.Frame(self.body, padding=(20, 0, 20, 16))
        bottom.pack(fill="x")
        ttk.Button(bottom, text="Vào phòng đã chọn", style="Accent.TButton",
                   command=self.do_join).pack(side="right")
        ttk.Button(bottom, text="Làm mới", command=self.request_list).pack(side="right", padx=8)
        self.refresh_lobby()

    def refresh_lobby(self):
        if not hasattr(self, "tree") or not self.tree.winfo_exists():
            return
        selected = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        mode_vi = {"EXAM": "Thi", "PRACTICE": "Luyện tập"}
        state_vi = {"WAITING": "Đang chờ", "RUNNING": "Đang diễn ra", "FINISHED": "Đã kết thúc"}
        for r in self.rooms:
            self.tree.insert("", "end", iid=r["id"], values=(
                r["id"], r["name"], mode_vi.get(r["mode"], r["mode"]),
                state_vi.get(r["state"], r["state"]), r["members"]))
        for iid in selected:
            if self.tree.exists(iid):
                self.tree.selection_set(iid)

    def do_join(self):
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("Chọn phòng", "Hãy chọn một phòng trong danh sách")
            return
        room = next((r for r in self.rooms if r["id"] == sel[0]), None)
        if room is None:
            return
        self.reset_room()
        self.mode, self.room_name = room["mode"], room["name"]
        self.send(JOIN, room["id"], "JOIN")

    def do_logout(self):
        self.send(QUIT, "", "QUIT")
        self.drop_connection()
        self.gen += 1
        self.show_login()
        self.set_status("Đã thoát")

    def open_create_dialog(self):
        d = tk.Toplevel(self)
        d.title("Tạo phòng")
        d.configure(bg=C_BG)
        d.transient(self)
        d.resizable(False, False)
        f = ttk.Frame(d, padding=20)
        f.pack()
        v_mode = tk.StringVar(value="EXAM")
        v_exam = tk.StringVar(value="e1")
        v_secs = tk.StringVar(value="600")
        v_room = tk.StringVar(value=f"phong_{self.name}"[:NAME_MAX_LEN])
        ttk.Label(f, text="Chế độ").grid(row=0, column=0, sticky="w", pady=6)
        mf = ttk.Frame(f)
        mf.grid(row=0, column=1, sticky="w")
        secs_entry = ttk.Entry(f, textvariable=v_secs, width=10)

        def mode_changed():
            secs_entry.configure(state="normal" if v_mode.get() == "EXAM" else "disabled")
        ttk.Radiobutton(mf, text="Thi (có giờ)", variable=v_mode, value="EXAM",
                        command=mode_changed).pack(side="left")
        ttk.Radiobutton(mf, text="Luyện tập", variable=v_mode, value="PRACTICE",
                        command=mode_changed).pack(side="left", padx=10)
        ttk.Label(f, text="Mã đề").grid(row=1, column=0, sticky="w", pady=6)
        ttk.Entry(f, textvariable=v_exam, width=18).grid(row=1, column=1, sticky="w")
        ttk.Label(f, text="Thời gian (giây)").grid(row=2, column=0, sticky="w", pady=6)
        secs_entry.grid(row=2, column=1, sticky="w")
        ttk.Label(f, text="Tên phòng").grid(row=3, column=0, sticky="w", pady=6)
        ttk.Entry(f, textvariable=v_room, width=18).grid(row=3, column=1, sticky="w")

        def ok():
            mode = v_mode.get()
            exam, room = v_exam.get().strip(), v_room.get().strip()
            secs = v_secs.get().strip() if mode == "EXAM" else "0"
            if not valid_name(exam) or not valid_name(room):
                messagebox.showerror("Sai", "Mã đề và tên phòng: 1–16 ký tự chữ không dấu, số, _", parent=d)
                return
            if mode == "EXAM" and (not secs.isdigit() or not 10 <= int(secs) <= 7200):
                messagebox.showerror("Sai", "Thời gian thi từ 10 đến 7200 giây", parent=d)
                return
            self.reset_room()
            self.mode, self.room_name = mode, room
            self.send(CREATE, f"{mode} {exam} {secs} {room}", "CREATE")
            d.destroy()
        bf = ttk.Frame(f)
        bf.grid(row=4, column=0, columnspan=2, pady=(14, 0), sticky="e")
        ttk.Button(bf, text="Hủy", command=d.destroy).pack(side="right")
        ttk.Button(bf, text="Tạo", style="Accent.TButton", command=ok).pack(side="right", padx=8)
        d.grab_set()

    # ============================================================ MÀN HÌNH 3: phòng chờ
    def show_waiting(self):
        self.phase = "waiting"
        self.clear()
        top = ttk.Frame(self.body, padding=(20, 16, 20, 8))
        top.pack(fill="x")
        ttk.Label(top, text=f"Phòng {self.room_id} · {self.room_name}", style="Title.TLabel").pack(side="left")
        ttk.Button(top, text="Rời phòng", command=self.do_leave_room).pack(side="right")

        mid = ttk.Frame(self.body, padding=(20, 8, 20, 8))
        mid.pack(fill="both", expand=True)
        self.wait_info = ttk.Label(mid, style="H2.TLabel")
        self.wait_info.pack(anchor="w", pady=(0, 10))
        ttk.Label(mid, text="Thí sinh trong phòng", style="Muted.TLabel").pack(anchor="w")
        self.member_box = tk.Listbox(mid, font=(FONT, 11), height=12, bg=C_CARD,
                                     highlightthickness=1, highlightbackground=C_BORDER,
                                     relief="flat", activestyle="none")
        self.member_box.pack(fill="both", expand=True, pady=6)
        bottom = ttk.Frame(self.body, padding=(20, 0, 20, 16))
        bottom.pack(fill="x")
        self.start_btn = ttk.Button(bottom, text="Bắt đầu thi", style="Accent.TButton",
                                    command=lambda: self.send(START, "", "START"))
        self.start_btn.pack(side="right")
        self.refresh_waiting()

    def refresh_waiting(self):
        if not hasattr(self, "member_box") or not self.member_box.winfo_exists():
            return
        everyone = ([self.owner] if self.owner else []) + \
            [m for m in [self.name] + self.members if m != self.owner]
        self.member_box.delete(0, "end")
        for m in everyone:
            tags = []
            if m == self.owner:
                tags.append("chủ phòng")
            if m == self.name:
                tags.append("bạn")
            self.member_box.insert("end", f"  {m}" + (f"   ({', '.join(tags)})" if tags else ""))
        me_owner = self.owner == self.name
        self.wait_info.configure(text="Bạn là chủ phòng: bấm \"Bắt đầu thi\" khi đủ người."
                                 if me_owner else "Đang chờ chủ phòng bắt đầu…")
        self.start_btn.configure(state="normal" if me_owner else "disabled")

    def do_leave_room(self):
        """Giao thức không có lệnh rời phòng riêng: QUIT (server đóng kết nối),
        rồi giao diện tự kết nối lại và HELLO cùng tên."""
        self.leaving_room = True
        if not self.send(QUIT, "", "QUIT"):
            self.leaving_room = False

    # ============================================================ MÀN HÌNH 4: làm bài
    def show_exam(self):
        self.clear()
        qs = self.paper["questions"]
        top = tk.Frame(self.body, bg=C_CARD, padx=20, pady=10,
                       highlightthickness=1, highlightbackground=C_BORDER)
        top.pack(fill="x")
        mode_text = "Thi" if self.mode == "EXAM" else "Luyện tập"
        tk.Label(top, bg=C_CARD, fg=C_TEXT, font=(FONT, 13, "bold"),
                 text=f"Phòng {self.room_id} {self.room_name} · Đề {self.paper['exam_id']} · {mode_text}"
                 ).pack(side="left")
        self.clock = tk.Label(top, bg=C_CARD, fg=C_ACCENT, font=(FONT, 22, "bold"))
        self.clock.pack(side="right")
        if self.mode != "EXAM":
            self.clock.configure(text="Không giới hạn giờ", font=(FONT, 12, "bold"), fg=C_MUTED)

        self.banner = tk.Label(self.body, bg=C_BAD_BG, fg=C_BAD, font=(FONT, 11, "bold"), pady=6)

        main = tk.Frame(self.body, bg=C_BG)
        main.pack(fill="both", expand=True, padx=16, pady=12)
        nav = tk.Frame(main, bg=C_BG)
        nav.pack(side="left", fill="y", padx=(0, 16))
        tk.Label(nav, text="Câu hỏi", bg=C_BG, fg=C_MUTED, font=(FONT, 9)).grid(
            row=0, column=0, columnspan=5, sticky="w")
        self.nav_buttons = []
        for i, q in enumerate(qs):
            b = tk.Button(nav, text=str(q["no"]), width=3, relief="flat", font=(FONT, 10, "bold"),
                          command=lambda i=i: self.goto(i))
            b.grid(row=1 + i // 5, column=i % 5, padx=2, pady=2)
            self.nav_buttons.append(b)
        legend = tk.Frame(nav, bg=C_BG)
        legend.grid(row=2 + len(qs) // 5, column=0, columnspan=5, sticky="w", pady=(12, 0))
        for color, text in [(C_OK_BG, "đã lưu"), (C_PENDING_BG, "đang lưu"), (C_CARD, "chưa làm")]:
            row = tk.Frame(legend, bg=C_BG)
            row.pack(anchor="w")
            tk.Label(row, bg=color, width=2, relief="solid", bd=1).pack(side="left", pady=1)
            tk.Label(row, text=text, bg=C_BG, fg=C_MUTED, font=(FONT, 9)).pack(side="left", padx=4)

        card = tk.Frame(main, bg=C_CARD, padx=24, pady=20,
                        highlightthickness=1, highlightbackground=C_BORDER)
        card.pack(side="left", fill="both", expand=True)
        self.q_title = tk.Label(card, bg=C_CARD, fg=C_MUTED, font=(FONT, 10, "bold"), anchor="w")
        self.q_title.pack(fill="x")
        self.q_text = tk.Label(card, bg=C_CARD, fg=C_TEXT, font=(FONT, 14), anchor="w",
                               justify="left", wraplength=560)
        self.q_text.pack(fill="x", pady=(6, 14))
        card.bind("<Configure>", lambda e: self.q_text.configure(wraplength=max(300, e.width - 60)))
        self.opt_buttons = []
        for k, letter in enumerate(CHOICES):
            b = tk.Button(card, anchor="w", justify="left", relief="flat", padx=14, pady=10,
                          font=(FONT, 12), bd=0, highlightthickness=1,
                          command=lambda letter=letter: self.choose(letter))
            b.pack(fill="x", pady=4)
            self.opt_buttons.append(b)
        self.feedback_label = tk.Label(card, bg=C_CARD, font=(FONT, 11, "bold"), anchor="w")
        self.feedback_label.pack(fill="x", pady=(10, 0))
        tk.Label(card, bg=C_CARD, fg=C_MUTED, font=(FONT, 9), anchor="w",
                 text="Phím tắt: A–D hoặc 1–4 để chọn đáp án, ← → để chuyển câu").pack(
            fill="x", side="bottom")

        bottom = tk.Frame(self.body, bg=C_BG)
        bottom.pack(fill="x", padx=16, pady=(0, 12))
        ttk.Button(bottom, text="← Câu trước", command=lambda: self.goto(self.current - 1)).pack(side="left")
        ttk.Button(bottom, text="Câu sau →", command=lambda: self.goto(self.current + 1)).pack(side="left", padx=8)
        self.progress = ttk.Label(bottom, style="Muted.TLabel")
        self.progress.pack(side="left", padx=16)
        self.submit_btn = ttk.Button(bottom, text="Nộp bài" if self.mode == "EXAM" else "Kết thúc luyện tập",
                                     style="Accent.TButton", command=self.do_submit)
        self.submit_btn.pack(side="right")
        self.answers_locked = False
        self.refresh_exam()

    def refresh_exam(self):
        if not hasattr(self, "opt_buttons") or not self.opt_buttons[0].winfo_exists():
            return
        qs = self.paper["questions"]
        if not qs:
            return
        self.current = max(0, min(self.current, len(qs) - 1))
        q = qs[self.current]
        no = q["no"]
        self.q_title.configure(text=f"CÂU {no} / {len(qs)}")
        self.q_text.configure(text=q["text"])
        chosen = self.answers.get(no)
        fb = self.feedback.get(no)
        for letter, b, opt in zip(CHOICES, self.opt_buttons, q["options"]):
            bg, fg, border = C_CARD, C_TEXT, C_BORDER
            if chosen == letter:
                bg, border = (C_SELECTED_BG if no in self.saved else C_PENDING_BG), C_ACCENT
            if fb is not None and self.mode == "PRACTICE":
                if letter == fb[1]:
                    bg, border = C_OK_BG, C_OK
                elif chosen == letter and not fb[0]:
                    bg, border = C_BAD_BG, C_BAD
            b.configure(text=f"{letter}.  {opt}", bg=bg, fg=fg, activebackground=bg,
                        highlightbackground=border, highlightcolor=border,
                        state="disabled" if self.answers_locked else "normal",
                        disabledforeground=C_MUTED)
        if self.mode == "PRACTICE" and fb is not None:
            self.feedback_label.configure(
                text="Đúng rồi!" if fb[0] else f"Chưa đúng – đáp án đúng là {fb[1]}",
                fg=C_OK if fb[0] else C_BAD)
        elif chosen and no not in self.saved:
            self.feedback_label.configure(text="Đang lưu…", fg=C_MUTED)
        elif chosen:
            self.feedback_label.configure(text=f"Đã lưu đáp án {chosen}", fg=C_OK)
        else:
            self.feedback_label.configure(text="", fg=C_MUTED)
        for i, (b, qq) in enumerate(zip(self.nav_buttons, qs)):
            n = qq["no"]
            bg = C_OK_BG if n in self.saved else (C_PENDING_BG if n in self.answers else C_CARD)
            if self.mode == "PRACTICE" and n in self.feedback and not self.feedback[n][0]:
                bg = C_BAD_BG
            b.configure(bg=bg, activebackground=bg,
                        relief="solid" if i == self.current else "flat", bd=2 if i == self.current else 1)
        self.progress.configure(text=f"Đã lưu {len(self.saved)}/{len(qs)} câu")

    def goto(self, i):
        if self.paper and 0 <= i < len(self.paper["questions"]):
            self.current = i
            self.refresh_exam()

    def choose(self, letter):
        if self.phase != "exam" or self.answers_locked or self.submitting:
            return
        no = self.paper["questions"][self.current]["no"]
        self.answers[no] = letter
        self.saved.discard(no)
        self.feedback.pop(no, None)
        self.send(ANSWER, f"{no} {letter}", "ANSWER")
        self.refresh_exam()

    def do_submit(self):
        if self.phase != "exam" or self.submitting:
            return
        total = len(self.paper["questions"])
        missing = total - len(self.saved)
        if self.mode == "EXAM":
            msg = "Nộp bài và kết thúc?"
            if missing:
                msg = f"Còn {missing}/{total} câu chưa trả lời (hoặc chưa lưu).\n" + msg
        else:
            msg = "Kết thúc luyện tập và xem kết quả?"
        if not messagebox.askyesno("Xác nhận", msg):
            return
        self.submitting = True
        self.send(SUBMIT, "", "SUBMIT")
        self.lock_answers("Đang nộp bài…")

    def lock_answers(self, text, banner=False):
        if not hasattr(self, "opt_buttons") or not self.opt_buttons[0].winfo_exists():
            if banner and hasattr(self, "banner_label") and self.banner_label.winfo_exists():
                self.banner_label.configure(text=text)
            return
        self.answers_locked = True
        self.set_status(text)
        if banner:
            self.show_banner(text)
        self.refresh_exam()

    def show_banner(self, text):
        if hasattr(self, "banner") and self.banner.winfo_exists():
            self.banner.configure(text=text)
            if not self.banner.winfo_ismapped():
                self.banner.pack(fill="x", after=self.body.winfo_children()[0])
        elif hasattr(self, "banner_label") and self.banner_label.winfo_exists():
            self.banner_label.configure(text=text)
        self.set_status(text)

    def update_clock(self, left):
        if hasattr(self, "clock") and self.clock.winfo_exists():
            self.clock.configure(text=f"{left // 60:02d}:{left % 60:02d}",
                                 fg=C_BAD if left <= WARN_SECONDS else C_ACCENT)

    def on_key(self, e):
        if self.phase != "exam":
            return
        if isinstance(e.widget, (tk.Entry, ttk.Entry)):
            return
        key = e.keysym.upper()
        if key in CHOICES:
            self.choose(key)
        elif key in ("1", "2", "3", "4"):
            self.choose(CHOICES[int(key) - 1])
        elif key in ("RIGHT", "NEXT"):
            self.goto(self.current + 1)
        elif key in ("LEFT", "PRIOR"):
            self.goto(self.current - 1)

    # ============================================================ MÀN HÌNH 5: kết quả
    def show_result(self, correct, total, how):
        self.clear()
        wrap = ttk.Frame(self.body)
        wrap.place(relx=0.5, rely=0.45, anchor="center")
        ttk.Label(wrap, text="Kết quả", style="Muted.TLabel", font=(FONT, 12)).pack()
        tk.Label(wrap, text=f"{correct}/{total}", bg=C_BG, fg=C_ACCENT,
                 font=(FONT, 56, "bold")).pack(pady=4)
        reason = {"SUBMITTED": "Bạn đã nộp bài.", "TIMEOUT": "Hết giờ: server đã tự thu bài từ các đáp án đã lưu."}
        ttk.Label(wrap, text=f"Đúng {correct} trên {total} câu. {reason.get(how, '')}",
                  font=(FONT, 12)).pack()
        ttk.Button(wrap, text="Về sảnh", style="Accent.TButton",
                   command=self.back_to_lobby).pack(pady=24)
        self.set_status("Đã có kết quả")

    def back_to_lobby(self):
        self.reset_room()
        if self.conn is None:                  # vào lại sau khi hết giờ rồi mất kết nối…
            self.connect_async("hello")
            return
        self.show_lobby()
        self.request_list()

    # ------------------------------------------------------------ đóng cửa sổ
    def on_close(self):
        if self.phase in ("exam", "reconnect") and self.mode == "EXAM":
            if not messagebox.askokcancel(
                    "Đóng chương trình?",
                    "Bài làm đã được lưu trên server và đồng hồ vẫn chạy.\n"
                    "Mở lại chương trình trước khi hết giờ để làm tiếp."):
                return
            if self.conn is not None:          # không gửi QUIT: QUIT là nộp bài luôn
                self.conn.close()
        elif self.conn is not None:
            try:
                self.conn.send(QUIT)
            except OSError:
                pass
            self.conn.close()
        self.destroy()


def main():
    host = sys.argv[1] if len(sys.argv) > 1 else "127.0.0.1"
    port = int(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2].isdigit() else 5600
    ExamApp(host, port).mainloop()


if __name__ == "__main__":
    main()
