// Shows where a program spends its time, on a computer without `perf`. See sample.py, which builds and reads it.
//
// It's loaded into the program. A thousand times for each second of processor time, it notes which instruction was running and the
// return addresses above it.
#define _GNU_SOURCE
#include <execinfo.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/time.h>
#include <ucontext.h>

#define MOST 200000
#define DEEP 40
static void *seen[MOST][DEEP];
static int depth[MOST], count;

static void note(int sig, siginfo_t *info, void *context) {
    int i = __atomic_fetch_add(&count, 1, __ATOMIC_RELAXED);
    if (i >= MOST) return;
    // The first two are this function and the kernel's way back from it.
    void *all[DEEP + 2];
    int n = backtrace(all, DEEP + 2);
    seen[i][0] = (void *)((ucontext_t *)context)->uc_mcontext.gregs[REG_RIP];
    int kept = 1;
    for (int k = 3; k < n; k++) seen[i][kept++] = all[k];
    depth[i] = kept;
}

__attribute__((constructor)) static void begin(void) {
    void *warm[4];
    backtrace(warm, 4);  // the first call loads a library, which can't happen inside a signal
    struct sigaction a = {.sa_sigaction = note, .sa_flags = SA_SIGINFO | SA_RESTART};
    sigaction(SIGPROF, &a, NULL);
    struct itimerval every = {{0, 1000}, {0, 1000}};
    setitimer(ITIMER_PROF, &every, NULL);
}

__attribute__((destructor)) static void end(void) {
    struct itimerval never = {{0, 0}, {0, 0}};
    setitimer(ITIMER_PROF, &never, NULL);
    FILE *out = fopen(getenv("SAMPLE_OUT"), "w"), *maps = fopen("/proc/self/maps", "r");
    char line[1024];
    while (fgets(line, sizeof line, maps)) fprintf(out, "map %s", line);
    for (int i = 0; i < count && i < MOST; i++) {
        for (int k = 0; k < depth[i]; k++) fprintf(out, "%lx ", (unsigned long)(uintptr_t)seen[i][k]);
        fputc('\n', out);
    }
    fclose(out);
}
