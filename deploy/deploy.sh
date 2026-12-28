#!/bin/sh
# Put a tag, a branch or a commit on this server. See README.md, "Deploy". Run it as root.
set -eu

# A function, because the checkout replaces this file while the shell reads it.
main() {
    cd /opt/triage/app
    git fetch --tags origin
    commit=$(git rev-parse --verify --quiet "origin/$1^{commit}" ||
        git rev-parse --verify --quiet "$1^{commit}") || {
        echo "$1 is not a tag, a branch or a commit" >&2
        exit 1
    }

    db=/var/lib/triage/db/triage.sqlite
    git log -1 --oneline "$commit"
    echo "Model runs that this stops; they start again after the deploy:"
    runuser -u triage-work -- sqlite3 $db \
        "SELECT repo || '#' || number FROM run WHERE status = 'running'" 2>/dev/null || true
    printf "Deploy? [y/N] "
    read -r answer
    [ "$answer" = y ] || { echo "Not deployed." >&2; exit 1; }

    systemctl stop triage-web triage-work
    # The database of a new server is empty.
    if [ -s $db ]; then
        copy=before-$(date +%Y%m%dT%H%M%S)
        runuser -u triage-backup -- deploy/backup.sh "$copy"
        echo "The copy of the database is $copy."
        find /var/backups/triage -name 'before-*' -mtime +30 -delete
    fi
    git checkout --quiet --detach "$commit"
    # The service users can read the Python of the system, not one that uv installs for root.
    UV_PYTHON_PREFERENCE=only-system uv sync --frozen --all-packages --no-dev --compile-bytecode
    systemctl daemon-reload
    systemctl start triage-work triage-web
    # Not healthy until the first check-in of the daemon.
    curl --silent --show-error --fail --retry 30 --retry-delay 2 --retry-all-errors \
        http://127.0.0.1:8000/healthz
    echo
}

main "$1"
