#!/bin/sh
# Put the docs that only a Mac can fetch, the headers of macOS, in the doc store of the server. Run it
# on a Mac in the checkout, with the command that connects to the server as root:
# deploy/push-mac-docs.sh ssh root@<server>
set -eu

temp=$(mktemp -d)
trap 'rm -rf "$temp"' EXIT
cat > "$temp/fetch.py" <<'END'
import sys
from pathlib import Path

from agent_docs import config, fetch

if __name__ == "__main__":
    docs = [d for d in config.load() if d.needs_mac]
    if fetch.build(Path(sys.argv[1]), docs):
        sys.exit("a fetch failed")
    print(*(d.name for d in docs))
END
names=$(uv run python "$temp/fetch.py" "$temp/docs")

# The state file of each doc keeps its time, which is the time of the fetch.
# shellcheck disable=SC2086
COPYFILE_DISABLE=1 tar -c --no-xattrs -f "$temp/docs.tar" -C "$temp/docs" $names

# Unpack beside the old docs first, so that a broken transfer leaves them in place. This text goes in
# single quotes, so it must have none.
cat > "$temp/unpack.sh" <<'END'
set -eu
store=/var/lib/triage/docs
new=$(mktemp -d "$store/.mac-XXXXXX")
trap "rm -rf $new" EXIT
tar -x -C "$new"
for doc in "$new"/*; do
    name=${doc##*/}
    [ ! -e "$store/$name" ] || mv "$store/$name" "$new/.old-$name"
    mv "$doc" "$store/$name"
done
END
"$@" "runuser -u triage-work -- sh -c '$(cat "$temp/unpack.sh")'" < "$temp/docs.tar"
echo "Sent: $names"
