#!/bin/sh
# Put a tag or a commit on this server. See README.md, "Deploy". Run it as root.
set -eu

# A function, because the checkout replaces this file while the shell reads it.
main() {
    cd /opt/triage/app
    git fetch --tags origin
    git rev-parse --verify --quiet "$1^{commit}" >/dev/null

    db=/var/lib/triage/db/triage.sqlite
    echo "Model runs that this stops; they start again after the deploy:"
    runuser -u triage-work -- sqlite3 $db \
        "SELECT repo || '#' || number FROM run WHERE status = 'running'" || true
    printf "Deploy %s? [y/N] " "$1"
    read -r answer
    [ "$answer" = y ]

    systemctl stop triage-web triage-work
    runuser -u triage-backup -- deploy/backup.sh "before-$1"
    git checkout --quiet --detach "$1"
    # The service users can read the Python of the system, not one that uv installs for root.
    UV_PYTHON_DOWNLOADS=never uv sync --frozen --all-packages --no-dev --compile-bytecode
    systemctl daemon-reload
    systemctl start triage-work triage-web
    # Not healthy until the first check-in of the daemon.
    curl --silent --show-error --fail --retry 30 --retry-delay 2 --retry-all-errors \
        http://127.0.0.1:8000/healthz
    echo
}

main "$1"
