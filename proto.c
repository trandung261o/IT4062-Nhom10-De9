/*
 * proto.c - Hàm gửi nhận và tiện ích phân tích dùng chung cho server và
 * client. Đây là nơi duy nhất gọi send() và recv().
 */
#include "proto.h"

#include <arpa/inet.h>
#include <ctype.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>

#define DECIMAL_BASE 10

/* Bảng tra mã lỗi -> mô tả (SPEC mục 6) */
static const struct {
    int code;
    const char *text;
} ERR_TEXTS[] = {
    { ERR_SYNTAX,       "Syntax error" },
    { ERR_UNKNOWN_TYPE, "Unknown message type" },
    { ERR_TOO_BIG,      "Message too large" },
    { ERR_BAD_STATE,    "Not allowed in current state" },
    { ERR_BUSY,         "Server busy" },
    { ERR_NAME,         "Invalid or duplicate name" },
    { ERR_NO_ROOM,      "Room not found" },
    { ERR_CANNOT_JOIN,  "Cannot join room" },
    { ERR_NOT_OWNER,    "Not room owner" },
    { ERR_NO_EXAM,      "Exam not found or malformed" },
    { ERR_BAD_PARAM,    "Invalid parameter" },
    { ERR_BAD_ANSWER,   "Invalid answer" },
    { ERR_FINISHED,     "Exam finished" },
    { ERR_NO_RESUME,    "Cannot resume" }
};

/* Bảng tra mã loại thông điệp -> tên */
static const struct {
    uint8_t type;
    const char *name;
} TYPE_NAMES[] = {
    { MSG_HELLO, "HELLO" },   { MSG_LIST, "LIST" },     { MSG_CREATE, "CREATE" },
    { MSG_JOIN, "JOIN" },     { MSG_START, "START" },   { MSG_ANSWER, "ANSWER" },
    { MSG_SUBMIT, "SUBMIT" }, { MSG_TIME, "TIME" },     { MSG_QUIT, "QUIT" },
    { MSG_RESUME, "RESUME" }, { MSG_ANSWERS, "ANSWERS" },
    { MSG_OK, "OK" },         { MSG_ERR, "ERR" },       { MSG_ROOMS, "ROOMS" },
    { MSG_PAPER, "PAPER" },   { MSG_EVENT, "EVENT" },   { MSG_ANS_ACK, "ANS_ACK" },
    { MSG_RESULT, "RESULT" }, { MSG_TIME_LEFT, "TIME_LEFT" }
};

#define ARRAY_LEN(a) (sizeof(a) / sizeof((a)[0]))

int send_all(int fd, const void *buf, size_t len)
{
    const char *p = buf;
    size_t sent = 0;

    while (sent < len) {
        ssize_t n = send(fd, p + sent, len - sent, MSG_NOSIGNAL);
        if (n < 0) {
            if (errno == EINTR)
                continue;           /* bị tín hiệu ngắt: gửi lại */
            return -1;              /* EPIPE, ECONNRESET, EAGAIN (hết SO_SNDTIMEO)... */
        }
        sent += (size_t)n;
    }
    return 0;
}

ssize_t recv_all(int fd, void *buf, size_t len)
{
    char *p = buf;
    size_t got = 0;

    while (got < len) {
        ssize_t n = recv(fd, p + got, len - got, 0);
        if (n == 0)
            return 0;               /* đối phương đóng kết nối */
        if (n < 0) {
            if (errno == EINTR)
                continue;
            return -1;              /* lỗi thật sự */
        }
        got += (size_t)n;
    }
    return (ssize_t)got;
}

int send_msg(int fd, uint8_t type, const char *payload, size_t len)
{
    if (len > MAX_PAYLOAD) {
        errno = EMSGSIZE;
        return -1;
    }

    char *frame = malloc(HEADER_SIZE + len);
    if (frame == NULL)
        return -1;

    uint32_t net_len = htonl((uint32_t)len);
    memcpy(frame, &net_len, LEN_FIELD_SIZE);
    frame[TYPE_OFFSET] = (char)type;
    if (len > 0)
        memcpy(frame + HEADER_SIZE, payload, len);

    int rc = send_all(fd, frame, HEADER_SIZE + len);
    int saved_errno = errno;
    free(frame);
    errno = saved_errno;
    return rc;
}

int recv_msg(int fd, uint8_t *type, char *buf, size_t cap, uint32_t *len)
{
    unsigned char header[HEADER_SIZE];
    ssize_t n;

    /* Byte đầu: phân biệt "im lặng" (chưa gửi gì) với "đứt giữa khung" */
    do {
        n = recv(fd, header, 1, 0);
    } while (n < 0 && errno == EINTR);
    if (n == 0)
        return RECV_CLOSED;
    if (n < 0)
        return (errno == EAGAIN || errno == EWOULDBLOCK) ? RECV_IDLE : RECV_ERROR;

    n = recv_all(fd, header + 1, HEADER_SIZE - 1);
    if (n == 0)
        return RECV_CLOSED;
    if (n < 0)
        return RECV_ERROR;

    uint32_t net_len;
    memcpy(&net_len, header, LEN_FIELD_SIZE);
    uint32_t payload_len = ntohl(net_len);
    *type = header[TYPE_OFFSET];

    /* Không tin LEN: kiểm tra trước khi đọc (cần thêm 1 byte cho '\0') */
    if (payload_len > MAX_PAYLOAD || (size_t)payload_len >= cap)
        return RECV_TOO_BIG;

    if (payload_len > 0) {
        n = recv_all(fd, buf, payload_len);
        if (n == 0)
            return RECV_CLOSED;     /* đóng giữa khung: bỏ khung dở */
        if (n < 0)
            return RECV_ERROR;
    }
    buf[payload_len] = '\0';
    *len = payload_len;
    return RECV_OK;
}

const char *proto_err_text(int code)
{
    for (size_t i = 0; i < ARRAY_LEN(ERR_TEXTS); i++) {
        if (ERR_TEXTS[i].code == code)
            return ERR_TEXTS[i].text;
    }
    return "Error";
}

const char *proto_type_name(uint8_t type)
{
    for (size_t i = 0; i < ARRAY_LEN(TYPE_NAMES); i++) {
        if (TYPE_NAMES[i].type == type)
            return TYPE_NAMES[i].name;
    }
    return "UNKNOWN";
}

int proto_valid_name(const char *name)
{
    size_t len = strlen(name);

    if (len == 0 || len > NAME_MAX_LEN)
        return 0;
    for (size_t i = 0; i < len; i++) {
        unsigned char c = (unsigned char)name[i];
        if (!isalnum(c) && c != '_')
            return 0;
    }
    return 1;
}

int proto_split(char *text, char sep, char **fields, int max_fields)
{
    if (*text == '\0')
        return 0;

    int count = 0;
    char *start = text;
    for (;;) {
        char *end = strchr(start, sep);
        if (end != NULL)
            *end = '\0';
        if (*start == '\0' || count >= max_fields)
            return -1;              /* trường rỗng hoặc quá nhiều trường */
        fields[count++] = start;
        if (end == NULL)
            break;
        start = end + 1;
    }
    return count;
}

int proto_parse_int(const char *text, long min, long max, long *out)
{
    if (!isdigit((unsigned char)text[0]))
        return -1;                  /* chặn dấu, khoảng trắng, chuỗi rỗng */

    char *end;
    errno = 0;
    long value = strtol(text, &end, DECIMAL_BASE);
    if (errno == ERANGE || *end != '\0')
        return -1;
    if (value < min || value > max)
        return -1;
    *out = value;
    return 0;
}

void mutex_lock(pthread_mutex_t *mu)
{
    int rc = pthread_mutex_lock(mu);
    if (rc != 0) {
        fprintf(stderr, "pthread_mutex_lock: %s\n", strerror(rc));
        abort();
    }
}

void mutex_unlock(pthread_mutex_t *mu)
{
    int rc = pthread_mutex_unlock(mu);
    if (rc != 0) {
        fprintf(stderr, "pthread_mutex_unlock: %s\n", strerror(rc));
        abort();
    }
}
