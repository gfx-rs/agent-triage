#!/bin/sh
# Write a checked copy of the database to /var/backups/triage/<name>.sqlite.
set -eu
copy=/var/backups/triage/$1.sqlite
rm -f "$copy" "$copy-wal" "$copy-shm"
# With `rw`, a missing database is an error and not a new, empty one.
sqlite3 "file:/var/lib/triage/db/triage.sqlite?mode=rw" ".timeout 10000" ".backup $copy"
[ "$(sqlite3 "$copy" 'PRAGMA integrity_check')" = ok ]
# An error if there is no such table.
sqlite3 "$copy" "SELECT 1 FROM run LIMIT 1" >/dev/null
