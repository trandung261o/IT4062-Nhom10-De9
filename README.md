# Hệ thống Thi trắc nghiệm trực tuyến (IT4062 – Đề tài 9)

Bài tập lớn học phần **IT4062 – Lập trình mạng** (Học kỳ 20261 – Lớp `171150` – Trường CNTT&TT, Đại học Bách khoa Hà Nội).
- **Nhóm thực hiện:** Nhóm 10
- **Giảng viên hướng dẫn:** Hoàng Việt Dũng

## Thành viên & Phân công

| Thành viên | MSSV | Phụ trách chính |
| :--- | :---: | :--- |
| Lê Vương Khánh | 20204989 | Giao thức `EXAM/1`, đóng khung TCP, client dòng lệnh, giao diện Tkinter, `decode_pcap.py` |
| Trần Đình Dũng | 20215014 | Đề thi, quản lý phòng thi (`EXAM` / `PRACTICE`), đồng hồ server, chấm điểm, `loadtest.py` |
| Nguyễn Mạnh Linh | 20215079 | Server đa luồng, quản lý phiên, xử lý rớt mạng / `RESUME`, kiểm thử `test_exam.py`, `monitor.sh` |

## Tổng quan kỹ thuật

- **Mô hình:** Client–Server trên TCP, viết bằng C (`gcc -std=gnu11 -Wall -Wextra -pthread`), mỗi kết nối một luồng (`pthread`).
- **Giao thức `EXAM/1`:** Đóng khung `[LEN 4 byte (htonl)][TYPE 1 byte][PAYLOAD]`, kiểm tra `LEN <= 65536` trước khi đọc, gửi/nhận đủ byte (`send_all` / `recv_all`).
- **Chức năng chính:**
  - Chạy song song nhiều phòng thi (`EXAM`) và phòng luyện tập (`PRACTICE`).
  - Phát đề đồng thời khi chủ phòng `START`; đồng hồ thi do server giữ (`CLOCK_MONOTONIC` + `pthread_cond_timedwait`), tự thu bài khi hết giờ hoặc khi nộp sớm.
  - Phát hiện mất kết nối (`SO_RCVTIMEO` 30s + nhịp tim `TIME`), giữ nguyên đáp án và cho phép thí sinh quay lại làm tiếp bằng `RESUME`.
  - Hỗ trợ cả client dòng lệnh (`client.c`) và giao diện đồ họa Python Tkinter (`exam_gui.py`).

## Cấu trúc mã nguồn

```text
.
├── proto.h / proto.c       # Hằng số giao thức EXAM/1, send_all, recv_all, đóng khung
├── session.h / session.c   # Quản lý phiên client, bảng tên, đếm tham chiếu, gửi an toàn
├── exam.h / exam.c         # Đọc file đề, dựng nội dung PAPER, chấm điểm
├── room.h / room.c         # Quản lý phòng thi, luồng hẹn giờ, giữ bài offline & RESUME
├── server.c                # Vòng accept, luồng phục vụ client, bảng lệnh
├── client.c                # Client dòng lệnh đa luồng
├── exam_gui.py             # Giao diện đồ họa (Python Tkinter)
├── mo_2_cua_so.bat         # Mở nhanh 2 cửa sổ giao diện trên Windows
├── Makefile                # Biên dịch server và client (0 warning)
├── exams/e1.txt            # Bộ đề trắc nghiệm mẫu
└── test_exam.py, loadtest.py, test_gui.py, decode_pcap.py, monitor.sh, demo_phien.sh
```

## Biên dịch và chạy

### 1. Biên dịch (Ubuntu / Linux)
```bash
sudo apt install -y build-essential python3 python3-tk
make
```
Xóa file biên dịch: `make clean`.

### 2. Khởi chạy Server
```bash
./server 5600 exams
```
Dừng server an toàn bằng `Ctrl + C`.

### 3. Kết nối Client
- **Client dòng lệnh (Linux):**
  ```bash
  ./client 127.0.0.1 5600
  ```
- **Giao diện đồ họa (Windows hoặc Linux):**
  ```bash
  python exam_gui.py <IP_server> 5600
  ```
  *(Trên Windows có thể sửa IP trong `mo_2_cua_so.bat` rồi chạy để mở nhanh 2 cửa sổ chủ phòng & thí sinh).*

## Kiểm thử nhanh

```bash
# 27 kịch bản chức năng (tự khởi chạy server riêng)
ulimit -n 4096
python3 test_exam.py --run ./server --full

# Kiểm thử tải & độ bền (cần server đang chạy ở cổng 5600)
python3 loadtest.py 5600 --pid $(pgrep -x server)

# Kiểm thử giao diện trên màn hình ảo (cần server ở cổng 5622)
xvfb-run -a python3 test_gui.py . 5622 anh_gui
```
