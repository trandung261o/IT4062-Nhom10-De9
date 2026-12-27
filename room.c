/*
 * room.c - Phòng thi: bảng phòng, thành viên, chấm điểm, luồng hẹn giờ.
 *
 * Quy tắc đồng bộ (xem thêm session.h):
 *  - g_rooms_mu bảo vệ việc cấp/thu hồi ô (in_use, id) và g_next_room_id.
 *    in_use và id chỉ được GHI khi giữ cả g_rooms_mu và room->mu, nên ĐỌC khi
 *    giữ một trong hai khóa là an toàn.
 *  - room->mu bảo vệ mọi trường còn lại của phòng.
 *  - Thứ tự khóa: g_rooms_mu -> room->mu -> session->mu.
 *  - Không gửi khi giữ khóa: dưới khóa chỉ gom danh sách người nhận (kèm
 *    session_hold) và dựng payload; gửi và session_release sau khi mở khóa.
 *  - g_kept_mu (hộp kết quả giữ lại) là khóa lá: được khóa khi đang giữ
 *    room->mu, nhưng khi giữ nó không khóa thêm gì.
 *
 * Rớt mạng khi đang thi (phòng EXAM RUNNING, chưa chấm): thành viên chuyển
 * sang "offline" (sess = NULL, graded = 0), đáp án vẫn giữ, đồng hồ vẫn chạy.
 * RESUME gắn phiên mới vào đúng chỗ đó. Hết giờ mà chưa quay lại thì luồng
 * hẹn giờ chấm và cất kết quả vào hộp kết quả để RESUME sau đó còn nhận được.
 */
#include "room.h"

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define OWNER_INDEX   0             /* chủ phòng luôn là thành viên vào sớm nhất */
#define FIRST_ROOM_ID 1
#define NSEC_PER_SEC  1000000000L
#define MAX_KEPT_RESULTS 256        /* hộp kết quả của người rớt mạng bị thu bài */
#define ANSWER_LINE_MAX  8          /* một dòng ANSWERS: "<q_no> <A-D>\n" */
#define ANSWERS_BUF_LEN  (MAX_QUESTIONS * ANSWER_LINE_MAX)

typedef struct {
    char name[NAME_MAX_LEN + 1];
    session_t *sess;                /* NULL khi đã chấm xong, hoặc offline (rớt
                                       mạng lúc đang thi, graded = 0) */
    char answers[MAX_QUESTIONS];    /* NO_ANSWER hoặc 'A'..'D' */
    int graded;                     /* đã chấm (nộp, hết giờ hoặc ngắt) */
    int correct;
} member_t;

typedef struct {
    pthread_mutex_t mu;
    pthread_cond_t cond;            /* đánh thức luồng hẹn giờ khi phòng kết thúc sớm */
    int in_use;
    int id;
    char name[NAME_MAX_LEN + 1];
    room_mode_t mode;
    room_state_t state;
    int duration;                   /* giây */
    struct timespec deadline;       /* theo CLOCK_MONOTONIC */
    exam_t exam;
    int member_count;
    member_t members[MAX_MEMBERS];  /* theo thứ tự vào phòng */
} room_t;

/* Danh sách người nhận gom dưới khóa, gửi sau khi mở khóa */
typedef struct {
    session_t *sess[MAX_MEMBERS];
    int correct[MAX_MEMBERS];       /* chỉ dùng cho RESULT */
    int count;
} target_list_t;

typedef struct {
    int slot;
    int id;
} timer_arg_t;

/* Kết quả của người rớt mạng bị thu bài khi hết giờ: phòng được xóa ngay như
 * cũ, kết quả nằm lại đây RESULT_KEEP_SEC giây chờ người đó RESUME. */
typedef struct {
    int used;
    int room_id;
    char name[NAME_MAX_LEN + 1];
    int correct;
    int total;
    time_t expire;                  /* giây, theo CLOCK_MONOTONIC */
} kept_result_t;

static room_t g_rooms[MAX_ROOMS];
static pthread_mutex_t g_rooms_mu = PTHREAD_MUTEX_INITIALIZER;
static int g_next_room_id = FIRST_ROOM_ID;
static kept_result_t g_kept[MAX_KEPT_RESULTS];
static pthread_mutex_t g_kept_mu = PTHREAD_MUTEX_INITIALIZER;

/**
 * @function now_monotonic: Đọc đồng hồ CLOCK_MONOTONIC (không bị ảnh hưởng
 * khi đổi giờ hệ thống).
 *
 * @param ts: Nơi ghi thời điểm hiện tại.
 *
 * @return: Không có. Lỗi clock_gettime là lỗi hệ thống nghiêm trọng: abort.
 */
static void now_monotonic(struct timespec *ts)
{
    if (clock_gettime(CLOCK_MONOTONIC, ts) != 0) {
        perror("clock_gettime");
        abort();
    }
}

/**
 * @function seconds_left: Số giây còn lại tới hạn chót, làm tròn lên. Gọi khi
 * giữ room->mu.
 *
 * @param r: Phòng EXAM đang RUNNING.
 *
 * @return: Số giây còn lại, 0 nếu đã quá hạn.
 */
static int seconds_left(const room_t *r)
{
    struct timespec now;
    now_monotonic(&now);

    long sec = (long)(r->deadline.tv_sec - now.tv_sec);
    long nsec = r->deadline.tv_nsec - now.tv_nsec;
    if (nsec < 0) {
        sec--;
        nsec += NSEC_PER_SEC;
    }
    if (sec < 0)
        return 0;
    return (int)(sec + (nsec > 0 ? 1 : 0));
}

/**
 * @function exam_time_over: Kiểm tra phòng EXAM đã quá hạn chót theo đồng hồ
 * server (kể cả khi luồng hẹn giờ chưa kịp chạy). Gọi khi giữ room->mu.
 *
 * @param r: Phòng.
 *
 * @return: 1 nếu là phòng EXAM đã quá hạn.
 *          0 nếu chưa, hoặc phòng PRACTICE.
 */
static int exam_time_over(const room_t *r)
{
    return r->mode == ROOM_MODE_EXAM && seconds_left(r) == 0;
}

/**
 * @function mode_text: Đổi chế độ phòng sang chuỗi giao thức.
 *
 * @param mode: Chế độ phòng.
 *
 * @return: "EXAM" hoặc "PRACTICE".
 */
static const char *mode_text(room_mode_t mode)
{
    return mode == ROOM_MODE_EXAM ? STR_MODE_EXAM : STR_MODE_PRACTICE;
}

/**
 * @function state_text: Đổi trạng thái phòng sang chuỗi giao thức.
 *
 * @param state: Trạng thái phòng.
 *
 * @return: "WAITING", "RUNNING" hoặc "FINISHED".
 */
static const char *state_text(room_state_t state)
{
    switch (state) {
    case ROOM_WAITING:
        return STR_STATE_WAITING;
    case ROOM_RUNNING:
        return STR_STATE_RUNNING;
    default:
        return STR_STATE_FINISHED;
    }
}

/**
 * @function find_member: Tìm thành viên theo phiên. Gọi khi giữ room->mu.
 *
 * @param r: Phòng.
 * @param s: Phiên cần tìm.
 *
 * @return: Chỉ số thành viên, hoặc -1 nếu không có.
 */
static int find_member(const room_t *r, const session_t *s)
{
    for (int i = 0; i < r->member_count; i++) {
        if (r->members[i].sess == s)
            return i;
    }
    return -1;
}

/**
 * @function find_member_by_name: Tìm thành viên theo tên. Gọi khi giữ room->mu.
 *
 * @param r: Phòng.
 * @param name: Tên thí sinh.
 *
 * @return: Chỉ số thành viên, hoặc -1 nếu không có.
 */
static int find_member_by_name(const room_t *r, const char *name)
{
    for (int i = 0; i < r->member_count; i++) {
        if (strcmp(r->members[i].name, name) == 0)
            return i;
    }
    return -1;
}

/**
 * @function keep_result: Cất kết quả của một thí sinh offline vào hộp kết quả.
 * Hộp đầy thì ghi đè ô sắp hết hạn nhất. Có thể gọi khi giữ room->mu (g_kept_mu
 * là khóa lá).
 *
 * @param room_id: Id phòng.
 * @param name: Tên thí sinh.
 * @param correct: Số câu đúng.
 * @param total: Tổng số câu.
 *
 * @return: Không có.
 */
static void keep_result(int room_id, const char *name, int correct, int total)
{
    struct timespec now;
    now_monotonic(&now);

    mutex_lock(&g_kept_mu);
    int pick = 0;
    for (int i = 0; i < MAX_KEPT_RESULTS; i++) {
        if (!g_kept[i].used || g_kept[i].expire <= now.tv_sec) {
            pick = i;               /* ô trống hoặc đã hết hạn */
            break;
        }
        if (g_kept[i].expire < g_kept[pick].expire)
            pick = i;
    }
    kept_result_t *k = &g_kept[pick];
    k->used = 1;
    k->room_id = room_id;
    snprintf(k->name, sizeof(k->name), "%s", name);
    k->correct = correct;
    k->total = total;
    k->expire = now.tv_sec + RESULT_KEEP_SEC;
    mutex_unlock(&g_kept_mu);
}

/**
 * @function take_result: Lấy (và xóa) kết quả đã cất của một thí sinh.
 *
 * @param room_id: Id phòng.
 * @param name: Tên thí sinh.
 * @param correct: Nơi ghi số câu đúng.
 * @param total: Nơi ghi tổng số câu.
 *
 * @return: 0 nếu có kết quả còn hạn.
 *          -1 nếu không có.
 */
static int take_result(int room_id, const char *name, int *correct, int *total)
{
    struct timespec now;
    now_monotonic(&now);

    int rc = -1;
    mutex_lock(&g_kept_mu);
    for (int i = 0; i < MAX_KEPT_RESULTS; i++) {
        kept_result_t *k = &g_kept[i];
        if (k->used && k->room_id == room_id && strcmp(k->name, name) == 0
            && k->expire > now.tv_sec) {
            *correct = k->correct;
            *total = k->total;
            k->used = 0;
            rc = 0;
            break;
        }
    }
    mutex_unlock(&g_kept_mu);
    return rc;
}

/**
 * @function format_answers: Dựng payload ANSWERS: mỗi câu đã trả lời một dòng
 * "<q_no> <A-D>". Gọi khi giữ room->mu.
 *
 * @param m: Thành viên.
 * @param count: Số câu của đề.
 * @param buf: Bộ đệm, ít nhất ANSWERS_BUF_LEN byte.
 *
 * @return: Độ dài payload (0 nếu chưa trả lời câu nào).
 */
static int format_answers(const member_t *m, int count, char *buf)
{
    int used = 0;
    buf[0] = '\0';
    for (int q = 0; q < count; q++) {
        if (m->answers[q] == NO_ANSWER)
            continue;
        size_t rem = ANSWERS_BUF_LEN - (size_t)used;
        int n = snprintf(buf + used, rem, "%s%d %c",
                         used > 0 ? "\n" : "", q + 1, m->answers[q]);
        if (n <= 0 || (size_t)n >= rem)
            break;
        used += n;
    }
    return used;
}

/**
 * @function add_member: Thêm phiên vào cuối danh sách thành viên, giữ một
 * tham chiếu tới phiên, chuyển phiên sang IN_ROOM. Gọi khi giữ room->mu và
 * phòng còn chỗ.
 *
 * @param r: Phòng.
 * @param slot: Chỉ số ô của phòng.
 * @param s: Phiên.
 *
 * @return: Không có.
 */
static void add_member(room_t *r, int slot, session_t *s)
{
    member_t *m = &r->members[r->member_count++];
    memset(m, 0, sizeof(*m));
    snprintf(m->name, sizeof(m->name), "%s", s->name);
    session_hold(s);
    m->sess = s;
    session_enter_room(s, slot, r->id);
}

/**
 * @function remove_member: Xóa thành viên, dồn mảng để giữ thứ tự vào phòng
 * (thành viên vào sớm nhất trở thành chủ phòng). Gọi khi giữ room->mu.
 *
 * @param r: Phòng.
 * @param idx: Chỉ số thành viên.
 *
 * @return: Tham chiếu phiên mà thành viên đang giữ (có thể NULL); người gọi
 *          session_release sau khi mở khóa.
 */
static session_t *remove_member(room_t *r, int idx)
{
    session_t *s = r->members[idx].sess;
    memmove(&r->members[idx], &r->members[idx + 1],
            (size_t)(r->member_count - idx - 1) * sizeof(member_t));
    r->member_count--;
    return s;
}

/**
 * @function collect_members: Gom mọi thành viên còn kết nối (trừ except) vào
 * danh sách người nhận, giữ tham chiếu từng phiên. Gọi khi giữ room->mu.
 *
 * @param r: Phòng.
 * @param except: Phiên bị loại trừ, có thể NULL.
 * @param out: Danh sách người nhận (được xóa trước khi gom).
 *
 * @return: Không có.
 */
static void collect_members(const room_t *r, const session_t *except, target_list_t *out)
{
    out->count = 0;
    for (int i = 0; i < r->member_count; i++) {
        session_t *s = r->members[i].sess;
        if (s != NULL && s != except) {
            session_hold(s);
            out->sess[out->count++] = s;
        }
    }
}

/**
 * @function deliver: Gửi cùng một thông điệp tới mọi người nhận rồi trả tham
 * chiếu. Gọi khi KHÔNG giữ khóa nào.
 *
 * @param list: Danh sách người nhận.
 * @param type: Mã loại thông điệp.
 * @param payload: Payload.
 * @param len: Độ dài payload.
 *
 * @return: Không có. Người nhận gửi lỗi bị session_send ngắt kết nối.
 */
static void deliver(target_list_t *list, uint8_t type, const char *payload, size_t len)
{
    for (int i = 0; i < list->count; i++) {
        session_send(list->sess[i], type, payload, len);
        session_release(list->sess[i]);
    }
    list->count = 0;
}

/**
 * @function grade_member: Chấm thành viên từ đáp án đã lưu, đánh dấu đã chấm.
 * Gọi khi giữ room->mu.
 *
 * @param r: Phòng.
 * @param idx: Chỉ số thành viên.
 *
 * @return: Số câu đúng.
 */
static int grade_member(room_t *r, int idx)
{
    member_t *m = &r->members[idx];
    m->correct = exam_grade(&r->exam, m->answers);
    m->graded = 1;
    return m->correct;
}

/**
 * @function finish_if_all_graded: Chuyển phòng EXAM sang FINISHED nếu mọi thí
 * sinh đã được chấm, đánh thức luồng hẹn giờ. Gọi khi giữ room->mu.
 *
 * @param r: Phòng.
 *
 * @return: 1 nếu phòng đã FINISHED.
 *          0 nếu còn thí sinh chưa chấm.
 */
static int finish_if_all_graded(room_t *r)
{
    if (r->state == ROOM_FINISHED)
        return 1;
    for (int i = 0; i < r->member_count; i++) {
        if (!r->members[i].graded)
            return 0;
    }
    r->state = ROOM_FINISHED;
    int rc = pthread_cond_broadcast(&r->cond);
    if (rc != 0)
        fprintf(stderr, "pthread_cond_broadcast: %s\n", strerror(rc));
    return 1;
}

/**
 * @function lock_session_room: Khóa phòng mà phiên đang ở và tìm thành viên
 * tương ứng.
 *
 * @param s: Phiên.
 * @param slot: Nơi ghi chỉ số ô phòng.
 * @param idx: Nơi ghi chỉ số thành viên.
 *
 * @return: Con trỏ phòng ĐANG GIỮ room->mu nếu tìm thấy.
 *          NULL nếu phiên không ở phòng nào (không giữ khóa nào).
 */
static room_t *lock_session_room(session_t *s, int *slot, int *idx)
{
    int room_id;
    if (session_get_state(s, slot, &room_id) != SESS_IN_ROOM)
        return NULL;

    room_t *r = &g_rooms[*slot];
    mutex_lock(&r->mu);
    if (r->in_use && r->id == room_id) {
        *idx = find_member(r, s);
        if (*idx >= 0)
            return r;
    }
    mutex_unlock(&r->mu);
    return NULL;
}

/**
 * @function room_free_if_done: Thu hồi ô phòng nếu phòng đã FINISHED hoặc
 * rỗng. Khóa g_rooms_mu rồi room->mu theo đúng thứ tự. Gọi khi KHÔNG giữ khóa.
 *
 * @param slot: Chỉ số ô.
 * @param id: Id phòng; ô đã được dùng cho phòng khác thì bỏ qua.
 *
 * @return: Không có.
 */
static void room_free_if_done(int slot, int id)
{
    target_list_t leftovers;
    leftovers.count = 0;
    int freed = 0;
    room_t *r = &g_rooms[slot];

    mutex_lock(&g_rooms_mu);
    mutex_lock(&r->mu);
    if (r->in_use && r->id == id
        && (r->state == ROOM_FINISHED || r->member_count == 0)) {
        for (int i = 0; i < r->member_count; i++) {
            if (r->members[i].sess != NULL) {
                leftovers.sess[leftovers.count++] = r->members[i].sess;
                r->members[i].sess = NULL;
            }
        }
        r->member_count = 0;
        r->in_use = 0;
        int rc = pthread_cond_broadcast(&r->cond);  /* luồng hẹn giờ (nếu còn) thoát */
        if (rc != 0)
            fprintf(stderr, "pthread_cond_broadcast: %s\n", strerror(rc));
        freed = 1;
    }
    mutex_unlock(&r->mu);
    mutex_unlock(&g_rooms_mu);

    for (int i = 0; i < leftovers.count; i++)
        session_release(leftovers.sess[i]);
    if (freed)
        printf("[room %d] closed\n", id);
}

/**
 * @function timer_main: Luồng hẹn giờ của một phòng EXAM. Ngủ trên biến điều
 * kiện tới hạn chót (CLOCK_MONOTONIC), không busy-wait. Hết giờ thì chấm mọi
 * thí sinh chưa chấm, gửi RESULT ... TIMEOUT (người đang offline: cất kết quả
 * vào hộp kết quả), chuyển phòng sang FINISHED và thu hồi ô. Thoát sớm nếu
 * phòng đã kết thúc hoặc bị thu hồi.
 *
 * @param arg: timer_arg_t cấp phát động; luồng giải phóng.
 *
 * @return: NULL.
 */
static void *timer_main(void *arg)
{
    timer_arg_t targ = *(timer_arg_t *)arg;
    free(arg);

    room_t *r = &g_rooms[targ.slot];
    target_list_t results;
    results.count = 0;
    int total = 0;
    int finished_here = 0;
    int kept = 0;

    mutex_lock(&r->mu);
    while (r->in_use && r->id == targ.id && r->state == ROOM_RUNNING) {
        int rc = pthread_cond_timedwait(&r->cond, &r->mu, &r->deadline);
        if (rc == ETIMEDOUT)
            break;
        if (rc != 0) {
            fprintf(stderr, "pthread_cond_timedwait: %s\n", strerror(rc));
            break;
        }
        /* rc == 0: bị đánh thức hoặc đánh thức giả, kiểm tra lại điều kiện */
    }

    if (r->in_use && r->id == targ.id && r->state == ROOM_RUNNING) {
        for (int i = 0; i < r->member_count; i++) {
            member_t *m = &r->members[i];
            if (m->graded)
                continue;
            int correct = grade_member(r, i);
            if (m->sess != NULL) {
                session_enter_lobby(m->sess);
                results.sess[results.count] = m->sess;   /* chuyển tham chiếu */
                results.correct[results.count] = correct;
                results.count++;
                m->sess = NULL;
            } else {
                keep_result(r->id, m->name, correct, r->exam.count);  /* offline */
                kept++;
            }
        }
        r->state = ROOM_FINISHED;
        finished_here = 1;
    }
    total = r->exam.count;
    mutex_unlock(&r->mu);

    for (int i = 0; i < results.count; i++) {
        char text[SHORT_MSG_LEN];
        snprintf(text, sizeof(text), "%d %d %s", results.correct[i], total,
                 STR_RESULT_TIMEOUT);
        session_send_text(results.sess[i], MSG_RESULT, text);
        session_release(results.sess[i]);
    }
    if (finished_here) {
        printf("[room %d] time is up, %d result(s) sent, %d kept for offline\n",
               targ.id, results.count, kept);
        room_free_if_done(targ.slot, targ.id);
    }
    return NULL;
}

int room_init_all(void)
{
    pthread_condattr_t attr;
    if (pthread_condattr_init(&attr) != 0)
        return -1;
    if (pthread_condattr_setclock(&attr, CLOCK_MONOTONIC) != 0) {
        pthread_condattr_destroy(&attr);
        return -1;
    }

    int rc = 0;
    for (int i = 0; i < MAX_ROOMS && rc == 0; i++) {
        if (pthread_mutex_init(&g_rooms[i].mu, NULL) != 0
            || pthread_cond_init(&g_rooms[i].cond, &attr) != 0)
            rc = -1;
        g_rooms[i].in_use = 0;
    }
    pthread_condattr_destroy(&attr);
    return rc;
}

int room_list(char *buf, size_t cap)
{
    size_t used = 0;
    buf[0] = '\0';

    mutex_lock(&g_rooms_mu);
    for (int i = 0; i < MAX_ROOMS; i++) {
        room_t *r = &g_rooms[i];
        mutex_lock(&r->mu);
        if (r->in_use) {
            int n = snprintf(buf + used, cap - used, "%s%d %s %s %d %s",
                             used > 0 ? "\n" : "", r->id, mode_text(r->mode),
                             state_text(r->state), r->member_count, r->name);
            if (n > 0 && (size_t)n < cap - used)
                used += (size_t)n;
            else
                buf[used] = '\0';   /* không vừa: bỏ dòng này */
        }
        mutex_unlock(&r->mu);
    }
    mutex_unlock(&g_rooms_mu);
    return (int)used;
}

int room_create(session_t *s, room_mode_t mode, const exam_t *exam,
                int seconds, const char *name)
{
    char *paper = NULL;
    int paper_len = 0;

    /* Dựng PAPER từ bản đề cục bộ, ngoài khóa */
    if (mode == ROOM_MODE_PRACTICE) {
        paper = malloc(MAX_PAYLOAD);
        if (paper == NULL)
            return ERR_BUSY;
        paper_len = exam_format_paper(exam, PRACTICE_SECONDS, paper, MAX_PAYLOAD);
        if (paper_len < 0) {
            free(paper);
            return ERR_NO_EXAM;
        }
    }

    mutex_lock(&g_rooms_mu);
    int slot = -1;
    for (int i = 0; i < MAX_ROOMS; i++) {
        if (!g_rooms[i].in_use) {
            slot = i;
            break;
        }
    }
    if (slot < 0) {
        mutex_unlock(&g_rooms_mu);
        free(paper);
        return ERR_BUSY;
    }

    room_t *r = &g_rooms[slot];
    mutex_lock(&r->mu);
    r->in_use = 1;
    r->id = g_next_room_id++;
    snprintf(r->name, sizeof(r->name), "%s", name);
    r->mode = mode;
    r->state = (mode == ROOM_MODE_EXAM) ? ROOM_WAITING : ROOM_RUNNING;
    r->duration = seconds;
    r->exam = *exam;
    r->member_count = 0;
    add_member(r, slot, s);
    int room_id = r->id;
    mutex_unlock(&r->mu);
    mutex_unlock(&g_rooms_mu);

    printf("[room %d] created by %s: %s %s %ds %s\n", room_id, s->name,
           mode_text(mode), exam->id, seconds, name);

    char text[SHORT_MSG_LEN];
    snprintf(text, sizeof(text), "%d", room_id);
    if (session_send_text(s, MSG_OK, text) == 0 && paper != NULL)
        session_send(s, MSG_PAPER, paper, (size_t)paper_len);
    free(paper);
    return 0;
}

int room_join(session_t *s, int room_id)
{
    char *paper = malloc(MAX_PAYLOAD);      /* cấp trước, ngoài khóa */
    if (paper == NULL)
        return ERR_BUSY;

    mutex_lock(&g_rooms_mu);
    room_t *r = NULL;
    int slot = -1;
    for (int i = 0; i < MAX_ROOMS; i++) {
        if (g_rooms[i].in_use && g_rooms[i].id == room_id) {
            slot = i;
            r = &g_rooms[i];
            break;
        }
    }
    if (r == NULL) {
        mutex_unlock(&g_rooms_mu);
        free(paper);
        return ERR_NO_ROOM;
    }
    mutex_lock(&r->mu);                     /* khóa phòng trước khi nhả bảng */
    mutex_unlock(&g_rooms_mu);

    if ((r->mode == ROOM_MODE_EXAM && r->state != ROOM_WAITING)
        || r->member_count >= MAX_MEMBERS) {
        mutex_unlock(&r->mu);
        free(paper);
        return ERR_CANNOT_JOIN;
    }

    int paper_len = -1;
    if (r->mode == ROOM_MODE_PRACTICE)
        paper_len = exam_format_paper(&r->exam, PRACTICE_SECONDS, paper, MAX_PAYLOAD);

    /* Tên những người đã ở trong phòng, theo thứ tự vào (người đầu là chủ phòng) */
    char names[MAX_MEMBERS][NAME_MAX_LEN + 1];    /* ~3,4 KB trên stack của luồng */
    int name_count = 0;
    for (int i = 0; i < r->member_count; i++)
        snprintf(names[name_count++], NAME_MAX_LEN + 1, "%s", r->members[i].name);

    target_list_t others;
    collect_members(r, NULL, &others);      /* gom trước khi thêm người mới */
    add_member(r, slot, s);
    mutex_unlock(&r->mu);

    char text[SHORT_MSG_LEN];
    snprintf(text, sizeof(text), "%d", room_id);
    int rc = session_send_text(s, MSG_OK, text);
    if (rc == 0 && paper_len >= 0)
        rc = session_send(s, MSG_PAPER, paper, (size_t)paper_len);
    for (int i = 0; i < name_count && rc == 0; i++) {
        snprintf(text, sizeof(text), "%s %.*s", STR_EVENT_JOINED, NAME_MAX_LEN, names[i]);
        rc = session_send_text(s, MSG_EVENT, text);
    }
    free(paper);

    snprintf(text, sizeof(text), "%s %s", STR_EVENT_JOINED, s->name);
    deliver(&others, MSG_EVENT, text, strlen(text));
    return 0;
}

int room_start(session_t *s)
{
    char *paper = malloc(MAX_PAYLOAD);
    timer_arg_t *targ = malloc(sizeof(*targ));
    if (paper == NULL || targ == NULL) {
        free(paper);
        free(targ);
        return ERR_BUSY;
    }

    int slot, idx;
    room_t *r = lock_session_room(s, &slot, &idx);
    int err = 0;
    if (r == NULL)
        err = ERR_BAD_STATE;
    else if (r->mode != ROOM_MODE_EXAM || r->state != ROOM_WAITING)
        err = ERR_BAD_STATE;
    else if (idx != OWNER_INDEX)
        err = ERR_NOT_OWNER;
    if (err != 0) {
        if (r != NULL)
            mutex_unlock(&r->mu);
        free(paper);
        free(targ);
        return err;
    }

    int paper_len = exam_format_paper(&r->exam, r->duration, paper, MAX_PAYLOAD);
    if (paper_len < 0) {
        mutex_unlock(&r->mu);
        free(paper);
        free(targ);
        return ERR_NO_EXAM;
    }

    /* Bắt đầu đếm giờ, tạo luồng hẹn giờ (luồng này chờ tới khi ta nhả khóa) */
    now_monotonic(&r->deadline);
    r->deadline.tv_sec += r->duration;
    r->state = ROOM_RUNNING;
    targ->slot = slot;
    targ->id = r->id;

    pthread_t tid;
    int rc = pthread_create(&tid, NULL, timer_main, targ);
    if (rc != 0) {
        fprintf(stderr, "pthread_create(timer): %s\n", strerror(rc));
        r->state = ROOM_WAITING;            /* hoàn tác */
        mutex_unlock(&r->mu);
        free(paper);
        free(targ);
        return ERR_BUSY;
    }
    rc = pthread_detach(tid);
    if (rc != 0)
        fprintf(stderr, "pthread_detach(timer): %s\n", strerror(rc));

    target_list_t everyone;
    collect_members(r, NULL, &everyone);
    int room_id = r->id;
    int members = r->member_count;
    mutex_unlock(&r->mu);

    printf("[room %d] started, %d member(s)\n", room_id, members);
    session_send_text(s, MSG_OK, STR_STARTED);
    deliver(&everyone, MSG_PAPER, paper, (size_t)paper_len);
    free(paper);
    return 0;
}

int room_answer(session_t *s, int q_no, char choice)
{
    int slot, idx;
    room_t *r = lock_session_room(s, &slot, &idx);
    if (r == NULL)
        return ERR_BAD_STATE;

    member_t *m = &r->members[idx];
    int err = 0;
    if (r->state == ROOM_WAITING)
        err = ERR_BAD_STATE;
    else if (r->state == ROOM_FINISHED || m->graded || exam_time_over(r))
        err = ERR_FINISHED;
    else if (q_no < 1 || q_no > r->exam.count
             || choice < CHOICE_FIRST || choice > CHOICE_LAST)
        err = ERR_BAD_ANSWER;
    if (err != 0) {
        mutex_unlock(&r->mu);
        return err;
    }

    m->answers[q_no - 1] = choice;          /* trả lời lại thì ghi đè */
    char text[SHORT_MSG_LEN];
    if (r->mode == ROOM_MODE_EXAM) {
        snprintf(text, sizeof(text), "%s %d", STR_ACK_SAVED, q_no);
    } else {
        char right = r->exam.questions[q_no - 1].answer;
        if (choice == right)
            snprintf(text, sizeof(text), "%s %d", STR_ACK_CORRECT, q_no);
        else
            snprintf(text, sizeof(text), "%s %d %c", STR_ACK_WRONG, q_no, right);
    }
    mutex_unlock(&r->mu);

    session_send_text(s, MSG_ANS_ACK, text);
    return 0;
}

int room_submit(session_t *s)
{
    int slot, idx;
    room_t *r = lock_session_room(s, &slot, &idx);
    if (r == NULL)
        return ERR_BAD_STATE;

    member_t *m = &r->members[idx];
    if (r->state == ROOM_WAITING) {
        mutex_unlock(&r->mu);
        return ERR_BAD_STATE;
    }
    if (r->state == ROOM_FINISHED || m->graded || exam_time_over(r)) {
        mutex_unlock(&r->mu);
        return ERR_FINISHED;                /* hết giờ: luồng hẹn giờ gửi RESULT TIMEOUT */
    }

    int correct = grade_member(r, idx);
    int total = r->exam.count;
    int room_id = r->id;
    int need_free = 0;
    session_t *own_ref;
    target_list_t others;
    others.count = 0;

    if (r->mode == ROOM_MODE_PRACTICE) {
        own_ref = remove_member(r, idx);
        collect_members(r, NULL, &others);
        need_free = (r->member_count == 0);
    } else {
        own_ref = m->sess;
        m->sess = NULL;
        need_free = finish_if_all_graded(r);
    }
    session_enter_lobby(s);
    mutex_unlock(&r->mu);

    char text[SHORT_MSG_LEN];
    snprintf(text, sizeof(text), "%d %d %s", correct, total, STR_RESULT_SUBMITTED);
    session_send_text(s, MSG_RESULT, text);
    session_release(own_ref);

    snprintf(text, sizeof(text), "%s %s", STR_EVENT_LEFT, s->name);
    deliver(&others, MSG_EVENT, text, strlen(text));
    if (need_free)
        room_free_if_done(slot, room_id);
    return 0;
}

int room_time(session_t *s)
{
    int slot, idx;
    room_t *r = lock_session_room(s, &slot, &idx);
    if (r == NULL)
        return ERR_BAD_STATE;

    int err = 0;
    int secs = 0;
    if (r->state == ROOM_WAITING)
        err = ERR_BAD_STATE;
    else if (r->state == ROOM_FINISHED || r->members[idx].graded)
        err = ERR_FINISHED;
    else if (r->mode == ROOM_MODE_EXAM)
        secs = seconds_left(r);
    mutex_unlock(&r->mu);
    if (err != 0)
        return err;

    char text[SHORT_MSG_LEN];
    snprintf(text, sizeof(text), "%d", secs);
    session_send_text(s, MSG_TIME_LEFT, text);
    return 0;
}

void room_leave(session_t *s, leave_reason_t reason)
{
    int slot, idx;
    room_t *r = lock_session_room(s, &slot, &idx);
    if (r == NULL)
        return;

    int room_id = r->id;
    int need_free = 0;
    session_t *own_ref;
    target_list_t others;
    others.count = 0;
    char new_owner[NAME_MAX_LEN + 1] = "";

    if (r->mode == ROOM_MODE_PRACTICE || r->state == ROOM_WAITING) {
        /* Rời hẳn phòng; nếu là chủ phòng, người vào sớm nhất lên thay */
        own_ref = remove_member(r, idx);
        collect_members(r, NULL, &others);
        need_free = (r->member_count == 0);
        if (r->state == ROOM_WAITING && idx == OWNER_INDEX && r->member_count > 0)
            snprintf(new_owner, sizeof(new_owner), "%s", r->members[OWNER_INDEX].name);
    } else if (reason == LEAVE_DISCONNECT) {
        /* EXAM RUNNING, rớt mạng: chuyển sang offline, giữ đáp án, chưa chấm.
         * Hết giờ mà chưa RESUME thì luồng hẹn giờ chấm. */
        member_t *m = &r->members[idx];
        own_ref = m->sess;
        m->sess = NULL;
        printf("[room %d] %s offline, answers kept\n", room_id, m->name);
    } else {
        /* EXAM RUNNING, QUIT chủ động: chấm từ đáp án đã lưu, coi như đã nộp */
        member_t *m = &r->members[idx];
        int correct = grade_member(r, idx);
        printf("[room %d] %s quit, graded %d/%d\n", room_id, m->name,
               correct, r->exam.count);
        own_ref = m->sess;
        m->sess = NULL;
        need_free = finish_if_all_graded(r);
    }
    session_enter_lobby(s);
    mutex_unlock(&r->mu);

    session_release(own_ref);
    char text[SHORT_MSG_LEN];
    if (others.count > 0 && new_owner[0] != '\0') {
        /* Hai thông điệp cho cùng nhóm người: gom lại lần nữa cho EVENT OWNER */
        target_list_t again = others;
        for (int i = 0; i < again.count; i++)
            session_hold(again.sess[i]);
        snprintf(text, sizeof(text), "%s %s", STR_EVENT_LEFT, s->name);
        deliver(&others, MSG_EVENT, text, strlen(text));
        snprintf(text, sizeof(text), "%s %s", STR_EVENT_OWNER, new_owner);
        deliver(&again, MSG_EVENT, text, strlen(text));
    } else {
        snprintf(text, sizeof(text), "%s %s", STR_EVENT_LEFT, s->name);
        deliver(&others, MSG_EVENT, text, strlen(text));
    }
    if (need_free)
        room_free_if_done(slot, room_id);
}

int room_resume(session_t *s, int room_id)
{
    enum { RESUME_FAIL, RESUME_CONTINUE, RESUME_TIMEOUT_NOW, RESUME_KEPT } action = RESUME_FAIL;
    char *paper = malloc(MAX_PAYLOAD);
    char answers[ANSWERS_BUF_LEN];
    if (paper == NULL)
        return ERR_BUSY;

    int slot = -1;
    int paper_len = 0, answers_len = 0;
    int correct = 0, total = 0;
    int need_free = 0;

    mutex_lock(&g_rooms_mu);
    room_t *r = NULL;
    for (int i = 0; i < MAX_ROOMS; i++) {
        if (g_rooms[i].in_use && g_rooms[i].id == room_id) {
            slot = i;
            r = &g_rooms[i];
            break;
        }
    }
    if (r != NULL)
        mutex_lock(&r->mu);                 /* khóa phòng trước khi nhả bảng */
    mutex_unlock(&g_rooms_mu);

    if (r != NULL) {
        int idx = find_member_by_name(r, s->name);
        member_t *m = (idx >= 0) ? &r->members[idx] : NULL;
        /* Chỉ nhận chỗ của người đang offline: không bao giờ đá người đang online */
        if (m != NULL && m->sess == NULL && !m->graded
            && r->mode == ROOM_MODE_EXAM && r->state == ROOM_RUNNING) {
            if (exam_time_over(r)) {
                /* Đã quá hạn, luồng hẹn giờ chưa kịp chấm: chấm luôn ở đây */
                correct = grade_member(r, idx);
                total = r->exam.count;
                need_free = finish_if_all_graded(r);
                action = RESUME_TIMEOUT_NOW;
            } else {
                session_hold(s);
                m->sess = s;
                session_enter_room(s, slot, r->id);
                paper_len = exam_format_paper(&r->exam, seconds_left(r), paper, MAX_PAYLOAD);
                answers_len = format_answers(m, r->exam.count, answers);
                action = RESUME_CONTINUE;
            }
        }
        mutex_unlock(&r->mu);
    }

    /* Phòng đã xóa hoặc đã chấm: có thể còn kết quả trong hộp kết quả */
    if (action == RESUME_FAIL && take_result(room_id, s->name, &correct, &total) == 0)
        action = RESUME_KEPT;

    if (action == RESUME_FAIL) {
        free(paper);
        return ERR_NO_RESUME;
    }

    printf("[room %d] %s resumed%s\n", room_id, s->name,
           action == RESUME_CONTINUE ? "" : " after time is up");
    if (action == RESUME_CONTINUE) {
        if (session_send_text(s, MSG_OK, STR_RESUMED) == 0
            && session_send(s, MSG_PAPER, paper, (size_t)paper_len) == 0)
            session_send(s, MSG_ANSWERS, answers, (size_t)answers_len);
    } else {
        char text[SHORT_MSG_LEN];
        session_enter_lobby(s);
        snprintf(text, sizeof(text), "%d %d %s", correct, total, STR_RESULT_TIMEOUT);
        session_send_text(s, MSG_RESULT, text);
    }
    free(paper);
    if (need_free)
        room_free_if_done(slot, room_id);
    return 0;
}

int room_is_running_exam(session_t *s)
{
    int slot, idx;
    room_t *r = lock_session_room(s, &slot, &idx);
    if (r == NULL)
        return 0;
    int running = (r->mode == ROOM_MODE_EXAM && r->state == ROOM_RUNNING
                   && !r->members[idx].graded);
    mutex_unlock(&r->mu);
    return running;
}

int room_name_reserved(const char *name)
{
    int reserved = 0;
    mutex_lock(&g_rooms_mu);
    for (int i = 0; i < MAX_ROOMS && !reserved; i++) {
        room_t *r = &g_rooms[i];
        mutex_lock(&r->mu);
        if (r->in_use && r->mode == ROOM_MODE_EXAM && r->state == ROOM_RUNNING) {
            int idx = find_member_by_name(r, name);
            reserved = (idx >= 0 && r->members[idx].sess == NULL && !r->members[idx].graded);
        }
        mutex_unlock(&r->mu);
    }
    mutex_unlock(&g_rooms_mu);
    return reserved;
}
