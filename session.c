/*
 * session.c - Phiên client: đếm tham chiếu, khóa gửi riêng, bảng client.
 */
#include "session.h"

#include <arpa/inet.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

/* Bảng client đang kết nối: đếm MAX_CLIENTS và kiểm tra trùng tên */
static session_t *g_registry[MAX_CLIENTS];
static pthread_mutex_t g_registry_mu = PTHREAD_MUTEX_INITIALIZER;

session_t *session_create(int fd, const struct sockaddr_in *addr)
{
    session_t *s = calloc(1, sizeof(*s));
    if (s == NULL)
        return NULL;

    if (pthread_mutex_init(&s->mu, NULL) != 0) {
        free(s);
        return NULL;
    }
    if (pthread_mutex_init(&s->send_mu, NULL) != 0) {
        pthread_mutex_destroy(&s->mu);
        free(s);
        return NULL;
    }

    char ip[INET_ADDRSTRLEN];
    if (inet_ntop(AF_INET, &addr->sin_addr, ip, sizeof(ip)) == NULL)
        snprintf(ip, sizeof(ip), "?");
    snprintf(s->peer, sizeof(s->peer), "%s:%u", ip, (unsigned)ntohs(addr->sin_port));

    s->fd = fd;
    s->state = SESS_CONNECTED;
    s->room_slot = NO_ROOM_SLOT;
    s->room_id = NO_ROOM_ID;
    s->refs = 1;
    s->kicked = 0;
    return s;
}

void session_hold(session_t *s)
{
    mutex_lock(&s->mu);
    s->refs++;
    mutex_unlock(&s->mu);
}

void session_release(session_t *s)
{
    mutex_lock(&s->mu);
    int last = (--s->refs == 0);
    mutex_unlock(&s->mu);

    if (!last)
        return;

    /* Không còn ai giữ con trỏ: đóng fd và giải phóng */
    if (close(s->fd) != 0)
        fprintf(stderr, "[%s] close: %s\n", s->peer, strerror(errno));
    pthread_mutex_destroy(&s->send_mu);
    pthread_mutex_destroy(&s->mu);
    free(s);
}

void session_kick(session_t *s)
{
    mutex_lock(&s->mu);
    int already = s->kicked;
    s->kicked = 1;
    mutex_unlock(&s->mu);

    if (already)
        return;
    /* ENOTCONN: client đã đóng trước, không phải lỗi */
    if (shutdown(s->fd, SHUT_RDWR) != 0 && errno != ENOTCONN)
        fprintf(stderr, "[%s] shutdown: %s\n", s->peer, strerror(errno));
}

int session_send(session_t *s, uint8_t type, const char *payload, size_t len)
{
    mutex_lock(&s->send_mu);
    int rc = send_msg(s->fd, type, payload, len);
    int saved_errno = errno;
    mutex_unlock(&s->send_mu);

    if (rc != 0) {
        fprintf(stderr, "[%s] send %s: %s\n", s->peer, proto_type_name(type),
                strerror(saved_errno));
        session_kick(s);
    }
    return rc;
}

int session_send_text(session_t *s, uint8_t type, const char *text)
{
    return session_send(s, type, text, strlen(text));
}

int session_send_error(session_t *s, int code)
{
    char text[SHORT_MSG_LEN];
    snprintf(text, sizeof(text), "%d %s", code, proto_err_text(code));
    return session_send_text(s, MSG_ERR, text);
}

session_state_t session_get_state(session_t *s, int *slot, int *room_id)
{
    mutex_lock(&s->mu);
    session_state_t state = s->state;
    if (slot != NULL)
        *slot = s->room_slot;
    if (room_id != NULL)
        *room_id = s->room_id;
    mutex_unlock(&s->mu);
    return state;
}

void session_enter_room(session_t *s, int slot, int room_id)
{
    mutex_lock(&s->mu);
    s->state = SESS_IN_ROOM;
    s->room_slot = slot;
    s->room_id = room_id;
    mutex_unlock(&s->mu);
}

void session_enter_lobby(session_t *s)
{
    mutex_lock(&s->mu);
    s->state = SESS_LOBBY;
    s->room_slot = NO_ROOM_SLOT;
    s->room_id = NO_ROOM_ID;
    mutex_unlock(&s->mu);
}

int registry_add(session_t *s)
{
    int rc = -1;
    mutex_lock(&g_registry_mu);
    for (int i = 0; i < MAX_CLIENTS; i++) {
        if (g_registry[i] == NULL) {
            g_registry[i] = s;
            rc = 0;
            break;
        }
    }
    mutex_unlock(&g_registry_mu);
    return rc;
}

void registry_remove(session_t *s)
{
    mutex_lock(&g_registry_mu);
    for (int i = 0; i < MAX_CLIENTS; i++) {
        if (g_registry[i] == s) {
            g_registry[i] = NULL;
            break;
        }
    }
    mutex_unlock(&g_registry_mu);
}

int registry_set_name(session_t *s, const char *name)
{
    int rc = 0;
    mutex_lock(&g_registry_mu);
    for (int i = 0; i < MAX_CLIENTS; i++) {
        if (g_registry[i] != NULL && strcmp(g_registry[i]->name, name) == 0) {
            rc = -1;
            break;
        }
    }
    if (rc == 0)
        snprintf(s->name, sizeof(s->name), "%s", name);
    mutex_unlock(&g_registry_mu);
    return rc;
}

void registry_clear_name(session_t *s)
{
    mutex_lock(&g_registry_mu);
    s->name[0] = '\0';
    mutex_unlock(&g_registry_mu);
}
