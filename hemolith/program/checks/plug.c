// Sits between the server and Linux, so that a check can pull the plug on the real program, or make its disk fail once.
//
// cc -shared -fPIC -O2 -o libplug.so plug.c -ldl, then start the program with LD_PRELOAD=libplug.so, PLUG_ROOT=FOLDER, and any of:
//
//   PLUG_JOURNAL=FILE   Notes each change to a file or folder in FOLDER before it's made, with what it takes to undo it, and each
//                       flush that worked or was made to fail. When the program has been killed, plug.py undoes any part of what wasn't flushed, as a
//                       power cut could.
//   PLUG_STOP=N         The program is killed when it's about to make its Nth change or flush.
//   PLUG_FAIL=FILE      When this file is there, the next flush of a file whose path contains its first line fails with EIO, once.
//                       If its second line starts with "lose", what was written since the last flush that worked goes too, because
//                       Linux can forget a page after it couldn't be written. If it has "always 90" in it, 90 in 100 of such
//                       flushes that have something to write fail, until the file is gone. A flush with nothing new to write works even on a
//                       disk that's broken, and that includes the one after a flush that failed. With "after 3" as well, the
//                       first 3 that have something to write still work, counted once for each run of the program.
//   PLUG_QUIET=1        Says nothing when it makes a flush fail. For when nobody reads what the server says.
//   PLUG_KIND=NUMBER    The kind of file system that everything says it's on, as in Linux's magic.h. Without this it's ext4, wherever it runs.
//   PLUG_SLOW=MS PATH   Each flush of a file whose path contains PATH takes this much longer, as on a disk that's busy.
//
// A record in the journal has five numbers and two texts: kind (u32), length of the path (u32), offset (u64), length of the rest
// (u64), number of the change (u64), the path, and the rest.
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <signal.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <linux/magic.h>
#include <sys/syscall.h>
#include <sys/uio.h>
#include <sys/vfs.h>
#include <unistd.h>

enum {
    WRITE = 1,     // offset, and the old bytes
    FLUSH = 2,     // of a file or folder. The offset is how long the journal was when it began.
    SIZE = 3,      // the offset is the old size
    MADE = 4,      // a file or folder that wasn't there
    RENAMED = 5,   // the rest is the new path
    REMOVED = 6,   // the rest is where the file still is, or nothing for a folder
    ZEROS = 7,     // a write over nothing but zeros. The rest is how many there were (u64). New files are full of these.
    CUT = 8,       // the offset, and the old bytes, of what went when a file was made shorter
    NEVER = 9,     // the change to a name with this number failed, so it never happened
    FAILED = 10,   // a flush that was made to fail
};
struct head { uint32_t kind, path_len; uint64_t offset, len, number; };

static pthread_mutex_t turn = PTHREAD_MUTEX_INITIALIZER;
static int journal = -1, stopping_at_all;
static long kind = EXT4_SUPER_MAGIC;
static uint64_t journal_len, number, stop_at;
static const char *fail_file, *slow_path, *root, *journal_path;
static long slow_ms;
static size_t root_len;

#define REAL(name) ((__typeof__(&name))real_##name)
#define EACH(X) X(pwrite) X(fdatasync) X(fsync) X(open) X(openat) X(mkdir) X(mkdirat) X(rename) X(rmdir) X(unlink) X(unlinkat) X(ftruncate) X(syscall)
#define DECLARE(name) static void *real_##name;
EACH(DECLARE)

static void broken(const char *what) { fprintf(stderr, "plug: %s: %s\n", what, strerror(errno)); _exit(97); }

__attribute__((constructor)) static void begin(void) {
#define FIND(name) real_##name = dlsym(RTLD_NEXT, #name);
    EACH(FIND)
    root = getenv("PLUG_ROOT");
    if (!root) { errno = EINVAL; broken("PLUG_ROOT isn't set"); }
    root_len = strlen(root);
    srand(getenv("PLUG_SEED") ? atoi(getenv("PLUG_SEED")) : 1);
    fail_file = getenv("PLUG_FAIL");
    if (getenv("PLUG_KIND")) kind = strtol(getenv("PLUG_KIND"), NULL, 0);
    const char *slow = getenv("PLUG_SLOW"), *stop = getenv("PLUG_STOP");
    if (slow && (slow_path = strchr(slow, ' '))) { slow_ms = atol(slow); slow_path++; }
    if (stop) { stop_at = strtoull(stop, NULL, 10); stopping_at_all = 1; }
    journal_path = getenv("PLUG_JOURNAL");
    if (journal_path) journal = REAL(open)(journal_path, O_RDWR | O_CREAT | O_TRUNC | O_APPEND | O_CLOEXEC, 0600);
    if (journal_path && journal < 0) broken("the journal");
}

// Which files and folders were changed since their last flush, whether that worked or not. The caller has the turn.
static struct { char *path; int dirty; } files[4096];
static int *dirty(const char *path) {
    for (int i = 0; i < 4096; i++) {
        if (!files[i].path) files[i].path = strdup(path);
        if (!strcmp(files[i].path, path)) return &files[i].dirty;
    }
    errno = ENOMEM;
    broken("too many files");
    return NULL;
}

// A name in this folder came, went or changed.
static void dirty_folder_of(const char *path) {
    char folder[4096];
    snprintf(folder, sizeof folder, "%s", path);
    char *end = strrchr(folder, '/');
    if (end) { *end = 0; *dirty(folder) = 1; }
}

static int is_ours(const char *path) { return !strncmp(path, root, root_len) && (path[root_len] == '/' || !path[root_len]); }

static size_t path_of(int fd, char *path, size_t size) {
    char link[64];
    snprintf(link, sizeof link, "/proc/self/fd/%d", fd);
    ssize_t n = readlink(link, path, size - 1);
    if (n < 0) n = 0;
    path[n] = 0;
    return n;
}

// The whole path of a name that a folder's number may come with.
static const char *whole(int dir, const char *name, char *into, size_t size) {
    if (name[0] == '/') return name;
    size_t n = dir == AT_FDCWD ? (getcwd(into, size) ? strlen(into) : 0) : path_of(dir, into, size);
    snprintf(into + n, size - n, "/%s", name);
    return into;
}

// The caller has the turn. Every change and flush comes through here just before it happens.
static void step(void) {
    number++;
    if (stopping_at_all && number == stop_at) { kill(getpid(), SIGKILL); for (;;) pause(); }
}

static void note(uint32_t kind, const char *path, uint64_t offset, uint64_t len, const void *rest) {
    if (journal < 0) return;
    struct head h = {kind, strlen(path), offset, len, number};
    struct iovec parts[3] = {{&h, sizeof h}, {(void *)path, h.path_len}, {(void *)rest, len}};
    ssize_t all = sizeof h + h.path_len + len;
    if (writev(journal, parts, 3) != all) broken("writing the journal");
    journal_len += all;
}

static int all_zeros(const char *bytes, size_t len) { return !len || (!bytes[0] && !memcmp(bytes, bytes + 1, len - 1)); }

static void note_write(const char *path, uint64_t offset, uint64_t len, const char *old) {
    if (all_zeros(old, len)) note(ZEROS, path, offset, sizeof len, &len);
    else note(WRITE, path, offset, len, old);
}

// After a change to a name. The caller has the turn, so the number is still the one that this change has.
static void note_end(const char *path, int worked) {
    int why = errno;
    if (worked) dirty_folder_of(path); else note(NEVER, path, 0, 0, NULL);
    errno = why;
}

static void read_old(int fd, char *old, uint64_t len, uint64_t offset) {
    for (uint64_t got = 0; got < len;) {
        ssize_t r = pread(fd, old + got, len - got, offset + got);
        if (r < 0) broken("reading what was there");
        if (r == 0) break;  // past the end, where there were no bytes: zeros
        got += r;
    }
}

static void note_size(int fd, const char *path, uint64_t to, int always) {
    struct stat s;
    if (fstat(fd, &s)) broken("the size of a file");
    if (always || to > (uint64_t)s.st_size) note(SIZE, path, s.st_size, 0, NULL);
}

ssize_t pwrite(int fd, const void *bytes, size_t len, off_t offset) {
    char path[4096];
    path_of(fd, path, sizeof path);
    if ((journal < 0 && !stopping_at_all && !fail_file) || !is_ours(path)) return REAL(pwrite)(fd, bytes, len, offset);
    char *old = calloc(1, len ? len : 1);
    if (!old) broken("memory");
    pthread_mutex_lock(&turn);
    // A file that's only open for writing has to be opened again to read it.
    int from = fd;
    if ((fcntl(fd, F_GETFL) & O_ACCMODE) == O_WRONLY && (from = REAL(open)(path, O_RDONLY | O_CLOEXEC)) < 0) broken("opening a file to read it");
    read_old(from, old, len, offset);
    if (from != fd) close(from);
    step();
    note_size(fd, path, offset + len, 0);
    note_write(path, offset, len, old);
    *dirty(path) = 1;
    ssize_t done = REAL(pwrite)(fd, bytes, len, offset);
    pthread_mutex_unlock(&turn);
    free(old);
    return done;
}

int ftruncate(int fd, off_t to) {
    char path[4096];
    path_of(fd, path, sizeof path);
    if (!is_ours(path)) return REAL(ftruncate)(fd, to);
    pthread_mutex_lock(&turn);
    step();
    struct stat s;
    if (fstat(fd, &s)) broken("the size of a file");
    if (journal >= 0 && to < s.st_size) {
        char *old = calloc(1, s.st_size - to);
        if (!old) broken("memory");
        read_old(fd, old, s.st_size - to, to);
        note(CUT, path, to, s.st_size - to, old);
        free(old);
    }
    note_size(fd, path, to, 1);
    *dirty(path) = 1;
    int r = REAL(ftruncate)(fd, to);
    pthread_mutex_unlock(&turn);
    return r;
}

static int open_file(int dir, const char *name, int flags, mode_t mode) {
    char room[4096];
    const char *path = whole(dir, name, room, sizeof room);
    if (!(flags & O_CREAT) || !is_ours(path)) {
        if ((flags & O_TRUNC) && is_ours(path)) { errno = ENOSYS; broken("this can't undo O_TRUNC"); }
        return REAL(openat)(dir, name, flags, mode);
    }
    pthread_mutex_lock(&turn);
    struct stat s;
    int is_new = lstat(path, &s);
    if (is_new) { step(); note(MADE, path, 0, 0, NULL); }
    else if (flags & O_TRUNC) { errno = ENOSYS; broken("this can't undo O_TRUNC"); }
    int fd = REAL(openat)(dir, name, flags, mode);
    if (is_new) note_end(path, fd >= 0);
    int why = errno;
    pthread_mutex_unlock(&turn);
    errno = why;
    return fd;
}

#define MODE(flags) mode_t mode = 0; if ((flags) & (O_CREAT | O_TMPFILE)) { va_list v; va_start(v, flags); mode = va_arg(v, mode_t); va_end(v); }
int open(const char *path, int flags, ...) { MODE(flags) return open_file(AT_FDCWD, path, flags, mode); }
int openat(int dir, const char *path, int flags, ...) { MODE(flags) return open_file(dir, path, flags, mode); }

int mkdirat(int dir, const char *name, mode_t mode) {
    char room[4096];
    const char *path = whole(dir, name, room, sizeof room);
    if (!is_ours(path)) return REAL(mkdirat)(dir, name, mode);
    pthread_mutex_lock(&turn);
    struct stat s;
    int is_new = lstat(path, &s);
    if (is_new) { step(); note(MADE, path, 0, 0, NULL); }
    int r = REAL(mkdirat)(dir, name, mode);
    if (is_new) note_end(path, !r);
    int why = errno;
    pthread_mutex_unlock(&turn);
    errno = why;
    return r;
}
int mkdir(const char *path, mode_t mode) { return mkdirat(AT_FDCWD, path, mode); }

int rename(const char *from, const char *to) {
    if (!is_ours(from)) return REAL(rename)(from, to);
    pthread_mutex_lock(&turn);
    struct stat s;
    if (!lstat(to, &s)) { errno = ENOSYS; broken("this can't undo a rename over another file"); }
    step();
    note(RENAMED, from, 0, strlen(to), to);
    int r = REAL(rename)(from, to);
    note_end(from, !r);
    if (!r) dirty_folder_of(to);
    int why = errno;
    pthread_mutex_unlock(&turn);
    errno = why;
    return r;
}

int unlinkat(int dir, const char *name, int flags) {
    char room[4096], kept[4200] = "";
    const char *path = whole(dir, name, room, sizeof room);
    struct stat s;
    if (!is_ours(path) || lstat(path, &s)) return REAL(unlinkat)(dir, name, flags);
    if (S_ISDIR(s.st_mode) && !(flags & AT_REMOVEDIR)) return REAL(unlinkat)(dir, name, flags);  // That only ever fails.
    pthread_mutex_lock(&turn);
    step();
    if (journal >= 0 && !(flags & AT_REMOVEDIR)) {
        snprintf(kept, sizeof kept, "%s.kept.%lu", journal_path, (unsigned long)number);
        REAL(unlink)(kept);  // from an earlier run with this journal
        if (link(path, kept)) broken("keeping a removed file");
    }
    note(REMOVED, path, 0, strlen(kept), kept);
    int r = REAL(unlinkat)(dir, name, flags);
    note_end(path, !r);
    int why = errno;
    pthread_mutex_unlock(&turn);
    errno = why;
    return r;
}
int unlink(const char *path) { return unlinkat(AT_FDCWD, path, 0); }
int rmdir(const char *path) { return unlinkat(AT_FDCWD, path, AT_REMOVEDIR); }

// Nothing here should change a file without this noticing.
long syscall(long what, ...) {
    long a[6];
    va_list v;
    va_start(v, what);
    for (int i = 0; i < 6; i++) a[i] = va_arg(v, long);
    va_end(v);
    if (what == SYS_renameat || what == SYS_renameat2 || what == SYS_fallocate || what == SYS_pwritev2 || what == SYS_copy_file_range || what == SYS_unlinkat ||
        what == SYS_openat2 || what == SYS_io_uring_setup) {
        char text[80];
        snprintf(text, sizeof text, "system call %ld isn't watched", what);
        errno = ENOSYS;
        broken(text);
    }
    long r = REAL(syscall)(what, a[0], a[1], a[2], a[3], a[4], a[5]);
    // The checks mostly run in memory. The server hasn't been tested on a disk like that, so it wouldn't open a database again after a failure.
    if (what == SYS_fstatfs && !r) ((struct statfs *)a[1])->f_type = kind;
    return r;
}

// Puts back what was in this file before every write since its last good flush, as Linux does when it drops pages that it couldn't write.
// The file keeps its length, because Linux doesn't forget that. The caller has the turn.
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
        if (h.kind == FLUSH && is_it && h.offset > kept) kept = h.offset;
        if ((h.kind == WRITE || h.kind == ZEROS) && is_it) {
            if (count == room) { room = room ? room * 2 : 256; all = realloc(all, room * sizeof *all); if (!all) broken("memory"); }
            struct entry e = {at, h.offset, h.len, at + sizeof h + h.path_len};
            if (h.kind == ZEROS) {
                if (pread(journal, &e.len, sizeof e.len, e.data) != sizeof e.len) broken("reading the journal");
                e.data = 0;
            }
            all[count++] = e;
        }
        at += sizeof h + h.path_len + h.len;
    }
    while (count-- > 0 && all[count].at >= kept) {
        char *old = calloc(1, all[count].len ? all[count].len : 1);
        if (!old || (all[count].data && pread(journal, old, all[count].len, all[count].data) != (ssize_t)all[count].len)) broken("reading the journal");
        if (REAL(pwrite)(fd, old, all[count].len, all[count].offset) != (ssize_t)all[count].len) broken("putting bytes back");
        free(old);
    }
    free(all);
}

static int should_fail(int fd, const char *path, int was_dirty) {
    char want[512];
    int f = fail_file ? REAL(open)(fail_file, O_RDONLY | O_CLOEXEC) : -1;
    if (f < 0) return 0;
    ssize_t got = read(f, want, sizeof want - 1);
    close(f);
    want[got > 0 ? got : 0] = 0;
    char *how = strchr(want, '\n');
    if (how) *how++ = 0;
    if (!want[0] || !strstr(path, want)) return 0;
    // Whoever removes the file is the one that fails, unless they all do.
    char *always = how ? strstr(how, "always") : NULL;
    char *after = how ? strstr(how, "after") : NULL;
    static int let_through;
    if (after && was_dirty && __atomic_fetch_add(&let_through, 1, __ATOMIC_RELAXED) < atoi(after + 5)) return 0;
    if (always) { if (!was_dirty || rand() % 100 >= atoi(always + 6)) return 0; } else if (REAL(unlink)(fail_file)) return 0;
    if (how && !strncmp(how, "lose", 4) && journal >= 0) {
        pthread_mutex_lock(&turn);
        lose(fd, path);
        pthread_mutex_unlock(&turn);
    }
    if (!getenv("PLUG_QUIET")) fprintf(stderr, "plug: failed a flush of %s\n", path);
    return 1;
}

static int flush(int fd, int (*real)(int)) {
    char path[4096];
    path_of(fd, path, sizeof path);
    if (slow_path && strstr(path, slow_path)) usleep(slow_ms * 1000);
    if (!is_ours(path) || (journal < 0 && !stopping_at_all && !fail_file)) return real(fd);
    pthread_mutex_lock(&turn);
    int was_dirty = *dirty(path);
    *dirty(path) = 0;
    pthread_mutex_unlock(&turn);
    if (should_fail(fd, path, was_dirty)) {
        pthread_mutex_lock(&turn);
        note(FAILED, path, 0, 0, NULL);
        pthread_mutex_unlock(&turn);
        errno = EIO;
        return -1;
    }
    pthread_mutex_lock(&turn);
    step();
    uint64_t before = journal_len;
    pthread_mutex_unlock(&turn);
    int r = real(fd);
    if (r == 0) {
        pthread_mutex_lock(&turn);
        note(FLUSH, path, before, 0, NULL);
        pthread_mutex_unlock(&turn);
    }
    return r;
}

int fdatasync(int fd) { return flush(fd, REAL(fdatasync)); }
int fsync(int fd) { return flush(fd, REAL(fsync)); }
