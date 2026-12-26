/*
 * session.h - Phiên của một kết nối client trên server.
 *
 * Vòng đời: phiên được tạo khi accept() (refs = 1, do luồng client giữ).
 * Phòng giữ thêm một tham chiếu cho mỗi thành viên, luồng đẩy thông điệp giữ
 * tạm một tham chiếu trong lúc gửi. close(fd) và free() chỉ xảy ra khi tham
 * chiếu cuối cùng được trả, nên không luồng nào gửi vào một fd đã bị đóng
 * và cấp lại cho kết nối khác.
 *
 * Thứ tự khóa toàn chương trình (chỉ được khóa theo chiều mũi tên):
 *   g_rooms_mu -> room->mu -> session->mu
 * session->send_mu, g_registry_mu và g_kept_mu (room.c) là khóa lá: khi giữ
 * chúng không khóa gì thêm. Không gọi send/recv khi đang giữ g_rooms_mu, room->mu, session->mu.
 */
#ifndef SESSION_H
#define SESSION_H

#include <netinet/in.h>
#include <pthread.h>
#include <stdint.h>
#include "proto.h"

#define PEER_STR_LEN (INET_ADDRSTRLEN + 8)  /* "ip:port" */
#define NO_ROOM_SLOT (-1)
#define NO_ROOM_ID   0

typedef enum {
    SESS_CONNECTED = 0,     /* chưa HELLO */
    SESS_LOBBY,             /* đã HELLO, chưa ở phòng nào */
    SESS_IN_ROOM,           /* đang là thành viên một phòng */
    SESS_STATE_COUNT
} session_state_t;

typedef struct session {
    int fd;
    char peer[PEER_STR_LEN];
    char name[NAME_MAX_LEN + 1];    /* ghi dưới g_registry_mu khi HELLO/RESUME; chỉ bị
                                       xóa khi RESUME thất bại, lúc phiên còn CONNECTED
                                       (chưa ở phòng nào nên luồng khác chưa đọc tên) */

    pthread_mutex_t mu;             /* bảo vệ state, room_slot, room_id, refs, kicked */
    session_state_t state;
    int room_slot;                  /* chỉ số ô trong bảng phòng */
    int room_id;                    /* id phòng, để phát hiện ô đã được dùng lại */
    int refs;
    int kicked;                     /* đã shutdown() socket */

    pthread_mutex_t send_mu;        /* mỗi lần chỉ một luồng gửi một khung */
} session_t;

/**
 * @function session_create: Cấp phát và khởi tạo phiên cho một socket vừa
 * accept(). refs ban đầu bằng 1.
 *
 * @param fd: Socket kết nối.
 * @param addr: Địa chỉ client do accept() trả về.
 *
 * @return: Con trỏ tới phiên mới.
 *          NULL nếu hết bộ nhớ hoặc không khởi tạo được mutex (fd không bị đóng).
 */
session_t *session_create(int fd, const struct sockaddr_in *addr);

/**
 * @function session_hold: Tăng số tham chiếu của phiên.
 *
 * @param s: Phiên.
 *
 * @return: Không có.
 */
void session_hold(session_t *s);

/**
 * @function session_release: Giảm số tham chiếu; tham chiếu cuối cùng thì
 * close(fd), hủy mutex và giải phóng phiên.
 *
 * @param s: Phiên.
 *
 * @return: Không có.
 */
void session_release(session_t *s);

/**
 * @function session_send: Gửi một khung tới client dưới khóa gửi riêng của
 * phiên. Gửi lỗi (client ngắt, quá SO_SNDTIMEO) thì gọi session_kick vì luồng
 * byte có thể đã mất đồng bộ.
 *
 * @param s: Phiên đích.
 * @param type: Mã loại thông điệp.
 * @param payload: Payload, có thể NULL khi len bằng 0.
 * @param len: Độ dài payload.
 *
 * @return: 0 nếu gửi đủ.
 *          -1 nếu gửi lỗi.
 */
int session_send(session_t *s, uint8_t type, const char *payload, size_t len);

/**
 * @function session_send_text: Gửi một khung có payload là chuỗi kết thúc '\0'.
 *
 * @param s: Phiên đích.
 * @param type: Mã loại thông điệp.
 * @param text: Payload dạng chuỗi.
 *
 * @return: 0 nếu gửi đủ.
 *          -1 nếu gửi lỗi.
 */
int session_send_text(session_t *s, uint8_t type, const char *text);

/**
 * @function session_send_error: Gửi ERR "<mã> <mô tả>".
 *
 * @param s: Phiên đích.
 * @param code: Mã lỗi.
 *
 * @return: 0 nếu gửi đủ.
 *          -1 nếu gửi lỗi.
 */
int session_send_error(session_t *s, int code);

/**
 * @function session_kick: shutdown() socket của phiên (một lần). recv() của
 * luồng client trả 0, luồng đó tự dọn dẹp như client ngắt kết nối.
 *
 * @param s: Phiên.
 *
 * @return: Không có.
 */
void session_kick(session_t *s);

/**
 * @function session_get_state: Đọc trạng thái phiên và phòng đang ở.
 *
 * @param s: Phiên.
 * @param slot: Nơi ghi chỉ số ô phòng, có thể NULL.
 * @param room_id: Nơi ghi id phòng, có thể NULL.
 *
 * @return: Trạng thái phiên.
 */
session_state_t session_get_state(session_t *s, int *slot, int *room_id);

/**
 * @function session_enter_room: Chuyển phiên sang IN_ROOM.
 *
 * @param s: Phiên.
 * @param slot: Chỉ số ô phòng.
 * @param room_id: Id phòng.
 *
 * @return: Không có.
 */
void session_enter_room(session_t *s, int slot, int room_id);

/**
 * @function session_enter_lobby: Chuyển phiên sang LOBBY (sau HELLO, sau khi
 * nhận RESULT hoặc rời phòng).
 *
 * @param s: Phiên.
 *
 * @return: Không có.
 */
void session_enter_lobby(session_t *s);

/**
 * @function registry_add: Ghi phiên vào bảng client đang kết nối.
 *
 * @param s: Phiên mới.
 *
 * @return: 0 nếu thành công.
 *          -1 nếu đã đủ MAX_CLIENTS.
 */
int registry_add(session_t *s);

/**
 * @function registry_remove: Xóa phiên khỏi bảng, giải phóng tên để người
 * khác dùng lại.
 *
 * @param s: Phiên.
 *
 * @return: Không có.
 */
void registry_remove(session_t *s);

/**
 * @function registry_set_name: Gán tên cho phiên nếu chưa ai dùng.
 *
 * @param s: Phiên.
 * @param name: Tên đã kiểm tra bằng proto_valid_name.
 *
 * @return: 0 nếu thành công.
 *          -1 nếu tên đã có người dùng.
 */
int registry_set_name(session_t *s, const char *name);

/**
 * @function registry_clear_name: Bỏ tên đã gán cho phiên (dùng khi RESUME
 * thất bại: phiên trở lại CONNECTED, chưa có tên).
 *
 * @param s: Phiên.
 *
 * @return: Không có.
 */
void registry_clear_name(session_t *s);

#endif /* SESSION_H */
