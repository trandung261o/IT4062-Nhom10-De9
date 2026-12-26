/*
 * client.c - Client dòng lệnh cho giao thức EXAM/1.
 *
 * Ba luồng:
 *  - Luồng chính: đọc thông điệp từ server (kể cả PAPER, EVENT, RESULT do
 *    server chủ động đẩy) và in ra. Chỉ luồng này nhận (recv_msg).
 *  - Luồng nhập: đọc lệnh từ bàn phím và gửi.
 *  - Luồng nhịp tim: khi đang thi, cứ HEARTBEAT_SEC giây gửi một TIME để
 *    server biết client còn sống (server coi im lặng IDLE_TIMEOUT_SEC giây
 *    là rớt mạng). Kết quả TIME_LEFT của các lần tự hỏi này không được in.
 * Dữ liệu dùng chung (Lec05: phải bảo vệ bằng mutex):
 *  - socket khi gửi: hai luồng cùng gửi, nên mỗi khung gửi dưới g_send_mu để
 *    hai khung không đan xen byte;
 *  - g_in_exam, g_auto_pending: dưới g_state_mu.
 * Khi server đóng kết nối, luồng chính đóng socket và return khỏi main: cả
 * tiến trình kết thúc, các luồng khác dừng theo.
 *
 * Cách chạy: ./client <địa chỉ IPv4 server> <port>
 */
#include <arpa/inet.h>
#include <errno.h>
#include <netinet/in.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

#include "proto.h"

#define INPUT_LINE_MAX  1024
#define INPUT_LINE_TEXT (INPUT_LINE_MAX - 2)  /* trừ '\n' và '\0' */
#define PAPER_MAX_LINES (MAX_QUESTIONS + 1)    /* dòng đầu + mỗi câu một dòng */
#define NO_TIME_LIMIT   "0"                    /* giây còn lại = 0: không giới hạn */
#define ARG_HOST        1                      /* ./client <IPv4> <port> */
#define ARG_PORT        2
#define ARG_COUNT       3

/* Dòng đầu PAPER: <exam_id> <số câu> <giây còn lại> */
enum { HEAD_EXAM_ID, HEAD_COUNT, HEAD_SECONDS, PAPER_HEAD_FIELDS };
/* Mỗi dòng câu hỏi: <q_no>|<câu hỏi>|<A>|<B>|<C>|<D> */
enum { Q_NO, Q_TEXT, Q_A, Q_B, Q_C, Q_D, PAPER_FIELDS };
#define RAW_TYPE_MAX    255
#define HEX_PREFIX      "0x"
#define HEX_BASE        16
#define CMD_RAW         "raw"
#define CMD_HELP        "help"

#define INPUT_CONTINUE  0
#define INPUT_STOP      1
#define ERR_CODE_DIGITS 3                      /* "103 Not allowed..." */
#define HEAD_LINE_MAX   64                     /* dòng đầu PAPER */

static int g_fd = -1;                          /* ghi một lần trước khi tạo luồng */
static pthread_mutex_t g_send_mu = PTHREAD_MUTEX_INITIALIZER;
static pthread_mutex_t g_state_mu = PTHREAD_MUTEX_INITIALIZER;
static int g_in_exam;                          /* đang làm bài có giới hạn giờ */
static int g_auto_pending;                     /* số TIME tự gửi chưa có trả lời */

typedef struct {
    const char *word;
    uint8_t type;
} input_command_t;

static const input_command_t INPUT_COMMANDS[] = {
    { "hello",  MSG_HELLO  },
    { "list",   MSG_LIST   },
    { "create", MSG_CREATE },
    { "join",   MSG_JOIN   },
    { "start",  MSG_START  },
    { "answer", MSG_ANSWER },
    { "submit", MSG_SUBMIT },
    { "time",   MSG_TIME   },
    { "quit",   MSG_QUIT   },
    { "resume", MSG_RESUME }
};

#define INPUT_COMMAND_COUNT (sizeof(INPUT_COMMANDS) / sizeof(INPUT_COMMANDS[0]))

/**
 * @function client_send: Gửi một khung dưới khóa gửi (luồng nhập và luồng
 * nhịp tim cùng gửi trên một socket).
 *
 * @param type: Mã loại thông điệp.
 * @param payload: Payload, có thể NULL khi len bằng 0.
 * @param len: Độ dài payload.
 *
 * @return: 0 nếu gửi đủ.
 *          -1 nếu gửi lỗi.
 */
static int client_send(uint8_t type, const char *payload, size_t len)
{
    mutex_lock(&g_send_mu);
    int rc = send_msg(g_fd, type, payload, len);
    mutex_unlock(&g_send_mu);
    return rc;
}

/**
 * @function set_in_exam: Đánh dấu đang làm bài / đã xong (luồng chính gọi).
 *
 * @param on: 1 khi nhận PAPER có giới hạn giờ, 0 khi nhận RESULT.
 *
 * @return: Không có.
 */
static void set_in_exam(int on)
{
    mutex_lock(&g_state_mu);
    g_in_exam = on;
    mutex_unlock(&g_state_mu);
}

/**
 * @function take_auto_reply: Kiểm tra một trả lời có phải của TIME do luồng
 * nhịp tim tự gửi không; nếu phải thì trừ bộ đếm (luồng chính không in nó).
 *
 * @return: 1 nếu là trả lời của TIME tự gửi.
 *          0 nếu không.
 */
static int take_auto_reply(void)
{
    mutex_lock(&g_state_mu);
    int mine = (g_auto_pending > 0);
    if (mine)
        g_auto_pending--;
    mutex_unlock(&g_state_mu);
    return mine;
}

/**
 * @function heartbeat_thread: Luồng nhịp tim: ngủ HEARTBEAT_SEC giây, nếu
 * đang thi thì gửi TIME. Ngủ bằng sleep(), không busy-wait.
 *
 * @param arg: Không dùng.
 *
 * @return: NULL khi gửi lỗi (server đã đóng).
 */
static void *heartbeat_thread(void *arg)
{
    (void)arg;
    for (;;) {
        sleep(HEARTBEAT_SEC);
        mutex_lock(&g_state_mu);
        int send_now = g_in_exam;
        if (send_now)
            g_auto_pending++;
        mutex_unlock(&g_state_mu);
        if (send_now && client_send(MSG_TIME, NULL, 0) != 0)
            break;
    }
    return NULL;
}

/**
 * @function paper_has_time_limit: Đọc dòng đầu PAPER "<exam_id> <số câu>
 * <giây còn lại>": giây còn lại khác 0 là phòng thi có giới hạn giờ.
 *
 * @param payload: Payload PAPER (không bị sửa).
 *
 * @return: 1 nếu có giới hạn giờ.
 *          0 nếu không (PRACTICE) hoặc dòng đầu sai.
 */
static int paper_has_time_limit(const char *payload)
{
    char head[HEAD_LINE_MAX];
    size_t n = strcspn(payload, "\n");
    if (n >= sizeof(head))
        return 0;
    memcpy(head, payload, n);
    head[n] = '\0';

    char *f[PAPER_HEAD_FIELDS];
    return proto_split(head, FIELD_SEP, f, PAPER_HEAD_FIELDS) == PAPER_HEAD_FIELDS
           && strcmp(f[HEAD_SECONDS], NO_TIME_LIMIT) != 0;
}

/**
 * @function print_help: In hướng dẫn các lệnh nhập từ bàn phím.
 *
 * @return: Không có.
 */
static void print_help(void)
{
    printf("Commands:\n"
           "  hello <name>\n"
           "  list\n"
           "  create EXAM <exam_id> <seconds> <room_name>\n"
           "  create PRACTICE <exam_id> 0 <room_name>\n"
           "  join <room_id>\n"
           "  start\n"
           "  answer <q_no> <A|B|C|D>\n"
           "  submit\n"
           "  time\n"
           "  quit\n"
           "  resume <room_id> <name>   (reconnect to a running exam, instead of hello)\n"
           "  raw <type, e.g. 0x7f> [payload]   (test: send any type)\n");
}

/**
 * @function print_paper: In đề thi từ payload PAPER.
 *
 * @param payload: Payload PAPER, bị sửa đổi.
 *
 * @return: Không có.
 */
static void print_paper(char *payload)
{
    char *lines[PAPER_MAX_LINES];
    int count = proto_split(payload, LINE_SEP, lines, PAPER_MAX_LINES);
    if (count <= 0) {
        printf("(malformed PAPER)\n");
        return;
    }

    char *head[PAPER_HEAD_FIELDS];
    if (proto_split(lines[0], FIELD_SEP, head, PAPER_HEAD_FIELDS) == PAPER_HEAD_FIELDS) {
        if (strcmp(head[HEAD_SECONDS], NO_TIME_LIMIT) == 0)
            printf("=== PAPER %s: %s questions, no time limit ===\n",
                   head[HEAD_EXAM_ID], head[HEAD_COUNT]);
        else
            printf("=== PAPER %s: %s questions, %s s ===\n",
                   head[HEAD_EXAM_ID], head[HEAD_COUNT], head[HEAD_SECONDS]);
    }

    for (int i = 1; i < count; i++) {
        char *f[PAPER_FIELDS];
        if (proto_split(lines[i], PAPER_SEP, f, PAPER_FIELDS) != PAPER_FIELDS) {
            printf("%s\n", lines[i]);
            continue;
        }
        printf("%s. %s\n   A. %s\n   B. %s\n   C. %s\n   D. %s\n",
               f[Q_NO], f[Q_TEXT], f[Q_A], f[Q_B], f[Q_C], f[Q_D]);
    }
    printf("=== answer <q_no> <A|B|C|D>, submit when done ===\n");
}

/**
 * @function print_message: In một thông điệp nhận từ server theo loại.
 *
 * @param type: Mã loại thông điệp.
 * @param payload: Payload kết thúc '\0', có thể bị sửa đổi.
 *
 * @return: Không có.
 */
static void print_message(uint8_t type, char *payload)
{
    /* Trả lời của TIME do luồng nhịp tim tự gửi: không in. Lỗi 103/207 là khi
     * TIME tự gửi đến đúng lúc bài vừa bị thu. */
    if (type == MSG_TIME_LEFT
        || (type == MSG_ERR && (strncmp(payload, "103", ERR_CODE_DIGITS) == 0
                                || strncmp(payload, "207", ERR_CODE_DIGITS) == 0))) {
        if (take_auto_reply())
            return;
    }
    if (type == MSG_PAPER)
        set_in_exam(paper_has_time_limit(payload));
    else if (type == MSG_RESULT)
        set_in_exam(0);

    switch (type) {
    case MSG_OK:
        printf("OK %s\n", payload);
        break;
    case MSG_ERR:
        printf("ERR %s\n", payload);
        break;
    case MSG_ROOMS:
        printf("Rooms (id mode state members name):\n%s\n",
               payload[0] != '\0' ? payload : "(none)");
        break;
    case MSG_PAPER:
        print_paper(payload);
        break;
    case MSG_EVENT:
        printf("* %s\n", payload);
        break;
    case MSG_ANS_ACK:
        printf("ANSWER: %s\n", payload);
        break;
    case MSG_RESULT:
        printf("RESULT (correct total how): %s\n", payload);
        break;
    case MSG_TIME_LEFT:
        printf("TIME LEFT: %s s\n", payload);
        break;
    case MSG_ANSWERS:
        printf("SAVED ANSWERS (q_no choice):\n%s\n",
               payload[0] != '\0' ? payload : "(none)");
        break;
    default:
        printf("(unknown message 0x%02x) %s\n", type, payload);
        break;
    }
    fflush(stdout);
}

/**
 * @function send_raw: Lệnh kiểm thử "raw <type> [payload]": gửi một loại
 * thông điệp bất kỳ (ví dụ loại lạ để thử ERR 101).
 *
 * @param args: Phần sau chữ "raw ".
 *
 * @return: 0 nếu gửi được hoặc cú pháp sai (đã báo lỗi).
 *          -1 nếu gửi lỗi.
 */
static int send_raw(char *args)
{
    char *payload = strchr(args, FIELD_SEP);
    if (payload != NULL)
        *payload++ = '\0';
    else
        payload = "";

    long type;
    const char *digits = args;
    int base_ok;
    if (strncmp(args, HEX_PREFIX, strlen(HEX_PREFIX)) == 0) {
        char *end;
        errno = 0;
        type = strtol(args + strlen(HEX_PREFIX), &end, HEX_BASE);
        base_ok = (errno == 0 && *end == '\0' && end != args + strlen(HEX_PREFIX)
                   && type >= 0 && type <= RAW_TYPE_MAX);
    } else {
        base_ok = (proto_parse_int(digits, 0, RAW_TYPE_MAX, &type) == 0);
    }
    if (!base_ok) {
        printf("usage: raw <type 0-255 or 0x00-0xff> [payload]\n");
        return 0;
    }
    return client_send((uint8_t)type, payload, strlen(payload));
}

/**
 * @function handle_input_line: Đổi một dòng lệnh thành thông điệp và gửi.
 * Phần sau từ đầu tiên được gửi nguyên làm payload; server kiểm tra cú pháp.
 *
 * @param line: Dòng lệnh đã bỏ '\n', bị sửa đổi.
 *
 * @return: INPUT_CONTINUE để đọc dòng tiếp.
 *          INPUT_STOP nếu đã gửi QUIT hoặc gửi lỗi.
 */
static int handle_input_line(char *line)
{
    char *payload = strchr(line, FIELD_SEP);
    if (payload != NULL)
        *payload++ = '\0';
    else
        payload = "";

    if (strcmp(line, CMD_HELP) == 0) {
        print_help();
        return INPUT_CONTINUE;
    }
    if (strcmp(line, CMD_RAW) == 0)
        return send_raw(payload) == 0 ? INPUT_CONTINUE : INPUT_STOP;

    for (size_t i = 0; i < INPUT_COMMAND_COUNT; i++) {
        if (strcmp(line, INPUT_COMMANDS[i].word) != 0)
            continue;
        uint8_t type = INPUT_COMMANDS[i].type;
        if (client_send(type, payload, strlen(payload)) != 0) {
            perror("send");
            return INPUT_STOP;
        }
        return type == MSG_QUIT ? INPUT_STOP : INPUT_CONTINUE;
    }
    printf("Unknown command '%s' (type help)\n", line);
    return INPUT_CONTINUE;
}

/**
 * @function input_thread: Luồng nhập: đọc từng dòng bằng fgets(), gửi lệnh
 * tương ứng. Hết input (EOF, Ctrl+D) thì gửi QUIT.
 *
 * @param arg: Không dùng (luồng gửi qua client_send).
 *
 * @return: NULL.
 */
static void *input_thread(void *arg)
{
    (void)arg;
    char line[INPUT_LINE_MAX];

    for (;;) {
        if (fgets(line, sizeof(line), stdin) == NULL) {
            if (client_send(MSG_QUIT, NULL, 0) != 0)
                perror("send");
            break;
        }

        size_t len = strlen(line);
        if (len > 0 && line[len - 1] == '\n') {
            line[--len] = '\0';
        } else if (!feof(stdin)) {
            int c;
            while ((c = getchar()) != '\n' && c != EOF)
                ;                   /* bỏ phần còn lại của dòng quá dài */
            printf("Line too long (max %d bytes)\n", INPUT_LINE_TEXT);
            continue;
        }
        if (len == 0)
            continue;
        if (handle_input_line(line) == INPUT_STOP)
            break;
    }
    return NULL;
}

/**
 * @function connect_server: Tạo socket TCP và kết nối tới server.
 *
 * @param ip: Địa chỉ IPv4 dạng chuỗi.
 * @param port: Cổng.
 *
 * @return: Socket đã kết nối.
 *          -1 nếu lỗi (đã in lỗi, socket đã đóng).
 */
static int connect_server(const char *ip, uint16_t port)
{
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons(port);
    if (inet_pton(AF_INET, ip, &addr.sin_addr) != 1) {
        fprintf(stderr, "Invalid IPv4 address: %s\n", ip);
        return -1;
    }

    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) {
        perror("socket");
        return -1;
    }
    if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        perror("connect");
        close(fd);
        return -1;
    }
    return fd;
}

/**
 * @function receive_loop: Vòng nhận của luồng chính: in mọi thông điệp tới
 * khi server đóng kết nối hoặc lỗi.
 *
 * @param fd: Socket.
 *
 * @return: EXIT_SUCCESS nếu server đóng ngay sau khi trả lời OK BYE (client
 *          đã QUIT).
 *          EXIT_FAILURE nếu server đóng bất ngờ hoặc lỗi.
 */
static int receive_loop(int fd)
{
    char *payload = malloc(MAX_PAYLOAD + 1);
    if (payload == NULL) {
        perror("malloc");
        return EXIT_FAILURE;
    }

    int status;
    int got_bye = 0;            /* thông điệp cuối cùng là OK BYE */
    for (;;) {
        uint8_t type;
        uint32_t len;
        int rc = recv_msg(fd, &type, payload, MAX_PAYLOAD + 1, &len);
        if (rc == RECV_OK) {
            got_bye = (type == MSG_OK && strcmp(payload, STR_BYE) == 0);
            print_message(type, payload);
            continue;
        }
        if (rc == RECV_CLOSED) {
            if (got_bye) {
                status = EXIT_SUCCESS;
            } else {
                fprintf(stderr, "Error: connection closed by server\n");
                status = EXIT_FAILURE;
            }
        } else if (rc == RECV_ERROR) {
            fprintf(stderr, "Error: recv: %s\n", strerror(errno));
            status = EXIT_FAILURE;
        } else {
            fprintf(stderr, "Error: message from server too large\n");
            status = EXIT_FAILURE;
        }
        break;
    }
    free(payload);
    return status;
}

/**
 * @function main: Kiểm tra tham số, kết nối server, tạo luồng nhập rồi chạy
 * vòng nhận ở luồng chính.
 *
 * @param argc: Số tham số dòng lệnh, phải bằng ARG_COUNT.
 * @param argv: argv[ARG_HOST] là địa chỉ IPv4 server, argv[ARG_PORT] là cổng.
 *
 * @return: EXIT_SUCCESS nếu kết thúc bằng QUIT (gõ quit hoặc hết input).
 *          EXIT_FAILURE nếu tham số sai, không kết nối được hoặc server đóng
 *          kết nối bất ngờ.
 */
int main(int argc, char *argv[])
{
    setvbuf(stdout, NULL, _IOLBF, 0);

    long port;
    struct in_addr check;
    if (argc != ARG_COUNT || inet_pton(AF_INET, argv[ARG_HOST], &check) != 1
        || proto_parse_int(argv[ARG_PORT], PORT_MIN, PORT_MAX, &port) != 0) {
        fprintf(stderr, "Usage: %s <server IPv4> <port 1-65535>\n", argv[0]);
        return EXIT_FAILURE;
    }

    int fd = connect_server(argv[ARG_HOST], (uint16_t)port);
    if (fd < 0)
        return EXIT_FAILURE;
    printf("Connected to %s:%ld. Type help for commands.\n", argv[ARG_HOST], port);

    g_fd = fd;                  /* trước khi tạo luồng: các luồng chỉ đọc */

    pthread_t tid;
    int rc = pthread_create(&tid, NULL, input_thread, NULL);
    if (rc == 0)
        rc = pthread_detach(tid);   /* không join: luồng nhập có thể đang chờ bàn phím */
    if (rc == 0) {
        rc = pthread_create(&tid, NULL, heartbeat_thread, NULL);
        if (rc == 0)
            rc = pthread_detach(tid);
    }
    if (rc != 0) {
        fprintf(stderr, "pthread: %s\n", strerror(rc));
        close(fd);
        return EXIT_FAILURE;
    }

    int status = receive_loop(fd);

    /* return khỏi main kết thúc cả tiến trình, kể cả luồng nhập */
    if (close(fd) != 0) {
        perror("close");
        status = EXIT_FAILURE;
    }
    return status;
}
