/* Linux 核心截止。必須在同一 Parser 程序讀取任何文件資料前安裝。 */
#define _POSIX_C_SOURCE 200809L
#include <seccomp.h>
#include <signal.h>
#include <stdint.h>
#include <sys/prctl.h>
#include <time.h>

#define NS_PER_SECOND UINT64_C(1000000000)
#define MAX_REMAINING_NS (60 * NS_PER_SECOND)

/* 成功後期限不可修改，程序不得藉 exec 或分支逃離同一核心計時器。 */
int index_parser_guard(uint64_t deadline_ns) {
    struct timespec now;
    if (seccomp_arch_native() != SCMP_ARCH_X86_64 || sizeof(time_t) != 8 ||
        prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0 ||
        clock_gettime(CLOCK_MONOTONIC, &now) != 0) {
        return -1;
    }
    const uint64_t now_ns = (uint64_t)now.tv_sec * NS_PER_SECOND + (uint64_t)now.tv_nsec;
    if (deadline_ns <= now_ns || deadline_ns - now_ns > MAX_REMAINING_NS) {
        return -1;
    }

    struct sigevent event = {.sigev_notify = SIGEV_SIGNAL, .sigev_signo = SIGKILL};
    const struct itimerspec expires = {
        .it_value = {
            .tv_sec = (time_t)(deadline_ns / NS_PER_SECOND),
            .tv_nsec = (long)(deadline_ns % NS_PER_SECOND),
        },
    };
    timer_t timer;
    if (timer_create(CLOCK_MONOTONIC, &event, &timer) != 0) {
        return -1;
    }
    if (timer_settime(timer, TIMER_ABSTIME, &expires, NULL) != 0) {
        timer_delete(timer);
        return -1;
    }

    const int blocked[] = {
        SCMP_SYS(timer_create), SCMP_SYS(timer_settime), SCMP_SYS(timer_delete),
        SCMP_SYS(execve), SCMP_SYS(execveat), SCMP_SYS(fork), SCMP_SYS(vfork),
        SCMP_SYS(clone), SCMP_SYS(clone3), SCMP_SYS(io_uring_setup), SCMP_SYS(prctl),
    };
    scmp_filter_ctx filter = seccomp_init(SCMP_ACT_ALLOW);
    if (filter == NULL) {
        return -1;
    }
    int result = seccomp_attr_set(filter, SCMP_FLTATR_ACT_BADARCH, SCMP_ACT_KILL_PROCESS);
    if (result == 0) {
        result = seccomp_attr_set(filter, SCMP_FLTATR_CTL_TSYNC, 1);
    }
    for (size_t i = 0; result == 0 && i < sizeof(blocked) / sizeof(blocked[0]); ++i) {
        result = seccomp_rule_add(filter, SCMP_ACT_KILL_PROCESS, blocked[i], 0);
    }
    if (result == 0) {
        result = seccomp_load(filter);
    }
    seccomp_release(filter);

    /* 呼叫端遇到任何失敗都必須立刻退出，不可傳 READY，也不可讀取 PDF。 */
    return result;
}
