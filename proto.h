/*
 * proto.h - Hằng số, mã thông điệp, mã lỗi và chuỗi của giao thức EXAM/1.
 * Mọi giá trị của giao thức chỉ khai báo một lần tại đây, dùng chung cho
 * server và client.
 */
#ifndef PROTO_H
#define PROTO_H

#include <pthread.h>
#include <stddef.h>
#include <stdint.h>
#include <sys/types.h>

/* ---------- Đóng khung ---------- */
#define HEADER_SIZE      5      /* LEN (4 byte) + TYPE (1 byte) */
#define LEN_FIELD_SIZE   4
#define TYPE_OFFSET      4
#define MAX_PAYLOAD      65536  /* LEN hợp lệ: 0..MAX_PAYLOAD */

/* ---------- Giới hạn hệ thống ---------- */
#define MAX_QUESTIONS    50
#define MAX_ROOMS        64
#define MAX_MEMBERS      200
#define MAX_CLIENTS      512
#define NAME_MAX_LEN     16     /* tên người dùng, tên phòng, mã đề */
#define EXAM_MIN_SECONDS 10
#define EXAM_MAX_SECONDS 7200
#define PRACTICE_SECONDS 0      /* PRACTICE: không giới hạn giờ */
#define PORT_MIN         1
#define PORT_MAX         65535
#define SEND_TIMEOUT_SEC 3      /* SO_SNDTIMEO trên socket kết nối */
#define IDLE_TIMEOUT_SEC 30     /* SO_RCVTIMEO trên server: đang thi mà im lặng quá
                                   30 s thì coi như rớt mạng (Lec05, slide 34) */
#define HEARTBEAT_SEC    10     /* client đang thi gửi TIME ít nhất mỗi 10 s */
#define RESULT_KEEP_SEC  600    /* giữ RESULT của người rớt mạng bị thu bài 10 phút */
#define SHORT_MSG_LEN    64     /* đủ cho mọi payload ngắn (OK, EVENT, RESULT...) */

/* ---------- Loại thông điệp ---------- */
enum msg_type {
    /* Client -> Server */
    MSG_HELLO     = 0x01,
    MSG_LIST      = 0x02,
    MSG_CREATE    = 0x03,
    MSG_JOIN      = 0x04,
    MSG_START     = 0x05,
    MSG_ANSWER    = 0x06,
    MSG_SUBMIT    = 0x07,
    MSG_TIME      = 0x08,
    MSG_QUIT      = 0x09,
    MSG_RESUME    = 0x0A,   /* vào lại phòng thi sau khi rớt mạng */
    /* Server -> Client */
    MSG_OK        = 0x81,
    MSG_ERR       = 0x82,
    MSG_ROOMS     = 0x83,
    MSG_PAPER     = 0x84,
    MSG_EVENT     = 0x85,
    MSG_ANS_ACK   = 0x86,
    MSG_RESULT    = 0x87,
    MSG_TIME_LEFT = 0x88,
    MSG_ANSWERS   = 0x89    /* đáp án đã lưu, gửi khi RESUME */
};

/* ---------- Mã lỗi (SPEC mục 6) ---------- */
enum err_code {
    ERR_SYNTAX       = 100,
    ERR_UNKNOWN_TYPE = 101,
    ERR_TOO_BIG      = 102,
    ERR_BAD_STATE    = 103,
    ERR_BUSY         = 104,
    ERR_NAME         = 200,
    ERR_NO_ROOM      = 201,
    ERR_CANNOT_JOIN  = 202,
    ERR_NOT_OWNER    = 203,
    ERR_NO_EXAM      = 204,
    ERR_BAD_PARAM    = 205,
    ERR_BAD_ANSWER   = 206,
    ERR_FINISHED     = 207,
    ERR_NO_RESUME    = 208
};

/* ---------- Chuỗi giao thức ---------- */
#define STR_WELCOME          "WELCOME"
#define STR_STARTED          "STARTED"
#define STR_BYE              "BYE"
#define STR_MODE_EXAM        "EXAM"
#define STR_MODE_PRACTICE    "PRACTICE"
#define STR_STATE_WAITING    "WAITING"
#define STR_STATE_RUNNING    "RUNNING"
#define STR_STATE_FINISHED   "FINISHED"
#define STR_EVENT_JOINED     "JOINED"
#define STR_EVENT_LEFT       "LEFT"
#define STR_EVENT_OWNER      "OWNER"
#define STR_RESUMED          "RESUMED"
#define STR_ACK_SAVED        "SAVED"
#define STR_ACK_CORRECT      "CORRECT"
#define STR_ACK_WRONG        "WRONG"
#define STR_RESULT_SUBMITTED "SUBMITTED"
#define STR_RESULT_TIMEOUT   "TIMEOUT"

#define FIELD_SEP    ' '    /* ngăn cách trường trong một dòng */
#define LINE_SEP     '\n'   /* ngăn cách dòng trong payload */
#define PAPER_SEP    '|'    /* ngăn cách trường trong dòng câu hỏi */
#define CHOICE_FIRST 'A'
#define CHOICE_LAST  'D'
#define NO_ANSWER    '\0'   /* thí sinh chưa trả lời câu này */

/* ---------- Kết quả của recv_msg ---------- */
#define RECV_OK      1
#define RECV_CLOSED  0      /* đối phương đóng kết nối (recv trả 0) */
#define RECV_ERROR   (-1)   /* lỗi hệ thống (recv trả -1) */
#define RECV_TOO_BIG (-2)   /* LEN > MAX_PAYLOAD */
#define RECV_IDLE    (-3)   /* hết SO_RCVTIMEO khi CHƯA nhận byte nào của khung */

/**
 * @function send_all: Gửi đủ len byte, lặp lại khi send() gửi thiếu hoặc bị
 * ngắt bởi tín hiệu (EINTR). Dùng cờ MSG_NOSIGNAL để SIGPIPE không giết
 * tiến trình.
 *
 * @param fd: Socket đã kết nối.
 * @param buf: Con trỏ tới dữ liệu cần gửi.
 * @param len: Số byte cần gửi.
 *
 * @return: 0 nếu gửi đủ.
 *          -1 nếu send() lỗi (errno giữ mã lỗi).
 */
int send_all(int fd, const void *buf, size_t len);

/**
 * @function recv_all: Nhận đủ len byte (len > 0), lặp lại khi recv() trả
 * thiếu hoặc bị ngắt bởi tín hiệu (EINTR).
 *
 * @param fd: Socket đã kết nối.
 * @param buf: Bộ đệm nhận, dài ít nhất len byte.
 * @param len: Số byte cần nhận, phải lớn hơn 0.
 *
 * @return: len nếu nhận đủ.
 *          0 nếu đối phương đóng kết nối trước khi đủ len byte.
 *          -1 nếu recv() lỗi (errno giữ mã lỗi).
 */
ssize_t recv_all(int fd, void *buf, size_t len);

/**
 * @function send_msg: Dựng một khung (header 5 byte + payload) trong một bộ
 * đệm và gửi bằng một lần gọi send_all.
 *
 * @param fd: Socket đã kết nối.
 * @param type: Mã loại thông điệp (enum msg_type).
 * @param payload: Con trỏ tới payload, có thể NULL khi len bằng 0.
 * @param len: Độ dài payload, không vượt quá MAX_PAYLOAD.
 *
 * @return: 0 nếu gửi đủ.
 *          -1 nếu len quá lớn, hết bộ nhớ hoặc send() lỗi.
 */
int send_msg(int fd, uint8_t type, const char *payload, size_t len);

/**
 * @function recv_msg: Nhận một khung: đủ 5 byte header, kiểm tra LEN, rồi
 * đủ LEN byte payload. Payload được kết thúc bằng '\0'.
 *
 * @param fd: Socket đã kết nối.
 * @param type: Nơi ghi mã loại thông điệp nhận được.
 * @param buf: Bộ đệm payload.
 * @param cap: Kích thước bộ đệm, cần ít nhất MAX_PAYLOAD + 1.
 * @param len: Nơi ghi độ dài payload.
 *
 * Byte đầu tiên của header được đọc riêng: nếu socket có SO_RCVTIMEO và hết
 * giờ trước khi có byte nào thì luồng byte vẫn còn đồng bộ (RECV_IDLE, người
 * gọi có thể đọc tiếp). Hết giờ giữa khung thì luồng byte đã hỏng (RECV_ERROR).
 *
 * @return: RECV_OK nếu nhận đủ một khung.
 *          RECV_CLOSED nếu đối phương đóng kết nối (kể cả giữa khung).
 *          RECV_ERROR nếu recv() lỗi, kể cả hết SO_RCVTIMEO giữa khung.
 *          RECV_TOO_BIG nếu LEN lớn hơn MAX_PAYLOAD hoặc không vừa bộ đệm.
 *          RECV_IDLE nếu hết SO_RCVTIMEO khi chưa nhận byte nào.
 */
int recv_msg(int fd, uint8_t *type, char *buf, size_t cap, uint32_t *len);

/**
 * @function proto_err_text: Tra mô tả ngắn của một mã lỗi.
 *
 * @param code: Mã lỗi (enum err_code).
 *
 * @return: Chuỗi mô tả hằng, không bao giờ NULL.
 */
const char *proto_err_text(int code);

/**
 * @function proto_type_name: Tra tên của một mã loại thông điệp, dùng khi in
 * log.
 *
 * @param type: Mã loại thông điệp.
 *
 * @return: Tên thông điệp, hoặc "UNKNOWN" nếu mã lạ.
 */
const char *proto_type_name(uint8_t type);

/**
 * @function proto_valid_name: Kiểm tra một tên (người dùng, phòng, mã đề) có
 * 1..NAME_MAX_LEN ký tự thuộc [A-Za-z0-9_].
 *
 * @param name: Chuỗi cần kiểm tra.
 *
 * @return: 1 nếu hợp lệ.
 *          0 nếu không hợp lệ.
 */
int proto_valid_name(const char *name);

/**
 * @function proto_split: Tách chuỗi tại chỗ theo một ký tự ngăn cách. Mỗi ký
 * tự ngăn cách được thay bằng '\0'.
 *
 * @param text: Chuỗi cần tách, bị sửa đổi.
 * @param sep: Ký tự ngăn cách.
 * @param fields: Mảng nhận con trỏ tới từng trường.
 * @param max_fields: Số phần tử của mảng fields.
 *
 * @return: Số trường (0 nếu chuỗi rỗng).
 *          -1 nếu có trường rỗng hoặc nhiều hơn max_fields trường.
 */
int proto_split(char *text, char sep, char **fields, int max_fields);

/**
 * @function proto_parse_int: Đọc một số nguyên thập phân không dấu, toàn bộ
 * chuỗi phải là chữ số, giá trị nằm trong [min, max].
 *
 * @param text: Chuỗi cần đọc.
 * @param min: Giá trị nhỏ nhất cho phép.
 * @param max: Giá trị lớn nhất cho phép.
 * @param out: Nơi ghi giá trị đọc được.
 *
 * @return: 0 nếu thành công.
 *          -1 nếu chuỗi không phải số, tràn số hoặc ngoài khoảng.
 */
int proto_parse_int(const char *text, long min, long max, long *out);

/**
 * @function mutex_lock: Khóa mutex; lỗi khóa là lỗi lập trình nên in thông
 * báo và dừng chương trình (abort) thay vì chạy tiếp với dữ liệu không được
 * bảo vệ.
 *
 * @param mu: Mutex cần khóa.
 *
 * @return: Không có.
 */
void mutex_lock(pthread_mutex_t *mu);

/**
 * @function mutex_unlock: Mở khóa mutex; lỗi thì in thông báo và abort.
 *
 * @param mu: Mutex cần mở.
 *
 * @return: Không có.
 */
void mutex_unlock(pthread_mutex_t *mu);

#endif /* PROTO_H */
