/*
 * exam.c - Đọc file đề, dựng PAPER, chấm điểm.
 */
#include "exam.h"

#include <limits.h>
#include <stdio.h>
#include <string.h>

#define ASCII_DEL       0x7F
#define ASCII_SPACE     0x20
/* dòng đọc bằng fgets: nội dung + "\r\n" + '\0' */
#define LINE_BUF_SIZE   (EXAM_LINE_MAX + 3)

/**
 * @function has_control_char: Kiểm tra chuỗi có byte điều khiển ASCII hay không
 * (byte UTF-8 >= 0x80 được chấp nhận).
 *
 * @param text: Chuỗi cần kiểm tra.
 *
 * @return: 1 nếu có byte điều khiển.
 *          0 nếu không có.
 */
static int has_control_char(const char *text)
{
    for (const unsigned char *p = (const unsigned char *)text; *p != '\0'; p++) {
        if (*p < ASCII_SPACE || *p == ASCII_DEL)
            return 1;
    }
    return 0;
}

/**
 * @function parse_exam_line: Phân tích một dòng Q|<câu hỏi>|<A>|<B>|<C>|<D>|<X>
 * thành một câu hỏi.
 *
 * @param line: Dòng đã bỏ ký tự xuống dòng; bị sửa đổi.
 * @param question: Nơi ghi câu hỏi.
 *
 * @return: 0 nếu dòng hợp lệ.
 *          -1 nếu sai định dạng.
 */
static int parse_exam_line(char *line, question_t *question)
{
    if (has_control_char(line))
        return -1;

    char *last_sep = strrchr(line, PAPER_SEP);
    if (last_sep == NULL)
        return -1;

    /* Trường cuối là đáp án: đúng một ký tự A..D */
    const char *answer = last_sep + 1;
    if (strlen(answer) != 1 || answer[0] < CHOICE_FIRST || answer[0] > CHOICE_LAST)
        return -1;

    /* Phần trước đáp án, tách để đếm trường; body giữ nguyên bản chưa tách */
    *last_sep = '\0';
    char copy[LINE_BUF_SIZE];
    snprintf(copy, sizeof(copy), "%s", line);

    char *fields[EXAM_FIELDS];
    int count = proto_split(copy, PAPER_SEP, fields, EXAM_FIELDS - 1);
    if (count != EXAM_FIELDS - 1 || strcmp(fields[0], EXAM_LINE_TAG) != 0)
        return -1;

    /* body = mọi thứ sau "Q|" */
    const char *body = line + strlen(EXAM_LINE_TAG) + 1;
    size_t body_len = strlen(body);
    if (body_len >= sizeof(question->body))
        return -1;
    memcpy(question->body, body, body_len + 1);
    question->answer = answer[0];
    return 0;
}

int exam_load(const char *dir, const char *exam_id, exam_t *exam)
{
    char path[PATH_MAX];
    int written = snprintf(path, sizeof(path), "%s/%s%s", dir, exam_id, EXAM_FILE_EXT);
    if (written < 0 || (size_t)written >= sizeof(path))
        return -1;

    FILE *fp = fopen(path, "r");
    if (fp == NULL)
        return -1;

    int result = 0;
    char line[LINE_BUF_SIZE];
    exam->count = 0;
    snprintf(exam->id, sizeof(exam->id), "%s", exam_id);

    while (fgets(line, sizeof(line), fp) != NULL) {
        size_t len = strlen(line);
        if (len > 0 && line[len - 1] == '\n') {
            line[--len] = '\0';
        } else if (!feof(fp)) {
            result = -1;            /* dòng dài hơn bộ đệm */
            break;
        }
        if (len > 0 && line[len - 1] == '\r')
            line[--len] = '\0';
        if (len == 0)
            continue;               /* bỏ qua dòng trống */
        if (len >= EXAM_LINE_MAX || exam->count >= MAX_QUESTIONS
            || parse_exam_line(line, &exam->questions[exam->count]) != 0) {
            result = -1;
            break;
        }
        exam->count++;
    }

    if (ferror(fp))
        result = -1;
    if (fclose(fp) != 0)
        result = -1;
    if (exam->count == 0)
        result = -1;
    return result;
}

int exam_format_paper(const exam_t *exam, int seconds_left, char *buf, size_t cap)
{
    int used = snprintf(buf, cap, "%s %d %d", exam->id, exam->count, seconds_left);
    if (used < 0 || (size_t)used >= cap)
        return -1;

    for (int i = 0; i < exam->count; i++) {
        int n = snprintf(buf + used, cap - (size_t)used, "%c%d%c%s",
                         LINE_SEP, i + 1, PAPER_SEP, exam->questions[i].body);
        if (n < 0 || (size_t)n >= cap - (size_t)used)
            return -1;
        used += n;
    }
    return used;
}

int exam_grade(const exam_t *exam, const char *answers)
{
    int correct = 0;
    for (int i = 0; i < exam->count; i++) {
        if (answers[i] == exam->questions[i].answer)
            correct++;
    }
    return correct;
}
