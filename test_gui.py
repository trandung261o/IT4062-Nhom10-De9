"""
test_gui.py - Kiểm thử tự động giao diện exam_gui.py: chạy 3 kịch bản, kiểm tra
trạng thái bên trong giao diện và chụp màn hình từng bước.

Cần Linux có màn hình ảo Xvfb, ImageMagick (lệnh import) và python3-tk:
    sudo apt install -y xvfb imagemagick python3-tk
    ./server 5622 exams &
    mkdir -p anh_gui
    xvfb-run -a -s "-screen 0 980x660x24" python3 test_gui.py . 5622 anh_gui

Kịch bản 1: đăng nhập, tạo phòng thi, có người vào, bắt đầu, trả lời 3 câu,
            mất kết nối giữa giờ -> tự RESUME, 3 đáp án được tô lại.
Kịch bản 2: đóng chương trình giữa giờ, mở lại -> nút "Làm tiếp bài thi",
            làm tiếp, nộp, điểm đúng.
Kịch bản 3: luyện tập (đúng/sai ngay); vào phòng chờ của người khác, chủ
            phòng rời -> mình thành chủ phòng; thi 12 s, tự thu bài khi hết giờ.
"""
import os
import socket
import struct
import subprocess
import sys
import time

sys.path.insert(0, sys.argv[1])          # thư mục chứa exam_gui.py
PORT = int(sys.argv[2])
SHOTS = sys.argv[3]
import exam_gui as G  # noqa: E402

LOG = []
FAILS = []
ASKED = []


def log(msg):
    LOG.append(msg)
    print(msg, flush=True)


# messagebox tự trả lời trong kiểm thử
for fn in ("showerror", "showwarning", "showinfo"):
    setattr(G.messagebox, fn, lambda title, msg, **k: ASKED.append((title, msg)))
G.messagebox.askyesno = lambda title, msg, **k: ASKED.append((title, msg)) or True
G.messagebox.askokcancel = lambda title, msg, **k: ASKED.append((title, msg)) or True
G.RESUME_FILE = os.path.join(SHOTS, "resume.json")


# ---------------------------------------------------------------- client phụ (socket thô)
class Raw:
    def __init__(self, name):
        self.s = socket.create_connection(("127.0.0.1", PORT))
        self.s.settimeout(5)
        self.send(G.HELLO, name)
        assert self.recv() == (G.OK, "WELCOME")

    def send(self, t, p=""):
        b = p.encode()
        self.s.sendall(struct.pack("!IB", len(b), t) + b)

    def recv(self):
        def ex(n):
            buf = b""
            while len(buf) < n:
                c = self.s.recv(n - len(buf))
                assert c, "closed"
                buf += c
            return buf
        n, t = struct.unpack("!IB", ex(5))
        return t, ex(n).decode()

    def until(self, t):
        while True:
            m = self.recv()
            if m[0] == t:
                return m[1]


def shot(name):
    path = os.path.join(SHOTS, f"{name}.png")
    subprocess.run(["import", "-window", "root", path], check=True)
    log(f"  [ảnh] {name}.png")


def check(cond, what):
    log(("  OK   " if cond else "  FAIL ") + what)
    if not cond:
        FAILS.append(what)


# ---------------------------------------------------------------- bộ chạy kịch bản
def run(app, script):
    gen = script(app)
    state = {"wait": None, "until": 0}

    def step():
        try:
            w = state["wait"]
            if w is not None:
                cond, deadline, what = w
                if not cond():
                    if time.time() < deadline:
                        app.after(100, step)
                        return
                    check(False, f"chờ: {what}")
                state["wait"] = None
            item = next(gen)
            if isinstance(item, (int, float)):
                app.after(int(item * 1000), step)
            else:                               # (điều kiện, timeout, mô tả)
                cond, timeout, what = item
                state["wait"] = (cond, time.time() + timeout, what)
                app.after(100, step)
        except StopIteration:
            app.after(200, app.destroy)
        except Exception as e:  # noqa: BLE001
            check(False, f"lỗi kịch bản: {type(e).__name__}: {e}")
            app.after(200, app.destroy)
    app.after(500, step)
    app.mainloop()


def new_app():
    app = G.ExamApp("127.0.0.1", PORT)
    app.geometry("980x660+0+0")
    return app


# ---------------------------------------------------------------- kịch bản 1: thi + rớt mạng
ctx = {}


def scenario_exam(app):
    log("== Kịch bản 1: tạo phòng thi, làm bài, rớt mạng, vào lại")
    shot("01_dang_nhap")
    helper = Raw("helper1")                    # có sẵn vài phòng trong sảnh
    helper.send(G.CREATE, "PRACTICE e1 0 luyen_tap")
    helper.until(G.OK)
    ctx["helper"] = helper
    app.v_name.set("an")
    app.do_login()
    yield (lambda: app.phase == "lobby" and app.rooms, 5, "vào sảnh, có danh sách phòng")
    yield 0.4
    shot("02_sanh")
    app.open_create_dialog()
    yield 0.5
    shot("03_tao_phong")
    for w in app.winfo_children():
        if isinstance(w, G.tk.Toplevel):
            w.destroy()
    app.reset_room()
    app.mode, app.room_name = "EXAM", "phong1"
    app.send(G.CREATE, "EXAM e1 120 phong1", "CREATE")
    yield (lambda: app.phase == "waiting", 5, "vào phòng chờ")
    binh = Raw("binh")
    binh.send(G.JOIN, app.room_id)
    ctx["binh"] = binh
    yield (lambda: "binh" in app.members, 5, "thấy binh vào phòng")
    binh.until(G.OK)
    yield 0.3
    shot("04_phong_cho_chu_phong")
    check(str(app.start_btn.cget("state")) == "normal", "chủ phòng thấy nút Bắt đầu")
    app.send(G.START, "", "START")
    yield (lambda: app.phase == "exam", 5, "nhận đề")
    binh.until(G.PAPER)                          # binh nộp ngay (client thô không có nhịp tim)
    binh.send(G.SUBMIT)
    binh.until(G.RESULT)
    for q, ch in [(1, "B"), (2, "A"), (3, "B")]:
        app.goto(q - 1)
        app.choose(ch)
    app.goto(1)
    yield (lambda: app.saved == {1, 2, 3}, 5, "3 câu được server xác nhận")
    yield 0.4
    shot("05_lam_bai")
    check(app.clock.cget("text") in ("02:00", "01:59", "01:58", "01:57"),
          f"đồng hồ chạy ({app.clock.cget('text')})")

    log("-- rớt mạng: chương trình mất socket đột ngột (server nhận FIN, recv trả 0)")
    app.conn.sock.shutdown(socket.SHUT_RDWR)
    yield (lambda: app.phase == "reconnect", 3, "chuyển sang kết nối lại")
    shot("06_mat_ket_noi")
    t_lost = time.time()
    yield (lambda: app.phase == "exam" and app.saved == {1, 2, 3}, 15, "RESUME, khôi phục 3 đáp án")
    log(f"  vào lại sau {time.time() - t_lost:.1f}s")
    yield 0.4
    shot("07_da_vao_lai")
    check(app.answers == {1: "B", 2: "A", 3: "B"}, f"đáp án sau RESUME: {app.answers}")
    log("-- đóng cửa sổ giữa giờ (không QUIT)")
    app.phase = "login"                          # như on_close: đóng socket, không gửi QUIT
    app.conn.close()


def scenario_reopen(app):
    log("== Kịch bản 2: đóng cửa sổ giữa giờ, mở lại chương trình")
    yield 0.5
    check(app.load_resume_file() is not None, "có file nhớ phòng đang thi")
    shot("08_mo_lai_co_nut_lam_tiep")
    t0 = time.time()
    app.do_resume_saved(app.load_resume_file())
    yield 0.05
    shot("08b_dang_vao_lai")
    yield (lambda: app.phase == "exam" and len(app.saved) == 3, 40, "làm tiếp sau khi mở lại")
    log(f"  làm tiếp sau {time.time() - t0:.1f}s")
    app.goto(3)
    app.choose("C")
    yield (lambda: 4 in app.saved, 5, "câu 4 được lưu")
    app.do_submit()
    yield (lambda: app.phase == "result", 5, "có kết quả")
    yield 0.3
    shot("09_ket_qua")
    # e1: BCBCCBCBBC -> 1 B đúng, 2 A sai, 3 B đúng, 4 C đúng
    check(any("3/10" in str(w.cget("text")) for w in app.body.winfo_children()[0].winfo_children()
              if isinstance(w, G.tk.Label)), "điểm 3/10")
    check(app.load_resume_file() is None, "xóa file nhớ sau khi có kết quả")
    app.back_to_lobby()
    yield (lambda: app.phase == "lobby", 5, "về sảnh")


def scenario_practice_and_owner(app):
    log("== Kịch bản 3: luyện tập; phòng chờ khi không phải chủ phòng; hết giờ")
    app.v_name.set("chi")
    app.do_login()
    yield (lambda: app.phase == "lobby" and app.rooms, 5, "vào sảnh")
    helper = ctx["helper"]
    rid = next(r["id"] for r in app.rooms if r["mode"] == "PRACTICE")
    app.tree.selection_set(rid)
    app.do_join()
    yield (lambda: app.phase == "exam" and app.mode == "PRACTICE", 5, "vào phòng luyện tập")
    app.choose("A")                              # câu 1 đúng là B
    yield (lambda: 1 in app.feedback, 5, "phản hồi đúng/sai")
    app.goto(1)
    app.choose("C")                              # câu 2 đúng là C
    yield (lambda: 2 in app.feedback, 5, "phản hồi câu 2")
    app.goto(0)
    yield 0.3
    shot("10_luyen_tap_sai")
    check(app.feedback[1] == (False, "B") and app.feedback[2][0], f"feedback {app.feedback}")
    app.do_submit()
    yield (lambda: app.phase == "result", 5, "kết quả luyện tập")
    app.back_to_lobby()
    yield (lambda: app.phase == "lobby", 5, "về sảnh")

    owner = Raw("dung")
    owner.send(G.CREATE, "EXAM e1 12 phong_ngan")
    rid2 = owner.until(G.OK)
    yield (lambda: any(r["id"] == rid2 for r in app.rooms), 6, "thấy phòng mới")
    app.tree.selection_set(rid2)
    app.do_join()
    yield (lambda: app.phase == "waiting" and app.owner == "dung", 5, "phòng chờ, biết chủ phòng")
    yield 0.3
    shot("11_phong_cho_thi_sinh")
    check(str(app.start_btn.cget("state")) == "disabled", "thí sinh không bấm được Bắt đầu")
    owner.send(G.QUIT)                           # chủ phòng rời: chi lên thay
    yield (lambda: app.owner == "chi", 5, "nhận EVENT OWNER")
    check(str(app.start_btn.cget("state")) == "normal", "chủ phòng mới bấm được Bắt đầu")
    app.send(G.START, "", "START")
    yield (lambda: app.phase == "exam", 5, "bắt đầu thi 12 s")
    app.choose("B")
    t0 = time.time()
    yield (lambda: app.phase == "exam" and app.clock.cget("text") <= "00:05", 12, "đồng hồ đỏ")
    shot("12_sap_het_gio")
    yield (lambda: app.phase == "result", 15, "tự thu bài khi hết giờ")
    log(f"  hết giờ sau {time.time() - t0:.1f}s")
    yield 0.3
    shot("13_het_gio")


if __name__ == "__main__":
    app = new_app()
    run(app, scenario_exam)
    app2 = new_app()                             # mở lại chương trình
    run(app2, scenario_reopen)
    app3 = new_app()
    run(app3, scenario_practice_and_owner)
    log(f"\nHộp thoại đã hiện: {ASKED}")
    log(f"KẾT QUẢ: {'PASS' if not FAILS else 'FAIL ' + str(FAILS)}")
    sys.exit(1 if FAILS else 0)
