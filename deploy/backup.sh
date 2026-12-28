#!/bin/sh
# Write a checked copy of the database to /var/backups/triage/<name>.sqlite.zst. With no name, the
# name is the day of the week, so that the last 7 copies stay.
set -eu
copy=/var/backups/triage/${1:-$(date +%A)}.sqlite
rm -f "$copy"
sqlite3 /var/lib/triage/db/triage.sqlite ".timeout 10000" ".backup $copy"
[ "$(sqlite3 "$copy" 'PRAGMA integrity_check')" = ok ]
zstd --quiet --force --rm "$copy"
