/*
 * scale_helper_sample.c — local sample for the early mutual-wait
 * (deadlock) judgement of /diagnose/pipe.
 *
 * Topology:
 *   main process (single-threaded) + at most one helper (single-threaded).
 *   Only the main process and its helper hold write ends of the readiness
 *   pipe (stdout). Reads of the confirmation never time out and are not
 *   interrupted by any signal handler (default disposition, no timers).
 *
 * Wire protocol, same as scale_sample:
 *   1. main writes "READY" to the readiness pipe (raw write(2), so the
 *      prefix is immediately observable on the wire)
 *   2. a helper is forked; the helper closes its stdout (fd 1) but keeps a
 *      duplicated write end (fd 3)
 *   3. main blocks in fgets() waiting for the scale-open confirmation
 *
 * Modes (argv[1], or the SCALE_HELPER_MODE environment variable):
 *   happy     (default) helper waits 2 s, completes the ready line by
 *             writing '\n' on the kept write end, then closes it and exits.
 *             The service can then send OPEN and must receive the receipt
 *             02 0A 0D 00 03.
 *   deadlock  helper closes its *last* write end after a short delay and
 *             keeps running its self-check loop. From that instant nobody
 *             can complete the ready line while main is blocked reading
 *             the confirmation: the service must judge mutual wait within
 *             one second and terminate this round.
 *   nohelper  no helper is forked; main itself blocks on the confirmation.
 *
 * argv[2] / SCALE_HELPER_DELAY_S, optional: override of the helper
 * close/finish delay in seconds (default 2.0 for happy, 0.2 for deadlock).
 */
#define _POSIX_C_SOURCE 200809L

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

static const unsigned char RECEIPT[] = { 0x02, 0x0A, 0x0D, 0x00, 0x03 };

static void sleep_seconds(double seconds)
{
    struct timespec ts;

    ts.tv_sec = (time_t)seconds;
    ts.tv_nsec = (long)((seconds - (double)ts.tv_sec) * 1.0e9);
    while (nanosleep(&ts, &ts) == -1 && errno == EINTR)
        ; /* no signal handlers are installed; restart anyway for safety */
}

static void write_all(int fd, const void *buf, size_t len)
{
    const unsigned char *p = buf;

    while (len > 0) {
        ssize_t n = write(fd, p, len);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            _exit(11);
        }
        p += (size_t)n;
        len -= (size_t)n;
    }
}

static int helper_main(int kept_fd, const char *mode, double delay_s)
{
    /*
     * The helper does not need the confirmation pipe, and it must give up
     * its stdout write end: only the duplicated fd ('kept_fd') still refers
     * to the readiness pipe.
     */
    close(STDIN_FILENO);
    close(STDOUT_FILENO);

    sleep_seconds(delay_s);

    if (strcmp(mode, "deadlock") == 0) {
        /* Close the last write end, then keep self-checking. */
        close(kept_fd);
        for (;;)
            sleep_seconds(1.0);
    }

    /* happy path: finish the ready line, release the pipe and leave. */
    write_all(kept_fd, "\n", 1);
    close(kept_fd);
    return 0;
}

int main(int argc, char **argv)
{
    const char *env_mode = getenv("SCALE_HELPER_MODE");
    const char *env_delay = getenv("SCALE_HELPER_DELAY_S");
    const char *mode = (argc > 1) ? argv[1]
                        : (env_mode != NULL ? env_mode : "happy");
    double delay_s;
    char line[64];
    int kept_fd;
    pid_t helper;

    if (argc > 2) {
        delay_s = strtod(argv[2], NULL);
        if (!(delay_s > 0.0))
            delay_s = 0.2;
    } else if (env_delay != NULL) {
        delay_s = strtod(env_delay, NULL);
        if (!(delay_s > 0.0))
            delay_s = 0.2;
    } else {
        delay_s = (strcmp(mode, "deadlock") == 0) ? 0.2 : 2.0;
    }
    if (strcmp(mode, "deadlock") != 0 && strcmp(mode, "happy") != 0 &&
        strcmp(mode, "nohelper") != 0) {
        fprintf(stderr, "scale_helper_sample: unknown mode '%s'\n", mode);
        return 3;
    }

    /* Step 1: the observable ready prefix reaches the pipe immediately. */
    write_all(STDOUT_FILENO, "READY", 5);

    if (strcmp(mode, "nohelper") == 0)
        helper = -1;
    else {
        kept_fd = dup(STDOUT_FILENO);
        if (kept_fd < 0) {
            perror("dup");
            return 4;
        }
        helper = fork();
        if (helper < 0) {
            perror("fork");
            return 5;
        }
        if (helper == 0)
            _exit(helper_main(kept_fd, mode, delay_s));
        close(kept_fd); /* parent only keeps its ordinary stdout write end */
    }

    /* Step 3: blocking confirmation read — no timeout, no signal handler. */
    if (fgets(line, sizeof line, stdin) == NULL)
        return 1;
    if (strncmp(line, "OPEN", 4) != 0) {
        fprintf(stderr, "scale_helper_sample: unexpected confirmation: %s", line);
        return 2;
    }

    /* Step 4: binary receipt. */
    fwrite(RECEIPT, 1, sizeof RECEIPT, stdout);
    fflush(stdout);
    return 0;
}
