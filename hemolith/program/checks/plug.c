// Sits between the server and Linux, so that a check can pull the plug on a real server, or make its disk fail once.
//
// cc -shared -fPIC -O2 -o plug.so plug.c -ldl, then start the server with LD_PRELOAD=plug.so and:
//
//   PLUG_JOURNAL=FILE   Before each write to a file whose path has "/data/" in it, notes what was there before. After each flush
//                       that worked, notes that too. When the server has been killed, what was written since is what a power cut
//                       could take away, and plug.py takes it.
//   PLUG_FAIL=FILE      When this file is there, the next flush of a file whose path contains its first line fails with EIO, once.
//                       If its second line is "lose", what was written since the last flush that worked goes too, because Linux
//                       can forget a page after it couldn't be written.
//   PLUG_SLOW=MS PATH   Each flush of a file whose path contains PATH takes this much longer, as on a disk that's busy.
//
// A record in the journal is: kind (u32: 1 write, 2 flush), length of the path (u32), offset (u64), length (u64), the path, and for
// a write the old bytes. For a flush, the offset is how long the journal was when the flush began.
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/uio.h>
#include <unistd.h>

struct head { uint32_t kind, path_len; uint64_t offset, len; };

static pthread_mutex_t turn = PTHREAD_MUTEX_INITIALIZER;
static int journal = -1;
static uint64_t journal_len;
static const char *fail_file, *slow_path;
static long slow_ms;
static ssize_t (*real_pwrite)(int, const void *, size_t, off_t);
static int (*real_fdatasync)(int), (*real_fsync)(int);

__attribute__((constructor)) static void begin(void) {
    real_pwrite = dlsym(RTLD_NEXT, "pwrite");
    real_fdatasync = dlsym(RTLD_NEXT, "fdatasync");
    real_fsync = dlsym(RTLD_NEXT, "fsync");
    fail_file = getenv("PLUG_FAIL");
    const char *slow = getenv("PLUG_SLOW");
    if (slow && (slow_path = strchr(slow, ' '))) { slow_ms = atol(slow); slow_path++; }
    const char *path = getenv("PLUG_JOURNAL");
    if (path) journal = open(path, O_RDWR | O_CREAT | O_TRUNC | O_APPEND | O_CLOEXEC, 0600);
    if (path && journal < 0) { perror("plug: the journal"); _exit(97); }
}

static void broken(const char *what) { fprintf(stderr, "plug: %s: %s\n", what, strerror(errno)); _exit(97); }

static size_t path_of(int fd, char *path, size_t size) {
    char link[64];
    snprintf(link, sizeof link, "/proc/self/fd/%d", fd);
    ssize_t n = readlink(link, path, size - 1);
    if (n < 0) n = 0;
    path[n] = 0;
    return n;
}

static void note(uint32_t kind, const char *path, size_t path_len, uint64_t offset, uint64_t len, const void *old) {
    struct head h = {kind, path_len, offset, len};
    struct iovec parts[3] = {{&h, sizeof h}, {(void *)path, path_len}, {(void *)old, kind == 1 ? len : 0}};
    ssize_t all = sizeof h + path_len + parts[2].iov_len;
    if (writev(journal, parts, 3) != all) broken("writing the journal");
    journal_len += all;
}

ssize_t pwrite(int fd, const void *bytes, size_t len, off_t offset) {
    if (journal < 0) return real_pwrite(fd, bytes, len, offset);
    char path[4096];
    size_t n = path_of(fd, path, sizeof path);
    if (!strstr(path, "/data/")) return real_pwrite(fd, bytes, len, offset);
    char *old = calloc(1, len ? len : 1);
    if (!old) broken("memory");
    pthread_mutex_lock(&turn);
    for (size_t got = 0; got < len;) {
        ssize_t r = pread(fd, old + got, len - got, offset + got);
        if (r < 0) broken("reading what was there");
        if (r == 0) break;  // past the end, where there were no bytes: zeros
        got += r;
    }
    note(1, path, n, offset, len, old);
    ssize_t done = real_pwrite(fd, bytes, len, offset);
    pthread_mutex_unlock(&turn);
    free(old);
    return done;
}

// Puts back what was in this file before every write since its last good flush. The caller has the turn.
static void lose(int fd, const char *path) {
    struct entry { uint64_t at, offset, len, data; } *all = NULL;
    size_t count = 0, room = 0;
    uint64_t kept = 0;
    char name[4096];
    for (uint64_t at = 0; at < journal_len;) {
        struct head h;
        if (pread(journal, &h, sizeof h, at) != sizeof h) broken("reading the journal");
        if (h.path_len >= sizeof name || pread(journal, name, h.path_len, at + sizeof h) != h.path_len) broken("reading the journal");
        name[h.path_len] = 0;
        int is_it = !strcmp(name, path);
        if (h.kind == 2 && is_it && h.offset > kept) kept = h.offset;
        if (h.kind == 1 && is_it) {
            if (count == room) { room = room ? room * 2 : 256; all = realloc(all, room * sizeof *all); if (!all) broken("memory"); }
            all[count++] = (struct entry){at, h.offset, h.len, at + sizeof h + h.path_len};
        }
        at += sizeof h + h.path_len + (h.kind == 1 ? h.len : 0);
    }
    while (count-- > 0 && all[count].at >= kept) {
        char *old = malloc(all[count].len ? all[count].len : 1);
        if (!old || pread(journal, old, all[count].len, all[count].data) != (ssize_t)all[count].len) broken("reading the journal");
        if (real_pwrite(fd, old, all[count].len, all[count].offset) != (ssize_t)all[count].len) broken("putting bytes back");
        free(old);
    }
    free(all);
}

static int flush(int fd, int (*real)(int)) {
    char path[4096];
    size_t n = path_of(fd, path, sizeof path);
    int is_ours = strstr(path, "/data/") != NULL;
    if (slow_path && strstr(path, slow_path)) usleep(slow_ms * 1000);
    if (is_ours && fail_file) {
        int f = open(fail_file, O_RDONLY | O_CLOEXEC);
        if (f >= 0) {
            char want[512];
            ssize_t got = read(f, want, sizeof want - 1);
            close(f);
            want[got > 0 ? got : 0] = 0;
            char *how = strchr(want, '\n');
            if (how) *how++ = 0;
            // Whoever removes the file is the one that fails.
            if (want[0] && strstr(path, want) && unlink(fail_file) == 0) {
                if (how && !strncmp(how, "lose", 4) && journal >= 0) {
                    pthread_mutex_lock(&turn);
                    lose(fd, path);
                    pthread_mutex_unlock(&turn);
                }
                fprintf(stderr, "plug: failed a flush of %s\n", path);
                errno = EIO;
                return -1;
            }
        }
    }
    if (!is_ours || journal < 0) return real(fd);
    pthread_mutex_lock(&turn);
    uint64_t before = journal_len;
    pthread_mutex_unlock(&turn);
    int r = real(fd);
    if (r == 0) {
        pthread_mutex_lock(&turn);
        note(2, path, n, before, 0, NULL);
        pthread_mutex_unlock(&turn);
    }
    return r;
}

int fdatasync(int fd) { return flush(fd, real_fdatasync); }
int fsync(int fd) { return flush(fd, real_fsync); }
