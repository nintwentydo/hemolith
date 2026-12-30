# The tools used to build the driver and to watch a server's system calls.
# Nothing here runs during a measurement except the SQLite library, which is
# linked into the driver.
FROM golang:alpine@sha256:8a75a689dd0c842764e6df05ff6d8a06fd2c2824f3668352f747bef28e6b39fa
RUN apk add --no-cache gcc musl-dev strace mimalloc2-dev
# The SHA-256 was taken from a file that matched the SHA3-256 on sqlite.org's download page.
RUN mkdir /sqlite && cd /sqlite \
 && wget -q https://sqlite.org/2026/sqlite-amalgamation-3550000.zip \
 && echo "c3408626159420e3096ff78825648787eb92e3e1250ecbae1ea096cfeb1fd782  sqlite-amalgamation-3550000.zip" | sha256sum -c \
 && unzip -j sqlite-amalgamation-3550000.zip && rm sqlite-amalgamation-3550000.zip
# Flags from https://sqlite.org/compile.html#recommended_compile_time_options.
# THREADSAFE=2 suits one connection per thread, which is how the driver works.
RUN cd /sqlite && gcc -O2 -march=x86-64-v3 -c sqlite3.c -o sqlite3.o \
    -DSQLITE_DQS=0 -DSQLITE_THREADSAFE=2 -DSQLITE_DEFAULT_MEMSTATUS=0 \
    -DSQLITE_LIKE_DOESNT_MATCH_BLOBS -DSQLITE_MAX_EXPR_DEPTH=0 \
    -DSQLITE_OMIT_DEPRECATED \
    -DSQLITE_OMIT_SHARED_CACHE -DSQLITE_STRICT_SUBTYPE=1 \
    -DSQLITE_OMIT_LOAD_EXTENSION -DHAVE_FDATASYNC=1 -DUSE_PREAD=1 \
 && ar rcs libsqlite3.a sqlite3.o
