/*
 * exam.h - Đọc file đề exams/<exam_id>.txt, dựng payload PAPER và chấm điểm.
 * Mô-đun này không dùng khóa: mỗi exam_t thuộc về một nơi duy nhất (biến
 * cục bộ của luồng xử lý CREATE, hoặc bản sao trong phòng được room->mu bảo vệ).
 */
#ifndef EXAM_H
#define EXAM_H

#include <stddef.h>
#include "proto.h"

#define EXAM_LINE_MAX  1024     /* độ dài tối đa một dòng trong file đề */
#define EXAM_FILE_EXT  ".txt"
#define EXAM_LINE_TAG  "Q"      /* mỗi dòng câu hỏi bắt đầu bằng Q| */
#define EXAM_FIELDS    7        /* Q, câu hỏi, A, B, C, D, đáp án */
#define PAPER_LINE_EXTRA 8      /* "<q_no>|" + '\n', q_no tối đa 2 chữ số */
#define PAPER_HEAD_MAX 64       /* dòng đầu "<exam_id> <số câu> <giây>" */

/* PAPER lớn nhất phải vừa một khung */
_Static_assert(MAX_QUESTIONS * (EXAM_LINE_MAX + PAPER_LINE_EXTRA) + PAPER_HEAD_MAX
               <= MAX_PAYLOAD, "PAPER lon nhat vuot MAX_PAYLOAD");

typedef struct {
    char body[EXAM_LINE_MAX];   /* "<câu hỏi>|<A>|<B>|<C>|<D>", không có đáp án */
    char answer;                /* 'A'..'D' */
} question_t;

typedef struct {
    char id[NAME_MAX_LEN + 1];
    int count;                  /* 1..MAX_QUESTIONS */
    question_t questions[MAX_QUESTIONS];
} exam_t;

/**
 * @function exam_load: Đọc và kiểm tra file <dir>/<exam_id>.txt. Mỗi dòng
 * khác rỗng có dạng Q|<câu hỏi>|<A>|<B>|<C>|<D>|<đáp án A-D>.
 *
 * @param dir: Thư mục chứa đề.
 * @param exam_id: Mã đề, đã được kiểm tra bằng proto_valid_name.
 * @param exam: Nơi ghi đề đọc được.
 *
 * @return: 0 nếu thành công.
 *          -1 nếu không mở được file, file sai định dạng, rỗng hoặc quá
 *          MAX_QUESTIONS câu.
 */
int exam_load(const char *dir, const char *exam_id, exam_t *exam);

/**
 * @function exam_format_paper: Dựng payload PAPER (không kèm đáp án đúng).
 *
 * @param exam: Đề thi.
 * @param seconds_left: Số giây còn lại, 0 nghĩa là không giới hạn.
 * @param buf: Bộ đệm nhận payload.
 * @param cap: Kích thước bộ đệm.
 *
 * @return: Độ dài payload nếu thành công.
 *          -1 nếu bộ đệm không đủ.
 */
int exam_format_paper(const exam_t *exam, int seconds_left, char *buf, size_t cap);

/**
 * @function exam_grade: Đếm số câu trả lời đúng.
 *
 * @param exam: Đề thi.
 * @param answers: Mảng exam->count đáp án, NO_ANSWER nếu bỏ trống.
 *
 * @return: Số câu đúng.
 */
int exam_grade(const exam_t *exam, const char *answers);

#endif /* EXAM_H */
