-- Run on every connection.
PRAGMA journal_mode = WAL;         -- readers and the writer don't block each other
PRAGMA synchronous = FULL;         -- flush the log at every commit. WAL's usual NORMAL can lose the newest commits
PRAGMA foreign_keys = ON;          -- off by default
PRAGMA mmap_size = 34359738368;    -- read straight from Linux's cache instead of copying each page
PRAGMA cache_size = -8000;         -- 8 MB for each connection. The shared cache above does most of the work
PRAGMA temp_store = MEMORY;
PRAGMA wal_autocheckpoint = 4000;  -- copy the log into the database every 16 MB instead of every 4 MB
PRAGMA busy_timeout = 10000;
