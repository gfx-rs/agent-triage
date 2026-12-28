#!/bin/sh
# Write a checked copy of the database to /var/backups/triage/<name>.sqlite.
set -eu
copy=/var/backups/triage/$1.sqlite
rm -f "$copy" "$copy-wal" "$copy-shm"
sqlite3 /var/lib/triage/db/triage.sqlite ".timeout 10000" ".backup $copy"
[ "$(sqlite3 "$copy" 'PRAGMA integrity_check')" = ok ]
