/*
 * scale_sample.c — stand-in for the weighing station's legacy collector,
 * built as a Linux ELF and used by the diagnostic API for both run modes.
 *
 * Wire protocol (stdout / stdin):
 *   1. prints "READY"                 (no newline yet)
 *   2. waits >= 100 ms
 *   3. prints "\n"                    (completes the ready line)
 *   4. waits for the scale-open confirmation line ("OPEN")
 *   5. writes the 5-byte binary receipt: 02 0A 0D 00 03
 *
 * Like the legacy collector, this program never calls fflush()/setvbuf():
 * stdout buffering is decided entirely by libc — line buffered on a
 * terminal, fully buffered on a pipe. On a pipe the ready line therefore
 * never leaves the process before it blocks on step 4, which is exactly
 * the failure the diagnostic API demonstrates.
 */
#define _POSIX_C_SOURCE 200809L

#include <stdio.h>
#include <string.h>
#include <time.h>

#define READY_DELAY_MS 150L /* >= 100 ms between READY and its newline */

static void sleep_ms(long ms)
{
    struct timespec ts;

    ts.tv_sec = ms / 1000;
    ts.tv_nsec = (ms % 1000) * 1000000L;
    nanosleep(&ts, NULL);
}

int main(void)
{
    static const unsigned char receipt[] = { 0x02, 0x0A, 0x0D, 0x00, 0x03 };
    char line[64];

    /* Steps 1-3: ready line, split by the mandated >= 100 ms pause. */
    fputs("READY", stdout);
    sleep_ms(READY_DELAY_MS);
    fputc('\n', stdout);

    /* Step 4: wait for the scale-open confirmation. */
    if (fgets(line, sizeof line, stdin) == NULL)
        return 1;
    if (strncmp(line, "OPEN", 4) != 0) {
        fprintf(stderr, "scale_sample: unexpected confirmation: %s", line);
        return 2;
    }

    /* Step 5: binary receipt. */
    fwrite(receipt, 1, sizeof receipt, stdout);
    fflush(stdout);
    return 0;
}
