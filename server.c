/*
 * server.c - Server thi trắc nghiệm EXAM/1.
 * Mô hình: luồng chính chỉ accept(); mỗi client một luồng (pthread, detached).
 * Mất kết nối khi đang thi (recv trả 0/lỗi, hoặc im lặng quá IDLE_TIMEOUT_SEC
 * theo SO_RCVTIMEO) thì thí sinh chỉ chuyển sang offline; RESUME để làm tiếp.
 *
 * Cách chạy: ./server <port> <thư mục đề>
 */
#include <arpa/inet.h>
#include <errno.h>
#include <netinet/in.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <unistd.h>

#include "exam.h"
#include "proto.h"
#include "room.h"
#include "session.h"

#define LISTEN_BACKLOG    128
#define ACCEPT_RETRY_SEC  1             /* chờ 1 s khi accept hết fd (EMFILE) */
#define LOG_PAYLOAD_MAX   60            /* log chỉ in 60 byte đầu payload */
#define ARG_PORT          1             /* ./server <port> <thư mục đề> */
#define ARG_EXAM_DIR      2
#define ARG_COUNT         3

/* Vị trí các trường trong payload CREATE: <mode> <exam_id> <seconds> <room_name> */
enum { CREATE_MODE, CREATE_EXAM_ID, CREATE_SECONDS, CREATE_ROOM_NAME, CREATE_FIELDS };
/* Vị trí các trường trong payload ANSWER: <q_no> <A|B|C|D> */
enum { ANSWER_Q_NO, ANSWER_CHOICE, ANSWER_FIELDS };
/* Vị trí các trường trong payload RESUME: <room_id> <name> */
enum { RESUME_ROOM_ID, RESUME_NAME, RESUME_FIELDS };
#define ASCII_SPACE       0x20
#define ASCII_DEL         0x7F

#define HANDLER_CONTINUE  0
#define HANDLER_CLOSE     1

#define STATE_BIT(st)     (1u << (st))
#define ANY_NAMED_STATE   (STATE_BIT(SESS_LOBBY) | STATE_BIT(SESS_IN_ROOM))
#define ANY_STATE         (STATE_BIT(SESS_CONNECTED) | ANY_NAMED_STATE)

typedef int (*handler_fn)(session_t *s, char *payload);

typedef struct {
    uint8_t type;
    unsigned allowed_states;    /* bitmask STATE_BIT(...) theo SPEC mục 5.1 */
    handler_fn handler;
} command_t;

static const char *g_exam_dir;  /* chỉ ghi một lần trong main trước khi tạo luồng */
static volatile sig_atomic_t g_stop;    /* đã nhận Ctrl+C (SIGINT) hoặc SIGTERM */
static int g_listen_fd = -1;            /* socket lắng nghe, ghi trước khi cài handler */

/**
 * @function on_stop_signal: Hàm xử lý SIGINT/SIGTERM. Đặt cờ dừng rồi
 * shutdown() socket lắng nghe (shutdown là hàm an toàn trong signal handler):
 * accept() đang chặn ở luồng chính trả về -1, vòng accept thoát, main đóng
 * socket và return. Tín hiệu rơi vào luồng nào cũng có tác dụng như nhau.
 *
 * @param sig: Số hiệu tín hiệu (không dùng).
 *
 * @return: Không có.
 */
static void on_stop_signal(int sig)
{
    (void)sig;
    g_stop = 1;
    shutdown(g_listen_fd, SHUT_RDWR);   /* trong handler không in lỗi được */
}

/**
 * @function reply: Gửi một phản hồi và đổi kết quả gửi thành mã của handler.
 *
 * @param s: Phiên.
 * @param type: Mã loại thông điệp.
 * @param text: Payload dạng chuỗi.
 *
 * @return: HANDLER_CONTINUE nếu gửi được.
 *          HANDLER_CLOSE nếu gửi lỗi (client đã ngắt).
 */
static int reply(session_t *s, uint8_t type, const char *text)
{
    return session_send_text(s, type, text) == 0 ? HANDLER_CONTINUE : HANDLER_CLOSE;
}

/**
 * @function reply_error: Gửi ERR với mã lỗi cho trước.
 *
 * @param s: Phiên.
 * @param code: Mã lỗi.
 *
 * @return: HANDLER_CONTINUE nếu gửi được.
 *          HANDLER_CLOSE nếu gửi lỗi.
 */
static int reply_error(session_t *s, int code)
{
    return session_send_error(s, code) == 0 ? HANDLER_CONTINUE : HANDLER_CLOSE;
}

/**
 * @function reply_room_result: Phản hồi theo kết quả của một hàm room_xxx:
 * 0 thì room đã tự gửi phản hồi, khác 0 thì gửi ERR.
 *
 * @param s: Phiên.
 * @param err: Mã do room_xxx trả về.
 *
 * @return: HANDLER_CONTINUE hoặc HANDLER_CLOSE.
 */
static int reply_room_result(session_t *s, int err)
{
    return err == 0 ? HANDLER_CONTINUE : reply_error(s, err);
}

/**
 * @function handle_hello: HELLO <name>: đặt tên, chuyển sang LOBBY.
 *
 * @param s: Phiên (CONNECTED).
 * @param payload: Tên người dùng.
 *
 * @return: HANDLER_CONTINUE hoặc HANDLER_CLOSE.
 */
static int handle_hello(session_t *s, char *payload)
{
    /* Tên của thí sinh đang offline trong phòng thi được giữ chỗ cho RESUME */
    if (!proto_valid_name(payload) || room_name_reserved(payload)
        || registry_set_name(s, payload) != 0)
        return reply_error(s, ERR_NAME);
    session_enter_lobby(s);
    printf("[%s] HELLO %s\n", s->peer, s->name);
    return reply(s, MSG_OK, STR_WELCOME);
}

/**
 * @function handle_resume: RESUME <room_id> <name>: vào lại phòng thi sau khi
 * rớt mạng, thay cho HELLO. Tên phải chưa có ai đang kết nối dùng (kết nối cũ
 * đã được server phát hiện là đứt).
 *
 * @param s: Phiên (CONNECTED).
 * @param payload: Tham số lệnh.
 *
 * @return: HANDLER_CONTINUE hoặc HANDLER_CLOSE.
 */
static int handle_resume(session_t *s, char *payload)
{
    char *fields[RESUME_FIELDS];
    long room_id;

    if (proto_split(payload, FIELD_SEP, fields, RESUME_FIELDS) != RESUME_FIELDS
        || proto_parse_int(fields[RESUME_ROOM_ID], 0, INT32_MAX, &room_id) != 0)
        return reply_error(s, ERR_SYNTAX);
    if (!proto_valid_name(fields[RESUME_NAME]))
        return reply_error(s, ERR_NAME);
    if (registry_set_name(s, fields[RESUME_NAME]) != 0)
        return reply_error(s, ERR_NO_RESUME);   /* kết nối cũ chưa bị phát hiện đứt */

    int err = room_resume(s, (int)room_id);
    if (err != 0)
        registry_clear_name(s);                 /* vẫn CONNECTED, chưa có tên */
    return reply_room_result(s, err);
}

/**
 * @function handle_list: LIST: gửi danh sách phòng.
 *
 * @param s: Phiên.
 * @param payload: Phải rỗng.
 *
 * @return: HANDLER_CONTINUE hoặc HANDLER_CLOSE.
 */
static int handle_list(session_t *s, char *payload)
{
    if (payload[0] != '\0')
        return reply_error(s, ERR_SYNTAX);

    char rooms[ROOMS_BUF_LEN];
    int len = room_list(rooms, sizeof(rooms));
    return session_send(s, MSG_ROOMS, rooms, (size_t)len) == 0
           ? HANDLER_CONTINUE : HANDLER_CLOSE;
}

/**
 * @function parse_mode: Đổi chuỗi chế độ phòng sang enum.
 *
 * @param text: "EXAM" hoặc "PRACTICE".
 * @param mode: Nơi ghi chế độ.
 *
 * @return: 0 nếu hợp lệ.
 *          -1 nếu không hợp lệ.
 */
static int parse_mode(const char *text, room_mode_t *mode)
{
    if (strcmp(text, STR_MODE_EXAM) == 0) {
        *mode = ROOM_MODE_EXAM;
        return 0;
    }
    if (strcmp(text, STR_MODE_PRACTICE) == 0) {
        *mode = ROOM_MODE_PRACTICE;
        return 0;
    }
    return -1;
}

/**
 * @function handle_create: CREATE <mode> <exam_id> <seconds> <room_name>.
 *
 * @param s: Phiên (LOBBY).
 * @param payload: Tham số lệnh.
 *
 * @return: HANDLER_CONTINUE hoặc HANDLER_CLOSE.
 */
static int handle_create(session_t *s, char *payload)
{
    char *fields[CREATE_FIELDS];
    long seconds;
    room_mode_t mode;

    if (proto_split(payload, FIELD_SEP, fields, CREATE_FIELDS) != CREATE_FIELDS
        || proto_parse_int(fields[CREATE_SECONDS], 0, EXAM_MAX_SECONDS, &seconds) != 0)
        return reply_error(s, ERR_SYNTAX);

    if (parse_mode(fields[CREATE_MODE], &mode) != 0
        || !proto_valid_name(fields[CREATE_EXAM_ID])    /* chặn cả "../" trong đường dẫn */
        || !proto_valid_name(fields[CREATE_ROOM_NAME])
        || (mode == ROOM_MODE_EXAM && seconds < EXAM_MIN_SECONDS)
        || (mode == ROOM_MODE_PRACTICE && seconds != PRACTICE_SECONDS))
        return reply_error(s, ERR_BAD_PARAM);

    exam_t *exam = malloc(sizeof(*exam));          /* ~51 KB: không đặt trên stack */
    if (exam == NULL)
        return reply_error(s, ERR_BUSY);

    int err;
    if (exam_load(g_exam_dir, fields[CREATE_EXAM_ID], exam) != 0)
        err = ERR_NO_EXAM;
    else
        err = room_create(s, mode, exam, (int)seconds, fields[CREATE_ROOM_NAME]);
    free(exam);
    return reply_room_result(s, err);
}

/**
 * @function handle_join: JOIN <room_id>.
 *
 * @param s: Phiên (LOBBY).
 * @param payload: Id phòng.
 *
 * @return: HANDLER_CONTINUE hoặc HANDLER_CLOSE.
 */
static int handle_join(session_t *s, char *payload)
{
    long room_id;
    if (proto_parse_int(payload, 0, INT32_MAX, &room_id) != 0)
        return reply_error(s, ERR_SYNTAX);
    return reply_room_result(s, room_join(s, (int)room_id));
}

/**
 * @function handle_start: START: chủ phòng bắt đầu thi.
 *
 * @param s: Phiên (IN_ROOM).
 * @param payload: Phải rỗng.
 *
 * @return: HANDLER_CONTINUE hoặc HANDLER_CLOSE.
 */
static int handle_start(session_t *s, char *payload)
{
    if (payload[0] != '\0')
        return reply_error(s, ERR_SYNTAX);
    return reply_room_result(s, room_start(s));
}

/**
 * @function handle_answer: ANSWER <q_no> <A|B|C|D>.
 *
 * @param s: Phiên (IN_ROOM).
 * @param payload: Tham số lệnh.
 *
 * @return: HANDLER_CONTINUE hoặc HANDLER_CLOSE.
 */
static int handle_answer(session_t *s, char *payload)
{
    char *fields[ANSWER_FIELDS];
    long q_no;

    if (proto_split(payload, FIELD_SEP, fields, ANSWER_FIELDS) != ANSWER_FIELDS
        || proto_parse_int(fields[ANSWER_Q_NO], 0, INT32_MAX, &q_no) != 0)
        return reply_error(s, ERR_SYNTAX);
    if (strlen(fields[ANSWER_CHOICE]) != 1)
        return reply_error(s, ERR_BAD_ANSWER);
    return reply_room_result(s, room_answer(s, (int)q_no, fields[ANSWER_CHOICE][0]));
}

/**
 * @function handle_submit: SUBMIT: nộp bài.
 *
 * @param s: Phiên (IN_ROOM).
 * @param payload: Phải rỗng.
 *
 * @return: HANDLER_CONTINUE hoặc HANDLER_CLOSE.
 */
static int handle_submit(session_t *s, char *payload)
{
    if (payload[0] != '\0')
        return reply_error(s, ERR_SYNTAX);
    return reply_room_result(s, room_submit(s));
}

/**
 * @function handle_time: TIME: hỏi số giây còn lại.
 *
 * @param s: Phiên (IN_ROOM).
 * @param payload: Phải rỗng.
 *
 * @return: HANDLER_CONTINUE hoặc HANDLER_CLOSE.
 */
static int handle_time(session_t *s, char *payload)
{
    if (payload[0] != '\0')
        return reply_error(s, ERR_SYNTAX);
    return reply_room_result(s, room_time(s));
}

/**
 * @function handle_quit: QUIT: rời phòng (nếu có), gửi OK BYE, yêu cầu đóng.
 *
 * @param s: Phiên.
 * @param payload: Phải rỗng.
 *
 * @return: HANDLER_CLOSE, hoặc HANDLER_CONTINUE nếu payload sai cú pháp.
 */
static int handle_quit(session_t *s, char *payload)
{
    if (payload[0] != '\0')
        return reply_error(s, ERR_SYNTAX);
    room_leave(s, LEAVE_QUIT);
    session_send_text(s, MSG_OK, STR_BYE);
    return HANDLER_CLOSE;
}

/* Bảng lệnh: loại thông điệp, trạng thái phiên cho phép, hàm xử lý */
static const command_t COMMANDS[] = {
    { MSG_HELLO,  STATE_BIT(SESS_CONNECTED), handle_hello  },
    { MSG_LIST,   ANY_NAMED_STATE,           handle_list   },
    { MSG_CREATE, STATE_BIT(SESS_LOBBY),     handle_create },
    { MSG_JOIN,   STATE_BIT(SESS_LOBBY),     handle_join   },
    { MSG_START,  STATE_BIT(SESS_IN_ROOM),   handle_start  },
    { MSG_ANSWER, STATE_BIT(SESS_IN_ROOM),   handle_answer },
    { MSG_SUBMIT, STATE_BIT(SESS_IN_ROOM),   handle_submit },
    { MSG_TIME,   STATE_BIT(SESS_IN_ROOM),   handle_time   },
    { MSG_QUIT,   ANY_STATE,                 handle_quit   },
    { MSG_RESUME, STATE_BIT(SESS_CONNECTED), handle_resume }
};

#define COMMAND_COUNT (sizeof(COMMANDS) / sizeof(COMMANDS[0]))

/**
 * @function find_command: Tra bảng lệnh theo loại thông điệp.
 *
 * @param type: Mã loại thông điệp.
 *
 * @return: Con trỏ tới mục lệnh, hoặc NULL nếu loại không biết.
 */
static const command_t *find_command(uint8_t type)
{
    for (size_t i = 0; i < COMMAND_COUNT; i++) {
        if (COMMANDS[i].type == type)
            return &COMMANDS[i];
    }
    return NULL;
}

/**
 * @function payload_is_clean: Kiểm tra payload chỉ gồm ASCII in được và '\n'
 * (chặn byte điều khiển, '\0' chèn giữa, byte >= 0x7F).
 *
 * @param payload: Payload.
 * @param len: Độ dài payload.
 *
 * @return: 1 nếu sạch.
 *          0 nếu có byte không hợp lệ.
 */
static int payload_is_clean(const char *payload, uint32_t len)
{
    for (uint32_t i = 0; i < len; i++) {
        unsigned char c = (unsigned char)payload[i];
        if ((c < ASCII_SPACE && c != LINE_SEP) || c >= ASCII_DEL)
            return 0;
    }
    return 1;
}

/**
 * @function dispatch_message: Phân nhánh một thông điệp: kiểm tra loại, nội
 * dung, trạng thái phiên rồi gọi hàm xử lý tương ứng.
 *
 * @param s: Phiên.
 * @param type: Mã loại thông điệp.
 * @param payload: Payload kết thúc '\0'.
 * @param len: Độ dài payload.
 *
 * @return: HANDLER_CONTINUE hoặc HANDLER_CLOSE.
 */
static int dispatch_message(session_t *s, uint8_t type, char *payload, uint32_t len)
{
    printf("[%s] %s %.*s\n", s->peer, proto_type_name(type), LOG_PAYLOAD_MAX,
           payload_is_clean(payload, len) ? payload : "(binary)");

    const command_t *cmd = find_command(type);
    if (cmd == NULL)
        return reply_error(s, ERR_UNKNOWN_TYPE);
    if (!payload_is_clean(payload, len))
        return reply_error(s, ERR_SYNTAX);
    if ((cmd->allowed_states & STATE_BIT(session_get_state(s, NULL, NULL))) == 0)
        return reply_error(s, ERR_BAD_STATE);
    return cmd->handler(s, payload);
}

/**
 * @function serve_client: Vòng phục vụ một client: chỉ đọc thông điệp và
 * phân nhánh, dừng khi client đóng, lỗi, gửi khung quá lớn hoặc QUIT.
 *
 * @param s: Phiên.
 *
 * @return: Không có.
 */
static void serve_client(session_t *s)
{
    char *payload = malloc(MAX_PAYLOAD + 1);
    if (payload == NULL) {
        fprintf(stderr, "[%s] malloc failed\n", s->peer);
        return;
    }

    for (;;) {
        uint8_t type;
        uint32_t len;
        int rc = recv_msg(s->fd, &type, payload, MAX_PAYLOAD + 1, &len);

        if (rc == RECV_CLOSED) {
            printf("[%s] (peer closed)\n", s->peer);
            break;
        }
        if (rc == RECV_ERROR) {
            fprintf(stderr, "[%s] recv: %s\n", s->peer, strerror(errno));
            break;
        }
        if (rc == RECV_IDLE) {
            /* Im lặng IDLE_TIMEOUT_SEC giây. Đang thi mà không có nhịp tim:
             * coi như rớt mạng (máy treo, rút dây không sinh FIN). Ở sảnh hoặc
             * phòng chờ thì im lặng là bình thường: đọc tiếp. */
            if (room_is_running_exam(s)) {
                printf("[%s] (silent %d s during exam: treated as disconnected)\n",
                       s->peer, IDLE_TIMEOUT_SEC);
                break;
            }
            continue;
        }
        if (rc == RECV_TOO_BIG) {
            printf("[%s] (message too large)\n", s->peer);
            session_send_error(s, ERR_TOO_BIG);  /* cố gắng hết sức rồi đóng */
            break;
        }
        if (dispatch_message(s, type, payload, len) == HANDLER_CLOSE)
            break;
    }
    free(payload);
}

/**
 * @function client_thread: Hàm của luồng client: phục vụ, rồi dọn dẹp trên
 * mọi nhánh thoát (rời phòng, xóa khỏi bảng client, shutdown, trả tham chiếu).
 *
 * @param arg: session_t * của client.
 *
 * @return: NULL.
 */
static void *client_thread(void *arg)
{
    session_t *s = arg;

    serve_client(s);
    room_leave(s, LEAVE_DISCONNECT);    /* WAITING/PRACTICE: rời phòng; RUNNING: offline */
    registry_remove(s);
    session_kick(s);        /* đóng chiều gửi/nhận; fd được close khi hết tham chiếu */
    printf("[%s] (disconnect)\n", s->peer);
    session_release(s);
    return NULL;
}

/**
 * @function open_listen_socket: Tạo socket TCP lắng nghe trên mọi địa chỉ
 * IPv4, đặt SO_REUSEADDR trước bind().
 *
 * @param port: Cổng lắng nghe.
 *
 * @return: Socket lắng nghe.
 *          -1 nếu lỗi (đã in lỗi và đóng socket).
 */
static int open_listen_socket(uint16_t port)
{
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) {
        perror("socket");
        return -1;
    }

    int on = 1;
    if (setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &on, sizeof(on)) != 0) {
        perror("setsockopt(SO_REUSEADDR)");
        close(fd);
        return -1;
    }

    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_ANY);
    addr.sin_port = htons(port);

    if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        perror("bind");
        close(fd);
        return -1;
    }
    if (listen(fd, LISTEN_BACKLOG) != 0) {
        perror("listen");
        close(fd);
        return -1;
    }
    return fd;
}

/**
 * @function reject_overloaded: Gửi ERR 104 rồi đóng kết nối khi server đã
 * đủ MAX_CLIENTS.
 *
 * @param s: Phiên vừa tạo (chưa có luồng).
 *
 * @return: Không có. Phiên bị giải phóng.
 */
static void reject_overloaded(session_t *s)
{
    printf("[%s] (rejected: server full)\n", s->peer);
    session_send_error(s, ERR_BUSY);
    session_release(s);
}

/**
 * @function start_client: Cấu hình socket kết nối, tạo phiên và luồng client.
 * Mọi nhánh lỗi đều đóng socket và giải phóng phiên.
 *
 * @param fd: Socket vừa accept().
 * @param addr: Địa chỉ client.
 *
 * @return: Không có.
 */
static void start_client(int fd, const struct sockaddr_in *addr)
{
    struct timeval send_timeout = { .tv_sec = SEND_TIMEOUT_SEC, .tv_usec = 0 };
    if (setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &send_timeout, sizeof(send_timeout)) != 0) {
        perror("setsockopt(SO_SNDTIMEO)");
        close(fd);
        return;
    }

    /* Lec05 slide 34: máy client treo hoặc rút dây thì không có FIN, recv() chặn
     * mãi; dùng timeout tầng ứng dụng để phát hiện */
    struct timeval idle_timeout = { .tv_sec = IDLE_TIMEOUT_SEC, .tv_usec = 0 };
    if (setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &idle_timeout, sizeof(idle_timeout)) != 0) {
        perror("setsockopt(SO_RCVTIMEO)");
        close(fd);
        return;
    }

    session_t *s = session_create(fd, addr);
    if (s == NULL) {
        fprintf(stderr, "session_create failed\n");
        close(fd);
        return;
    }
    printf("[%s] (connect)\n", s->peer);

    if (registry_add(s) != 0) {
        reject_overloaded(s);
        return;
    }

    pthread_t tid;
    int rc = pthread_create(&tid, NULL, client_thread, s);
    if (rc == 0) {
        rc = pthread_detach(tid);   /* luồng tự thu hồi khi kết thúc, không cần join */
        if (rc != 0)
            fprintf(stderr, "[%s] pthread_detach: %s\n", s->peer, strerror(rc));
        return;
    }
    fprintf(stderr, "[%s] pthread_create: %s\n", s->peer, strerror(rc));
    registry_remove(s);
    session_send_error(s, ERR_BUSY);
    session_release(s);             /* close(fd) + free */
}

/**
 * @function accept_loop: Vòng accept() của luồng chính, chạy tới khi nhận
 * SIGINT/SIGTERM (handler shutdown socket lắng nghe, accept() trả về -1).
 *
 * @param listen_fd: Socket lắng nghe.
 *
 * @return: 0 nếu dừng do tín hiệu.
 *          -1 nếu accept() gặp lỗi không khắc phục được.
 */
static int accept_loop(int listen_fd)
{
    while (!g_stop) {
        struct sockaddr_in addr;
        socklen_t addr_len = sizeof(addr);
        int fd = accept(listen_fd, (struct sockaddr *)&addr, &addr_len);
        if (fd < 0) {
            if (g_stop)
                return 0;               /* handler đã shutdown socket lắng nghe */
            if (errno == EINTR || errno == ECONNABORTED)
                continue;
            if (errno == EMFILE || errno == ENFILE || errno == ENOBUFS || errno == ENOMEM) {
                /* hết tài nguyên tạm thời: ngủ để không busy-wait */
                perror("accept");
                sleep(ACCEPT_RETRY_SEC);
                continue;
            }
            perror("accept");
            return -1;
        }
        start_client(fd, &addr);
    }
    return 0;
}

/**
 * @function check_exam_dir: Kiểm tra thư mục đề tồn tại và là thư mục.
 *
 * @param dir: Đường dẫn thư mục.
 *
 * @return: 0 nếu hợp lệ.
 *          -1 nếu không.
 */
static int check_exam_dir(const char *dir)
{
    struct stat st;
    if (stat(dir, &st) != 0) {
        perror(dir);
        return -1;
    }
    if (!S_ISDIR(st.st_mode)) {
        fprintf(stderr, "%s: not a directory\n", dir);
        return -1;
    }
    return 0;
}

/**
 * @function main: Kiểm tra tham số, khởi tạo bảng phòng, mở socket lắng nghe,
 * cài xử lý Ctrl+C rồi chạy vòng accept tới khi bị dừng.
 *
 * @param argc: Số tham số dòng lệnh, phải bằng ARG_COUNT.
 * @param argv: argv[ARG_PORT] là cổng 1-65535, argv[ARG_EXAM_DIR] là thư mục đề.
 *
 * @return: EXIT_SUCCESS nếu dừng bằng Ctrl+C/SIGTERM.
 *          EXIT_FAILURE nếu tham số sai hoặc lỗi khởi tạo, lỗi accept().
 */
int main(int argc, char *argv[])
{
    setvbuf(stdout, NULL, _IOLBF, 0);

    long port;
    if (argc != ARG_COUNT || proto_parse_int(argv[ARG_PORT], PORT_MIN, PORT_MAX, &port) != 0) {
        fprintf(stderr, "Usage: %s <port 1-65535> <exam directory>\n", argv[0]);
        return EXIT_FAILURE;
    }
    if (check_exam_dir(argv[ARG_EXAM_DIR]) != 0)
        return EXIT_FAILURE;
    g_exam_dir = argv[ARG_EXAM_DIR];

    if (room_init_all() != 0) {
        fprintf(stderr, "room_init_all failed\n");
        return EXIT_FAILURE;
    }

    int listen_fd = open_listen_socket((uint16_t)port);
    if (listen_fd < 0)
        return EXIT_FAILURE;
    g_listen_fd = listen_fd;
    if (signal(SIGINT, on_stop_signal) == SIG_ERR || signal(SIGTERM, on_stop_signal) == SIG_ERR) {
        perror("signal");
        close(listen_fd);
        return EXIT_FAILURE;
    }
    printf("Server started on port %ld\n", port);

    int status = (accept_loop(listen_fd) == 0) ? EXIT_SUCCESS : EXIT_FAILURE;

    /* Tắt êm: đóng socket lắng nghe, thoát main. Client còn kết nối (nếu có)
     * bị hệ điều hành đóng khi tiến trình kết thúc. */
    if (close(listen_fd) != 0) {
        perror("close");
        status = EXIT_FAILURE;
    }
    printf("Server stopped\n");
    return status;
}
