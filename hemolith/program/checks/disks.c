// Two pretend disks under the real server, and either can fail while it runs. plug.c has one disk and one fault at a time.
//
// cc -shared -fPIC -O2 -o libdisks.so disks.c -ldl, then start the program with LD_PRELOAD=libdisks.so and all of:
//
//   DISKS_ROOT=FOLDER     Everything in here is watched. Paths are taken after links have been followed.
//   DISKS_JOURNAL=FILE    What plug.c writes, in the same form, so plug.py can read it. If it's there already, this goes on from its
//                         end, because after a kill Linux still holds what the program before this one didn't flush. Two more things
//                         are in it: a flush that FAILED, with whether what it lost is gone from memory too, and the new size after
//                         a file was cut short.
//   DISKS_CONTROL=FILE    `struct control` below. The check and the server both have it in memory, so either sees at once what the
//                         other changes. both.py makes it.
//   DISKS_REALLY=1        Flushes for real as well. Without this a flush only waits for a millisecond, so that saves can still share one,
//                         and a busy machine doesn't slow the check down. It makes no difference to what's found: a kill doesn't lose
//                         what Linux has in memory, and what a power cut takes comes from the journal.
//
//   DISKS_KIND=NUMBER     The kind of file system that both say they are, as in Linux's magic.h. Without this it's ext4, wherever they are.
//
// Which disk a file is on follows from its path: the first of `paths` that it starts with. Whatever isn't in there is on disk 0, and
// that one never fails.
//
// What a disk can do wrong, and why a real one could:
//
//   FAIL     The next flush that has something to write fails with EIO. A bad sector or a lost cable does this. Linux marks what it
//            couldn't write as clean, so it says it once, and the flush after that looks fine. An ordinary read still shows what was lost.
//            One straight from the disk (O_DIRECT) shows what's really there.
//   LOSE     The same, and what was written since the last good flush is gone from memory too. Linux may drop a clean page at any time,
//            and then it reads the old one from the disk.
//   DEAD     Every change and flush fails with EIO from here on. That's a disk that has gone, and it's what xfs and ext4 do by
//            themselves after they couldn't write their own journal, such as when a folder's flush fails.
//   FULL     Files can take `room` bytes more between them, then it's ENOSPC. The first write that doesn't fit is cut short, as Linux
//            does. Writing over what's there still works, and so does flushing. Cutting a file short or deleting it gives room back.
//   HANG     Whatever `hangs` names doesn't return until the fault is taken away. A network disk that has lost its server does this, or
//            one that keeps trying a bad sector. Nothing else on that disk is touched.
//
// A disk that LIES about its flushes needs nothing here. both.py takes away what was flushed, afterwards.
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <pthread.h>
#include <signal.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <linux/magic.h>
#include <sys/syscall.h>
#include <sys/uio.h>
#include <sys/vfs.h>
#include <time.h>
#include <unistd.h>

// The journal's kinds, as in plug.c, and one more.
enum { WRITE = 1, FLUSH = 2, SIZE = 3, MADE = 4, RENAMED = 5, REMOVED = 6, ZEROS = 7, FAILED = 8 };
struct head { uint32_t kind, path_len; uint64_t offset, len, number; };

enum { NONE = 0, FAIL = 1, LOSE = 2, DEAD = 3, FULL = 4, HANG = 5 };
enum { HANG_WRITE = 1, HANG_FLUSH = 2, HANG_OPEN = 4 };
enum { DISKS = 3, LOGS = 32 };
enum { NEW_ROOT = 2 };  // what `dirty` says when a new root of database 1 was the last thing written to a file, instead of 1

// Everything takes eight bytes, so that Python can read it without knowing C. both.py has the same names in the same order.
struct disk {
    // Set by the check. The fault begins at step `from`, which counts changes and flushes on every disk.
    // With `only_root`, a flush only fails if the last thing written to its file was a new root of database 1.
    volatile uint64_t fault, from, times, room, hangs, only_root;
    // Set here. `struck` is the first step where the fault did something.
    volatile uint64_t steps, flushes, struck, hits, hanging;
    volatile double last_hit;  // in seconds, on the clock of Python's time.monotonic()
};
struct control {
    // The program is killed when it's about to make this step, or this many steps after a fault struck on disk 1 or 2, or at the first
    // moment from step `stop_both` on when both of them have something in a file that isn't flushed yet. Or when disk `stop_disk` is about to
    // make its step `stop_disk_at`, counted by its `steps`.
    volatile uint64_t stop_at, stop_after, stop_both, stop_disk, stop_disk_at;
    // `stopped` is the step where one of these stops struck, and 0 if none did.
    volatile uint64_t step, stopped, stopped_kind, stopped_disk;
    // Writes that did something to a database's log, or may have, by the database's number. The users are 0, and the last is for numbers past that.
    volatile uint64_t log_writes[LOGS];
    // Reads straight from the disk that gave something else than Linux would have shown.
    volatile uint64_t past_linux;
    struct disk disks[DISKS];
    char paths[DISKS][16][240];  // those of disk 0 are looked at first
};

static pthread_mutex_t turn = PTHREAD_MUTEX_INITIALIZER;
static struct control *c;
static int journal = -1, went_on, really;
static long file_system = EXT4_SUPER_MAGIC;
static uint64_t journal_len;
static const char *journal_path;
static char root[PATH_MAX];
static size_t root_len;

#define REAL(name) ((__typeof__(&name))real_##name)
#define EACH(X) X(write) X(pread) X(pwrite) X(fdatasync) X(fsync) X(open) X(openat) X(mkdir) X(mkdirat) X(rename) X(rmdir) X(unlink) X(unlinkat) X(ftruncate) X(syscall)
#define DECLARE(name) static void *real_##name;
EACH(DECLARE)

static void broken(const char *what) { fprintf(stderr, "disks: %s: %s\n", what, strerror(errno)); _exit(97); }

// After a kill, the last record can be cut short, and then the change it's about never began. Goes on from the one before.
static void go_on(void) {
    struct stat s;
    if (fstat(journal, &s)) broken("the journal");
    uint64_t at = 0, last = 0;
    struct head h;
    while (at + sizeof h <= (uint64_t)s.st_size) {
        if (REAL(pread)(journal, &h, sizeof h, at) != sizeof h) broken("reading the journal");
        uint64_t end = at + sizeof h + h.path_len + h.len;
        if (end > (uint64_t)s.st_size) break;
        last = h.number;
        at = end;
    }
    if (REAL(ftruncate)(journal, at)) broken("the journal");
    journal_len = at;
    went_on = at > 0;
    c->step = last;
}

__attribute__((constructor)) static void begin(void) {
#define FIND(name) real_##name = dlsym(RTLD_NEXT, #name);
    EACH(FIND)
    const char *control = getenv("DISKS_CONTROL"), *folder = getenv("DISKS_ROOT");
    journal_path = getenv("DISKS_JOURNAL");
    really = getenv("DISKS_REALLY") != NULL;
    if (getenv("DISKS_KIND")) file_system = strtol(getenv("DISKS_KIND"), NULL, 0);
    if (!control || !folder || !journal_path) { errno = EINVAL; broken("DISKS_ROOT, DISKS_JOURNAL or DISKS_CONTROL isn't set"); }
    if (!realpath(folder, root)) broken("DISKS_ROOT");
    root_len = strlen(root);
    int fd = REAL(open)(control, O_RDWR | O_CLOEXEC);
    struct stat s;
    if (fd < 0 || fstat(fd, &s) || s.st_size != sizeof *c) broken("DISKS_CONTROL has another size than this expects");
    c = mmap(NULL, sizeof *c, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (c == MAP_FAILED) broken("DISKS_CONTROL");
    close(fd);
    journal = REAL(open)(journal_path, O_RDWR | O_CREAT | O_APPEND | O_CLOEXEC, 0600);
    if (journal < 0) broken("the journal");
    go_on();
}

static int is_ours(const char *path) { return !strncmp(path, root, root_len) && (path[root_len] == '/' || !path[root_len]); }

// The disk of a path that's ours. A folder is on the same disk as what's in it.
static int disk_of(const char *path) {
    const char *in = path + root_len + (path[root_len] == '/');
    for (int d = 0; d < DISKS; d++)
        for (int i = 0; i < 16 && c->paths[d][i][0]; i++) {
            size_t n = strlen(c->paths[d][i]);
            if (!strncmp(in, c->paths[d][i], n) && (in[n] == '/' || !in[n])) return d;
        }
    return 0;
}

static void path_of(int fd, char *path, size_t size) {
    char link[64];
    snprintf(link, sizeof link, "/proc/self/fd/%d", fd);
    ssize_t n = readlink(link, path, size - 1);
    path[n < 0 ? 0 : n] = 0;
}

// Where a name really is, with every link in its folder followed. The name itself can be a link, or not be there.
static const char *whole(int dir, const char *name, char *into, size_t size) {
    char given[PATH_MAX], folder[PATH_MAX];
    if (name[0] == '/' || dir == AT_FDCWD) snprintf(given, sizeof given, "%s", name);
    else {
        path_of(dir, given, sizeof given);
        size_t n = strlen(given);
        snprintf(given + n, sizeof given - n, "/%s", name);
    }
    size_t end = strlen(given);
    while (end > 1 && given[end - 1] == '/') given[--end] = 0;
    char *last = strrchr(given, '/');
    if (last) *last = 0;
    if (!realpath(last ? (last == given ? "/" : given) : ".", folder)) return snprintf(into, size, "%s", name), into;
    snprintf(into, size, "%s/%s", folder, last ? last + 1 : given);
    return into;
}

static void folder_of(const char *path, char *into, size_t size) {
    snprintf(into, size, "%s", path);
    char *last = strrchr(into, '/');
    if (last && last != into) *last = 0;
}

// Which files and folders have something that their next flush would write. After a kill, nobody knows, so then it's all of them. `changed`
// is where the journal was after the last change to a file, until a flush that began later has ended.
enum { FILES = 8192 };
static struct file { uint64_t dev, ino, changed; int dirty, disk; } files[FILES];
static struct file *file_of(const struct stat *s) {
    for (int i = 0; i < FILES; i++) {
        if (!files[i].ino) { files[i].dev = s->st_dev; files[i].ino = s->st_ino; files[i].dirty = went_on; }
        if (files[i].ino == s->st_ino && files[i].dev == s->st_dev) return &files[i];
    }
    errno = ENOMEM;
    broken("too many files");
    return NULL;
}

static int *dirty(const struct stat *s) { return &file_of(s)->dirty; }

static void file_changed(const struct stat *s, int disk) {
    struct file *f = file_of(s);
    f->dirty = 1;
    f->disk = disk;
    f->changed = journal_len;
}

static int both_have_some(void) {
    int has[DISKS] = {0};
    for (int i = 0; i < FILES && files[i].ino; i++) if (files[i].changed) has[files[i].disk] = 1;
    return has[1] && has[2];
}

static void folder_changed(const char *path) {
    char folder[PATH_MAX];
    struct stat s;
    folder_of(path, folder, sizeof folder);
    if (!stat(folder, &s)) *dirty(&s) = 1;
}

// Whether this fault has begun for the operation with number `at`.
static int is_on(struct disk *d, uint64_t fault, uint64_t at) { return d->fault == fault && at >= d->from; }

static void strike(struct disk *d, uint64_t at) {
    if (!d->struck) d->struck = at;
    d->hits++;
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    d->last_hit = now.tv_sec + now.tv_nsec / 1e9;
}

// Takes the turn. Whoever is stuck here has given it back, so everyone else can go on. After that it's the turn of whoever comes back from
// this, and the next step is theirs.
static void take_turn(struct disk *d, uint64_t what) {
    pthread_mutex_lock(&turn);
    if (!is_on(d, HANG, c->step + 1) || !(d->hangs & what)) return;
    strike(d, c->step + 1);
    d->hanging++;
    while (is_on(d, HANG, c->step + 1) && (d->hangs & what)) {
        pthread_mutex_unlock(&turn);
        usleep(500);
        pthread_mutex_lock(&turn);
    }
    d->hanging--;
}

// The caller has the turn. Every change and flush comes through here just before it happens, and gets its number.
static uint64_t step(uint32_t kind, int disk) {
    uint64_t at = ++c->step, struck = 0;
    c->disks[disk].steps++;
    for (int d = 1; d < DISKS; d++) if (c->disks[d].struck > struck) struck = c->disks[d].struck;
    if (at == c->stop_at || (c->stop_after && struck && at >= struck + c->stop_after) || (c->stop_both && at >= c->stop_both && both_have_some()) ||
        (disk && c->stop_disk == (uint64_t)disk && c->disks[disk].steps == c->stop_disk_at)) {
        c->stopped_kind = kind;
        c->stopped_disk = disk;
        c->stopped = at;
        kill(getpid(), SIGKILL);
        for (;;) pause();
    }
    return at;
}

static void note(uint32_t kind, const char *path, uint64_t offset, uint64_t len, const void *rest) {
    struct head h = {kind, strlen(path), offset, len, c->step};
    struct iovec parts[3] = {{&h, sizeof h}, {(void *)path, h.path_len}, {(void *)rest, len}};
    ssize_t all = sizeof h + h.path_len + len;
    if (writev(journal, parts, 3) != all) broken("writing the journal");
    journal_len += all;
}

// A data file starts with a page that says what it is. Then come the places for roots, 1 MB apart, and everything else is after 8 MB. Only
// database 1 counts. That's the first one that opens after a failure, so both.py knows when the server gets to it.
static int is_root(const char *path, uint64_t offset) {
    const char *name = strrchr(path, '/');
    return name && name - path >= 2 && !strncmp(name - 2, "/1/data", 8) && offset >= 8192 && offset < 8 << 20;
}

static int all_zeros(const char *bytes, size_t len) { return !len || (!bytes[0] && !memcmp(bytes, bytes + 1, len - 1)); }

// The place in `log_writes` for a file of a log, which is in a folder with the database's number, or in `users`. -1 for any other file.
static int log_of(const char *path) {
    const char *name = strrchr(path, '/');
    if (!name || (strcmp(name, "/log0") && strcmp(name, "/log1"))) return -1;
    while (name > path && name[-1] != '/') name--;
    if (!strncmp(name, "users/", 6)) return 0;
    long n = strtol(name, NULL, 10);
    return n > 0 && n < LOGS ? n : LOGS - 1;
}

// Only for what the server says, because its log can be on a disk that hangs too. A server changes no other file this way. This isn't a
// step, and it isn't in the journal: nothing is promised about those lines.
ssize_t write(int fd, const void *bytes, size_t len) {
    if (c && (fd == 1 || fd == 2)) {
        char path[PATH_MAX];
        path_of(fd, path, sizeof path);
        if (is_ours(path)) {
            take_turn(&c->disks[disk_of(path)], HANG_WRITE);
            pthread_mutex_unlock(&turn);  // Only the wait matters here.
        }
    }
    if (!real_write) real_write = dlsym(RTLD_NEXT, "write");
    return REAL(write)(fd, bytes, len);
}

ssize_t pwrite(int fd, const void *bytes, size_t len, off_t offset) {
    char path[PATH_MAX];
    path_of(fd, path, sizeof path);
    if (!is_ours(path)) return REAL(pwrite)(fd, bytes, len, offset);
    int on = disk_of(path);
    struct disk *d = &c->disks[on];
    char *old = calloc(1, len ? len : 1);
    if (!old) broken("memory");
    take_turn(d, HANG_WRITE);
    struct stat s;
    if (fstat(fd, &s)) broken("the size of a file");
    uint64_t at = step(WRITE, on);
    int why = 0;
    if (is_on(d, DEAD, at)) { strike(d, at); why = EIO; }
    uint64_t size = s.st_size, end = offset + len;
    if (!why && end > size && is_on(d, FULL, at)) {
        if (end - size > d->room) {
            strike(d, at);
            end = size + d->room;
            if (end <= (uint64_t)offset) why = ENOSPC; else len = end - offset;
        }
        if (!why && end > size) d->room -= end - size;
    }
    // A program can't know what a write that failed left behind, but one that a full disk refused did nothing.
    int log = log_of(path);
    if (log >= 0 && why != ENOSPC) c->log_writes[log]++;
    ssize_t done = -1;
    if (!why) {
        for (size_t got = 0; got < len;) {
            ssize_t r = REAL(pread)(fd, old + got, len - got, offset + got);
            if (r < 0) broken("reading what was there");
            if (r == 0) break;  // past the end, where there were no bytes: zeros
            got += r;
        }
        if (end > size) note(SIZE, path, size, 0, NULL);
        uint64_t zeros = len;
        if (all_zeros(old, len)) note(ZEROS, path, offset, sizeof zeros, &zeros); else note(WRITE, path, offset, len, old);
        file_changed(&s, on);
        if (is_root(path, offset)) *dirty(&s) = NEW_ROOT;
        done = REAL(pwrite)(fd, bytes, len, offset);
        if (done != (ssize_t)len) broken("a write on the real disk");
    }
    pthread_mutex_unlock(&turn);
    free(old);
    if (why) errno = why;
    return done;
}

// What Linux shows in this part of a file and the disk doesn't have, put back to what was there before. Linux writes what's waiting before it
// reads straight from the disk, so only what a failed flush lost is different. It writes whole pages, so changing any of a page again also
// saves what was lost of it before. The caller has the turn.
static int as_on_disk(const char *path, char *bytes, uint64_t from, uint64_t len) {
    enum { PAGE = 4096 };
    struct change { uint64_t at, offset, len, data; int lost; } *all = NULL;
    size_t count = 0, room = 0;
    uint64_t kept = 0;
    int differs = 0;
    char name[PATH_MAX];
    for (uint64_t at = 0; at < journal_len;) {
        struct head h;
        if (REAL(pread)(journal, &h, sizeof h, at) != sizeof h || h.path_len >= sizeof name || REAL(pread)(journal, name, h.path_len, at + sizeof h) != h.path_len) broken("reading the journal");
        name[h.path_len] = 0;
        uint64_t rest = at + sizeof h + h.path_len;
        if (!strcmp(name, path)) {
            if (h.kind == FLUSH && h.offset > kept) kept = h.offset;
            if (h.kind == FAILED) {
                uint64_t is_gone;
                if (REAL(pread)(journal, &is_gone, sizeof is_gone, rest) != sizeof is_gone) broken("reading the journal");
                // What's gone from memory too was put back in the file itself.
                size_t left = 0;
                for (size_t i = 0; i < count; i++) {
                    if (all[i].at >= kept && all[i].at < h.offset) { if (is_gone) continue; all[i].lost = 1; }
                    all[left++] = all[i];
                }
                count = left;
            }
            if (h.kind == WRITE || h.kind == ZEROS) {
                uint64_t size = h.len;
                if (h.kind == ZEROS && REAL(pread)(journal, &size, sizeof size, rest) != sizeof size) broken("reading the journal");
                for (uint64_t start = h.offset, end; start < h.offset + size; start = end) {
                    end = (start / PAGE + 1) * PAGE;
                    if (end > h.offset + size) end = h.offset + size;
                    if (start >= from + len || start / PAGE < from / PAGE) continue;
                    for (size_t i = 0; i < count; i++) if (all[i].offset / PAGE == start / PAGE && all[i].lost) all[i].lost = 0, all[i].at = at;
                    if (count == room) { room = room ? room * 2 : 256; all = realloc(all, room * sizeof *all); if (!all) broken("memory"); }
                    all[count++] = (struct change){at, start, end - start, h.kind == ZEROS ? 0 : rest + start - h.offset, 0};
                }
            }
        }
        at = rest + h.len;
    }
    while (count-- > 0)
        for (uint64_t i = 0; all[count].lost && i < all[count].len; i++) {
            uint64_t to = all[count].offset + i;
            char old = 0;
            if (to < from || to >= from + len) continue;
            if (all[count].data && REAL(pread)(journal, &old, 1, all[count].data + i) != 1) broken("reading the journal");
            differs |= bytes[to - from] != old;
            bytes[to - from] = old;
        }
    free(all);
    return differs;
}

ssize_t pread(int fd, void *bytes, size_t len, off_t offset) {
    if (!real_pread) real_pread = dlsym(RTLD_NEXT, "pread");
    char path[PATH_MAX];
    if (!c || !(fcntl(fd, F_GETFL) & O_DIRECT)) return REAL(pread)(fd, bytes, len, offset);
    path_of(fd, path, sizeof path);
    if (!is_ours(path)) return REAL(pread)(fd, bytes, len, offset);
    pthread_mutex_lock(&turn);
    ssize_t got = REAL(pread)(fd, bytes, len, offset);
    int why = errno;
    if (got > 0) c->past_linux += as_on_disk(path, bytes, offset, got);
    pthread_mutex_unlock(&turn);
    errno = why;
    return got;
}

int ftruncate(int fd, off_t to) {
    char path[PATH_MAX];
    path_of(fd, path, sizeof path);
    if (!is_ours(path)) return REAL(ftruncate)(fd, to);
    int on = disk_of(path);
    struct disk *d = &c->disks[on];
    take_turn(d, HANG_WRITE);
    struct stat s;
    if (fstat(fd, &s)) broken("the size of a file");
    uint64_t at = step(SIZE, on);
    int r = -1, why = 0;
    if (is_on(d, DEAD, at)) { strike(d, at); why = EIO; } else {
        uint64_t now = to;
        note(SIZE, path, s.st_size, sizeof now, &now);
        file_changed(&s, on);
        r = REAL(ftruncate)(fd, to);
        why = errno;
        if (r) broken("a new size on the real disk");
        if (to < s.st_size && is_on(d, FULL, at)) d->room += s.st_size - to;
    }
    pthread_mutex_unlock(&turn);
    errno = why;
    return r;
}

// Whether a change to the names in a folder goes ahead. The caller has the turn, and gives it back if it doesn't.
static int may_change(struct disk *d, int makes_something, uint64_t at) {
    int why = is_on(d, DEAD, at) ? EIO : makes_something && is_on(d, FULL, at) && d->room < 4096 ? ENOSPC : 0;
    if (!why) return 1;
    strike(d, at);
    pthread_mutex_unlock(&turn);
    errno = why;
    return 0;
}

static int open_file(int dir, const char *name, int flags, mode_t mode) {
    char room[PATH_MAX], target[PATH_MAX];
    const char *path = whole(dir, name, room, sizeof room);
    // An open goes to wherever a link leads.
    if (realpath(path, target)) path = target;
    if (!is_ours(path)) return REAL(openat)(dir, name, flags, mode);
    if (flags & O_TRUNC) { errno = ENOSYS; broken("this can't undo O_TRUNC"); }
    int on = disk_of(path);
    struct disk *d = &c->disks[on];
    take_turn(d, HANG_OPEN);
    if (!(flags & O_CREAT)) { pthread_mutex_unlock(&turn); return REAL(openat)(dir, name, flags, mode); }
    struct stat s;
    int is_new = lstat(path, &s) != 0;
    if (is_new) {
        if (!may_change(d, 1, step(MADE, on))) return -1;
        note(MADE, path, 0, 0, NULL);
    }
    int fd = REAL(openat)(dir, name, flags, mode), why = errno;
    if (is_new && fd >= 0) {
        folder_changed(path);
        // The number of a deleted file can be used again.
        if (!fstat(fd, &s)) *dirty(&s) = 1;
    }
    pthread_mutex_unlock(&turn);
    errno = why;
    return fd;
}

#define MODE(flags) mode_t mode = 0; if ((flags) & (O_CREAT | O_TMPFILE)) { va_list v; va_start(v, flags); mode = va_arg(v, mode_t); va_end(v); }
int open(const char *path, int flags, ...) { MODE(flags) return open_file(AT_FDCWD, path, flags, mode); }
int openat(int dir, const char *path, int flags, ...) { MODE(flags) return open_file(dir, path, flags, mode); }

int mkdirat(int dir, const char *name, mode_t mode) {
    char room[PATH_MAX];
    const char *path = whole(dir, name, room, sizeof room);
    struct stat s;
    if (!is_ours(path) || !lstat(path, &s)) return REAL(mkdirat)(dir, name, mode);
    int on = disk_of(path);
    struct disk *d = &c->disks[on];
    take_turn(d, HANG_WRITE);
    if (!may_change(d, 1, step(MADE, on))) return -1;
    note(MADE, path, 0, 0, NULL);
    int r = REAL(mkdirat)(dir, name, mode), why = errno;
    folder_changed(path);
    if (!stat(path, &s)) *dirty(&s) = 0;
    pthread_mutex_unlock(&turn);
    errno = why;
    return r;
}
int mkdir(const char *path, mode_t mode) { return mkdirat(AT_FDCWD, path, mode); }

int rename(const char *from, const char *to) {
    char a[PATH_MAX], b[PATH_MAX];
    from = whole(AT_FDCWD, from, a, sizeof a);
    to = whole(AT_FDCWD, to, b, sizeof b);
    if (!is_ours(from)) return REAL(rename)(from, to);
    int on = disk_of(from);
    struct disk *d = &c->disks[on];
    take_turn(d, HANG_WRITE);
    struct stat s;
    if (!lstat(to, &s)) { errno = ENOSYS; broken("this can't undo a rename over another file"); }
    if (!may_change(d, 0, step(RENAMED, on))) return -1;
    note(RENAMED, from, 0, strlen(to), to);
    int r = REAL(rename)(from, to), why = errno;
    folder_changed(to);
    pthread_mutex_unlock(&turn);
    errno = why;
    return r;
}

int unlinkat(int dir, const char *name, int flags) {
    char room[PATH_MAX], kept[PATH_MAX + 40] = "";
    const char *path = whole(dir, name, room, sizeof room);
    struct stat s;
    if (!is_ours(path) || lstat(path, &s)) return REAL(unlinkat)(dir, name, flags);
    if (S_ISDIR(s.st_mode) && !(flags & AT_REMOVEDIR)) return REAL(unlinkat)(dir, name, flags);  // That only ever fails.
    int on = disk_of(path);
    struct disk *d = &c->disks[on];
    take_turn(d, HANG_WRITE);
    uint64_t at = step(REMOVED, on);
    if (!may_change(d, 0, at)) return -1;
    if (!(flags & AT_REMOVEDIR)) {
        snprintf(kept, sizeof kept, "%s.kept.%lu", journal_path, (unsigned long)c->step);
        REAL(unlink)(kept);  // from an earlier run with this journal
        if (linkat(AT_FDCWD, path, AT_FDCWD, kept, 0)) broken("keeping a removed file");
    }
    note(REMOVED, path, 0, strlen(kept), kept);
    int r = REAL(unlinkat)(dir, name, flags), why = errno;
    if (!r && kept[0] && is_on(d, FULL, at)) d->room += s.st_size;
    folder_changed(path);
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
    if (what == SYS_fstatfs && !r) ((struct statfs *)a[1])->f_type = file_system;
    return r;
}

// Puts back what was in this file before every write since its last good flush, newest first. The caller has the turn.
static void lose(int fd, const char *path) {
    struct entry { uint64_t at, offset, len, data; } *all = NULL;
    size_t count = 0, room = 0;
    uint64_t kept = 0;
    char name[PATH_MAX];
    for (uint64_t at = 0; at < journal_len;) {
        struct head h;
        if (REAL(pread)(journal, &h, sizeof h, at) != sizeof h || h.path_len >= sizeof name || REAL(pread)(journal, name, h.path_len, at + sizeof h) != h.path_len) broken("reading the journal");
        name[h.path_len] = 0;
        if (!strcmp(name, path)) {
            if (h.kind == FLUSH && h.offset > kept) kept = h.offset;
            if (h.kind == WRITE || h.kind == ZEROS) {
                if (count == room) { room = room ? room * 2 : 256; all = realloc(all, room * sizeof *all); if (!all) broken("memory"); }
                struct entry e = {at, h.offset, h.len, at + sizeof h + h.path_len};
                if (h.kind == ZEROS) {
                    if (REAL(pread)(journal, &e.len, sizeof e.len, e.data) != sizeof e.len) broken("reading the journal");
                    e.data = 0;
                }
                all[count++] = e;
            }
        }
        at += sizeof h + h.path_len + h.len;
    }
    struct stat s;
    if (fstat(fd, &s)) broken("the size of a file");
    while (count-- > 0 && all[count].at >= kept) {
        // Part of it can have been cut off since, or all of it.
        if (all[count].offset >= (uint64_t)s.st_size) continue;
        uint64_t len = all[count].len;
        if (all[count].offset + len > (uint64_t)s.st_size) len = s.st_size - all[count].offset;
        char *old = calloc(1, len ? len : 1);
        if (!old || (all[count].data && REAL(pread)(journal, old, len, all[count].data) != (ssize_t)len)) broken("reading the journal");
        if (REAL(pwrite)(fd, old, len, all[count].offset) != (ssize_t)len) broken("putting bytes back");
        free(old);
    }
    free(all);
}

static int flush(int fd, int (*real)(int)) {
    char path[PATH_MAX];
    path_of(fd, path, sizeof path);
    if (!is_ours(path)) return real(fd);
    int on = disk_of(path);
    struct disk *d = &c->disks[on];
    take_turn(d, HANG_FLUSH);
    struct stat s;
    if (fstat(fd, &s)) broken("a file to flush");
    int had_some = *dirty(&s);
    *dirty(&s) = 0;
    uint64_t at = step(FLUSH, on);
    d->flushes++;
    uint64_t before = journal_len;
    int fails = is_on(d, DEAD, at);
    uint64_t lost = 0;
    if (had_some && d->times && (!d->only_root || had_some == NEW_ROOT) && (is_on(d, FAIL, at) || is_on(d, LOSE, at))) {
        fails = 1;
        d->times--;
        if (d->fault == LOSE && !S_ISDIR(s.st_mode)) { lose(fd, path); lost = 1; }
    }
    if (fails) {
        strike(d, at);
        // A file system that can't write its own journal stops altogether.
        if (S_ISDIR(s.st_mode)) { d->fault = DEAD; d->from = 0; }
        note(FAILED, path, before, sizeof lost, &lost);
    }
    pthread_mutex_unlock(&turn);
    if (fails) { errno = EIO; return -1; }
    if (!really) usleep(1000);
    else if (real(fd)) broken("a flush on the real disk");
    pthread_mutex_lock(&turn);
    note(FLUSH, path, before, 0, NULL);
    struct file *f = file_of(&s);
    if (f->changed <= before) f->changed = 0;
    pthread_mutex_unlock(&turn);
    return 0;
}

int fdatasync(int fd) { return flush(fd, REAL(fdatasync)); }
int fsync(int fd) { return flush(fd, REAL(fsync)); }
