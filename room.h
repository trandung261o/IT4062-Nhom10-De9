/*
 * room.h - Bảng phòng thi, trạng thái phòng, đồng hồ do server giữ.
 *
 * Bảng phòng là mảng tĩnh MAX_ROOMS ô, mutex và biến điều kiện của mỗi ô
 * được khởi tạo một lần và không bao giờ bị hủy, nên con trỏ tới ô luôn hợp
 * lệ. Một ô được "dùng lại" cho phòng mới với id mới; mọi thao tác đều so id
 * để không nhầm phòng cũ với phòng mới.
 *
 * Các hàm room_xxx tự gửi phản hồi thành công (và thông điệp đẩy tới thành
 * viên khác) sau khi đã mở khóa. Khi trả mã lỗi khác 0, chưa có gì được gửi
 * cho người yêu cầu; người gọi gửi ERR với mã đó.
 */
#ifndef ROOM_H
#define ROOM_H

#include "exam.h"
#include "session.h"

typedef enum {
    ROOM_MODE_EXAM = 0,
    ROOM_MODE_PRACTICE
} room_mode_t;

typedef enum {
    ROOM_WAITING = 0,
    ROOM_RUNNING,
    ROOM_FINISHED
} room_state_t;

typedef enum {
    LEAVE_QUIT = 0,         /* client gửi QUIT: rời hẳn, đang thi thì chấm luôn */
    LEAVE_DISCONNECT        /* mất kết nối: đang thi thì chỉ chuyển sang offline */
} leave_reason_t;

#define ROOM_LINE_MAX 64                            /* một dòng của ROOMS */
#define ROOMS_BUF_LEN (MAX_ROOMS * ROOM_LINE_MAX)

/**
 * @function room_init_all: Khởi tạo mutex và biến điều kiện (đồng hồ
 * CLOCK_MONOTONIC) cho mọi ô phòng. Gọi một lần trong main.
 *
 * @return: 0 nếu thành công.
 *          -1 nếu lỗi khởi tạo.
 */
int room_init_all(void);

/**
 * @function room_list: Dựng payload ROOMS, mỗi phòng một dòng
 * "<room_id> <mode> <state> <members> <room_name>".
 *
 * @param buf: Bộ đệm nhận payload.
 * @param cap: Kích thước bộ đệm.
 *
 * @return: Độ dài payload (0 nếu không có phòng).
 */
int room_list(char *buf, size_t cap);

/**
 * @function room_create: Tạo phòng mới, người tạo vào phòng và làm chủ phòng.
 * Gửi OK <room_id>; với PRACTICE gửi thêm PAPER.
 *
 * @param s: Phiên người tạo (đang ở LOBBY).
 * @param mode: Chế độ phòng.
 * @param exam: Đề đã nạp; được sao chép vào phòng.
 * @param seconds: Thời lượng (EXAM) hoặc PRACTICE_SECONDS.
 * @param name: Tên phòng đã kiểm tra.
 *
 * @return: 0 nếu thành công.
 *          ERR_BUSY nếu bảng phòng đầy hoặc hết bộ nhớ.
 *          ERR_NO_EXAM nếu không dựng được PAPER.
 */
int room_create(session_t *s, room_mode_t mode, const exam_t *exam,
                int seconds, const char *name);

/**
 * @function room_join: Vào phòng. Gửi OK <room_id> (PRACTICE thêm PAPER) và
 * đẩy EVENT JOINED tới các thành viên khác.
 *
 * @param s: Phiên (đang ở LOBBY).
 * @param room_id: Id phòng.
 *
 * @return: 0 nếu thành công.
 *          ERR_NO_ROOM, ERR_CANNOT_JOIN hoặc ERR_BUSY nếu thất bại.
 */
int room_join(session_t *s, int room_id);

/**
 * @function room_start: Chủ phòng bắt đầu thi. Gửi OK STARTED, khởi động
 * luồng hẹn giờ, đẩy PAPER tới mọi thành viên.
 *
 * @param s: Phiên chủ phòng.
 *
 * @return: 0 nếu thành công.
 *          ERR_BAD_STATE, ERR_NOT_OWNER hoặc ERR_BUSY nếu thất bại.
 */
int room_start(session_t *s);

/**
 * @function room_answer: Lưu đáp án một câu, gửi ANS_ACK.
 *
 * @param s: Phiên thí sinh.
 * @param q_no: Số thứ tự câu, đánh số từ 1.
 * @param choice: 'A'..'D'.
 *
 * @return: 0 nếu thành công.
 *          ERR_BAD_STATE, ERR_FINISHED hoặc ERR_BAD_ANSWER nếu thất bại.
 */
int room_answer(session_t *s, int q_no, char choice);

/**
 * @function room_submit: Nộp bài, chấm, gửi RESULT ... SUBMITTED, phiên trở
 * về LOBBY.
 *
 * @param s: Phiên thí sinh.
 *
 * @return: 0 nếu thành công.
 *          ERR_BAD_STATE hoặc ERR_FINISHED nếu thất bại.
 */
int room_submit(session_t *s);

/**
 * @function room_time: Gửi TIME_LEFT với số giây còn lại (PRACTICE: 0).
 *
 * @param s: Phiên thí sinh.
 *
 * @return: 0 nếu thành công.
 *          ERR_BAD_STATE hoặc ERR_FINISHED nếu thất bại.
 */
int room_time(session_t *s);

/**
 * @function room_leave: Rời phòng do QUIT hoặc mất kết nối. Không làm gì nếu
 * phiên không ở phòng nào.
 *  - WAITING và PRACTICE: xóa khỏi phòng, đẩy EVENT LEFT; chủ phòng rời phòng
 *    WAITING thì người vào sớm nhất lên thay, đẩy thêm EVENT OWNER <tên>.
 *  - EXAM RUNNING + LEAVE_QUIT: chấm từ đáp án đã lưu.
 *  - EXAM RUNNING + LEAVE_DISCONNECT: chuyển sang offline, giữ đáp án, chờ
 *    RESUME; hết giờ thì luồng hẹn giờ chấm.
 *
 * @param s: Phiên.
 * @param reason: LEAVE_QUIT hoặc LEAVE_DISCONNECT.
 *
 * @return: Không có.
 */
void room_leave(session_t *s, leave_reason_t reason);

/**
 * @function room_resume: RESUME: gắn phiên (CONNECTED, đã có tên) vào chỗ của
 * thí sinh cùng tên đang offline trong phòng EXAM đang thi. Gửi OK RESUMED,
 * PAPER (số giây còn lại thật) và ANSWERS (đáp án đã lưu). Nếu bài đã bị thu
 * do hết giờ thì gửi RESULT ... TIMEOUT và phiên về LOBBY.
 *
 * @param s: Phiên.
 * @param room_id: Id phòng.
 *
 * @return: 0 nếu thành công.
 *          ERR_NO_RESUME nếu không có chỗ offline nào khớp (không có phòng,
 *          không có tên, người đó đang online, đã nộp/QUIT, phòng không phải
 *          EXAM đang thi) và không có kết quả nào được giữ lại.
 *          ERR_BUSY nếu hết bộ nhớ.
 */
int room_resume(session_t *s, int room_id);

/**
 * @function room_is_running_exam: Kiểm tra phiên đang làm bài trong phòng EXAM
 * đang thi (chưa được chấm). Dùng khi hết SO_RCVTIMEO.
 *
 * @param s: Phiên.
 *
 * @return: 1 nếu đang làm bài.
 *          0 nếu không.
 */
int room_is_running_exam(session_t *s);

/**
 * @function room_name_reserved: Kiểm tra một tên đang được giữ chỗ bởi thí sinh
 * offline trong phòng thi đang chạy (HELLO tên này phải bị từ chối).
 *
 * @param name: Tên cần kiểm tra.
 *
 * @return: 1 nếu đang được giữ chỗ.
 *          0 nếu không.
 */
int room_name_reserved(const char *name);

#endif /* ROOM_H */
