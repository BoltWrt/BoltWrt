/* Linux pipe regression for functions extracted from the prepared uWSGI source. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define CHECK(ok) do { if (!(ok)) { \
    fprintf(stderr, "check failed at %s:%d: %s (errno=%d)\n", __FILE__, __LINE__, #ok, errno); \
    exit(1); \
} } while (0)

struct uwsgi_server {
    int (*wait_write_hook)(int, int);
};
struct uwsgi_server uwsgi;

static void uwsgi_error(const char *message) {
    perror(message);
}

/* BOLTWRT_ACTUAL_FUNCTIONS */

static volatile sig_atomic_t sigpipes;
static int notify_fd = -1;
static int wait_calls;
static int last_wait_result;

static void pipe_signal(int number) {
    (void) number;
    sigpipes++;
}

static int observed_wait(int fd, int timeout) {
    wait_calls++;
    if (notify_fd >= 0)
        CHECK(write(notify_fd, "x", 1) == 1);
    last_wait_result = uwsgi_simple_wait_write_hook(fd, timeout);
    return last_wait_result;
}

static long long milliseconds(void) {
    struct timespec now;
    CHECK(clock_gettime(CLOCK_MONOTONIC, &now) == 0);
    return (long long) now.tv_sec * 1000 + now.tv_nsec / 1000000;
}

static void make_pipe(int pair[2]) {
    CHECK(pipe(pair) == 0);
    CHECK(fcntl(pair[1], F_SETFL, O_NONBLOCK) == 0);
    CHECK(fcntl(pair[1], F_SETPIPE_SZ, 4096) == 4096);
}

static int fill_pipe(int writer) {
    char bytes[4096];
    memset(bytes, 'a', sizeof(bytes));
    int total = 0;
    for (;;) {
        ssize_t n = write(writer, bytes, sizeof(bytes));
        if (n < 0) {
            CHECK(errno == EAGAIN || errno == EWOULDBLOCK);
            return total;
        }
        CHECK(n > 0 && total < 1024 * 1024);
        total += (int) n;
    }
}

static int pipe_events(int writer) {
    struct pollfd pfd = { .fd = writer, .events = POLLOUT, .revents = 0 };
    CHECK(poll(&pfd, 1, 0) >= 0);
    return pfd.revents;
}

static void report(const char *name, int saved_errno, int events, int recovered,
                   long long elapsed, int filled) {
    printf("{\"case\":\"%s\",\"status\":\"passed\",\"errno\":%d,"
           "\"poll_revents\":%d,\"recover_response\":%d,\"elapsed_ms\":%lld,"
           "\"filled_bytes\":%d,\"SIGPIPE_count\":%d}\n",
           name, saved_errno, events, recovered, elapsed, filled, (int) sigpipes);
}

static void ordinary_write(void) {
    int pair[2];
    char actual[5];
    make_pipe(pair);
    wait_calls = 0;
    CHECK(uwsgi_write_true_nb(pair[1], "hello", 5, 1) == 0);
    CHECK(read(pair[0], actual, sizeof(actual)) == (ssize_t) sizeof(actual));
    CHECK(memcmp(actual, "hello", sizeof(actual)) == 0 && wait_calls == 0);
    report("ordinary-write", 0, pipe_events(pair[1]), 0, 0, 0);
    close(pair[0]);
    close(pair[1]);
}

static void direct_epipe(void) {
    int pair[2];
    make_pipe(pair);
    close(pair[0]);
    CHECK(uwsgi_write_true_nb(pair[1], "x", 1, 1) == -1);
    int saved = errno;
    CHECK(saved == EPIPE);
    int recovered = uwsgi_cgi_post_pipe_closed(pair[1], saved);
    CHECK(recovered && errno == saved);
    report("direct-EPIPE", saved, pipe_events(pair[1]), recovered, 0, 0);
    close(pair[1]);
}

static void closed_after_full_wait(void) {
    int pair[2], ready[2];
    make_pipe(pair);
    int filled = fill_pipe(pair[1]);
    CHECK(pipe(ready) == 0);
    pid_t child = fork();
    CHECK(child >= 0);
    if (child == 0) {
        char signal;
        close(ready[1]);
        close(pair[1]);
        if (read(ready[0], &signal, 1) != 1)
            _exit(2);
        close(pair[0]);
        close(ready[0]);
        _exit(0);
    }
    close(pair[0]);
    close(ready[0]);
    notify_fd = ready[1];
    wait_calls = 0;
    CHECK(uwsgi_write_true_nb(pair[1], "x", 1, 1) == -1);
    int saved = errno;
    notify_fd = -1;
    CHECK(wait_calls == 1 && last_wait_result == -1);
    CHECK(saved == EAGAIN || saved == EWOULDBLOCK);
    int events = pipe_events(pair[1]);
    CHECK((events & POLLERR) && !(events & POLLNVAL));
    int recovered = uwsgi_cgi_post_pipe_closed(pair[1], saved);
    CHECK(recovered && errno == saved);
    int status;
    CHECK(waitpid(child, &status, 0) == child && WIFEXITED(status) && WEXITSTATUS(status) == 0);
    report("full-pipe-wait-EAGAIN-POLLERR", saved, events, recovered, 0, filled);
    close(ready[1]);
    close(pair[1]);
}

static void timeout_with_reader_open(void) {
    int pair[2];
    make_pipe(pair);
    int filled = fill_pipe(pair[1]);
    wait_calls = 0;
    long long start = milliseconds();
    CHECK(uwsgi_write_true_nb(pair[1], "x", 1, 1) == -1);
    int saved = errno;
    long long elapsed = milliseconds() - start;
    CHECK(wait_calls == 1 && last_wait_result == 0 && elapsed >= 900);
    CHECK(saved == EAGAIN || saved == EWOULDBLOCK);
    int recovered = uwsgi_cgi_post_pipe_closed(pair[1], saved);
    CHECK(!recovered && errno == saved);
    int events = pipe_events(pair[1]);
    CHECK(!(events & (POLLERR | POLLNVAL)));
    report("timeout-reader-remains-open", saved, events, recovered, elapsed, filled);
    close(pair[0]);
    close(pair[1]);
}

static void invalid_writer(void) {
    CHECK(uwsgi_write_true_nb(-1, "x", 1, 1) == -1);
    int saved = errno;
    CHECK(saved == EBADF);
    int recovered = uwsgi_cgi_post_pipe_closed(-1, saved);
    CHECK(!recovered && errno == saved);
    report("other-write-error-EBADF", saved, 0, recovered, 0, 0);
}

static void invalidated_after_eagain(void) {
    int pair[2];
    make_pipe(pair);
    int filled = fill_pipe(pair[1]);
    CHECK(write(pair[1], "x", 1) == -1);
    int saved = errno;
    CHECK(saved == EAGAIN || saved == EWOULDBLOCK);
    close(pair[1]);
    int events = pipe_events(pair[1]);
    CHECK(events & POLLNVAL);
    int recovered = uwsgi_cgi_post_pipe_closed(pair[1], saved);
    CHECK(!recovered && errno == saved);
    report("EAGAIN-with-invalidated-fd-POLLNVAL", saved, events, recovered, 0, filled);
    close(pair[0]);
}

int main(void) {
    struct sigaction action;
    memset(&action, 0, sizeof(action));
    action.sa_handler = pipe_signal;
    CHECK(sigemptyset(&action.sa_mask) == 0 && sigaction(SIGPIPE, &action, NULL) == 0);
    uwsgi.wait_write_hook = observed_wait;
    ordinary_write();
    direct_epipe();
    closed_after_full_wait();
    timeout_with_reader_open();
    invalid_writer();
    invalidated_after_eagain();
    return 0;
}
