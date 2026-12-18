#!/bin/sh
# Run through the selected, authenticated MAX WF's SSH session.
set -eu
umask 077
parent=/usrdata/ascent/widgets
root=$parent/tracker
hook=/etc/init.d/S99ztracker
[ "$(uname -m)" = aarch64 ] && [ -x /ar8030soc/GlassesUI ] &&
    [ -x /ar8030soc/esp_upgrade.sh ] || { echo 'Expected a MAX WF receiver' >&2; exit 1; }
mkdir -p "$parent"
exec 9>"$parent/.tracker-install.lock"
flock -x 9
[ ! -e "$root" ] && [ ! -L "$root" ] && [ ! -e "$hook" ] && [ ! -L "$hook" ] ||
    { echo 'Tracker is already installed. Existing files were preserved.' >&2; exit 1; }
stage=$(mktemp -d "$parent/.tracker.XXXXXX")
trap 'rm -rf "$stage"' EXIT
trap 'exit 1' HUP INT TERM
tar -xzf - -C "$stage"
test -x "$stage/tracker-ingress"
test -x "$stage/python/bin/python3.11"
test -x "$stage/S99ztracker"
test -x "$stage/uart-session"
test -f "$stage/host/receiver_ingress.py"
mv -T "$stage" "$root"
if ! ln -s "$root/S99ztracker" "$hook"; then
    mv -T "$root" "$stage"
    exit 1
fi
sync
echo "Tracker installed. Start the service to discover sources. CoT requires a valid UTC clock."
