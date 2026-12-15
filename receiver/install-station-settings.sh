#!/bin/sh
# Send the verified archive on stdin through the already-enrolled receiver session.
# Usage: sh install-station-settings.sh DIGEST [VERIFIED_MODEL VERIFIED_FIRMWARE]
# Pass identity read from the selected receiver by the enrolled host. These values
# enable the optional RTC bootstrap only after an independent on-device profile match.
set -eu
umask 077
digest=${1:-}
rtc_model=${2:-}
rtc_firmware=${3:-}
case "$digest" in ''|*[!a-f0-9]*) exit 2;; esac
[ "${#digest}" -eq 64 ] || exit 2
root=/usrdata/ascent/widgets/tracker
base="$root/station-settings"
hook=/etc/init.d/S99ztracker-settings
target="$base/current/receiver/S99ztracker-settings"
[ "$(uname -m)" = aarch64 ] && [ -x "$root/python/bin/python3.11" ] &&
    [ "$(readlink -f /etc/init.d/S99ztracker)" = "$root/S99ztracker" ] || exit 3
[ ! -L "$base" ] || exit 3
mkdir -p "$base"
exec 8>"$base/install.lock"
flock -x 8
if [ -e "$hook" ] || [ -L "$hook" ]; then [ "$(readlink "$hook")" = "$target" ] || exit 4; fi
old=$(readlink "$base/current" || :)
if [ -e "$base/current" ] || [ -L "$base/current" ]; then
    case "$old" in ''|*[!a-f0-9]*) exit 4;; esac
    [ "${#old}" -eq 64 ] && [ -x "$target" ] || exit 4
fi
stage=$(mktemp -d "$base/.install.XXXXXX")
rtc_temp=
cleanup() {
    [ -z "$rtc_temp" ] || rm -f "$rtc_temp"
    rm -rf "$stage"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
cat > "$stage/archive.tgz"
echo "$digest  $stage/archive.tgz" | sha256sum -c - >/dev/null
if [ ! -d "$base/$digest" ]; then
    mkdir "$stage/payload"
    tar -xzf "$stage/archive.tgz" -C "$stage/payload"
    (cd "$stage/payload" && sha256sum -c SHA256SUMS >/dev/null)
    mv -T "$stage/payload" "$base/$digest"
fi
(cd "$base/$digest" && sha256sum -c SHA256SUMS >/dev/null)
rtc_hook=/etc/init.d/S99y-ascent-rtc
rtc_hash=ee7851f3997c1e868ff8ba7e942d293e438c3289b1c7853a1d36ada0fba4f753
rtc_profile() {
    [ "$(printf %s "$rtc_model" | tr A-Z a-z)" = ascent_vrx_max_wf ] &&
        [ "$rtc_firmware" = Ascent_VRX_Max_19_2_17 ] &&
        [ "$(id -u)" = 0 ] || return 1
    set -- $(pidof ar_ldy_gnd)
    [ "$#" -eq 1 ] || return 1
    image=$(sha256sum "/proc/$1/exe") || return 1
    [ "${image%% *}" = 3168957c0e259f4fe6ccc68c0752bef431c4a5e79e123252966bf0014ba71db0 ] || return 1
    tree=/proc/device-tree
    [ "$(tr -d '\000' < "$tree/model")" = pro-rk3568 ] &&
        [ "$(tr -d '\000' < "$tree/aliases/i2c1")" = /i2c@fe5a0000 ] &&
        [ "$(tr -d '\000' < "$tree/i2c@fdd40000/pmic@20/compatible")" = rockchip,rk817 ] &&
        [ "$(tr -d '\000' < "$tree/i2c@fe5a0000/rtc@51/compatible")" = rtc,hym8563 ] &&
        [ "$(tr -d '\000' < "$tree/i2c@fe5a0000/rtc@51/status")" = disabled ] || return 1
    case "$(cat /sys/class/rtc/rtc0/name)" in rk808-rtc*) ;; *) return 1;; esac
    [ -c /dev/rtc0 ] && [ -c /dev/i2c-1 ] && [ -x /usr/sbin/i2ctransfer ] &&
        [ ! -e /usrdata/record/Ascent_time.txt ] && [ ! -L /sys/bus/i2c/devices/1-0051/driver ]
}
rtc_digest_ok() {
    [ -f "$1" ] && [ ! -L "$1" ] || return 1
    sum=$(sha256sum "$1") && [ "${sum%% *}" = "$rtc_hash" ]
}
rtc_installed() {
    rtc_digest_ok "$rtc_hook" &&
        LC_ALL=C ls -ldn "$rtc_hook" | awk '$1=="-rwxr-xr-x" && $3==0 {ok=1} END {exit !ok}'
}
bootstrap_rtc() {
    if [ -e "$rtc_hook" ] || [ -L "$rtc_hook" ]; then
        if rtc_installed; then echo 'RTC startup hook already verified.'
        else echo 'RTC bootstrap skipped. Existing hook is unrecognized.'; fi
        return 0
    fi
    if ! rtc_profile 2>/dev/null; then
        echo 'RTC bootstrap skipped. Exact receiver profile was not confirmed.'
        return 0
    fi
    payload="$base/$digest/receiver/S99y-ascent-rtc"
    if ! rtc_digest_ok "$payload"; then
        echo 'RTC bootstrap skipped. Reviewed hook payload unavailable.'
        return 0
    fi
    # Install the boot file only. Clock sampling and guarded repair belong to
    # the settings page; running the hook here would simulate a boot handoff.
    rtc_temp=$(mktemp /etc/init.d/.ascent-rtc.XXXXXX) &&
        cat "$payload" > "$rtc_temp" && chmod 0755 "$rtc_temp" &&
        rtc_digest_ok "$rtc_temp" && ln -T "$rtc_temp" "$rtc_hook" || {
            if rtc_installed; then echo 'RTC startup hook already verified.'
            else echo 'RTC bootstrap skipped. Hook installation could not be completed.'; fi
            return 0
        }
    if rtc_installed; then
        sync
        echo 'RTC startup hook installed and verified.'
    else
        # Remove only the exact link created by this installation.
        if [ ! -L "$rtc_hook" ] && [ "$rtc_temp" -ef "$rtc_hook" ]; then rm "$rtc_hook"; fi
        echo 'RTC bootstrap readback failed.'
    fi
}
if [ "$old" = "$digest" ] && [ -L "$hook" ] && "$hook" status; then
    bootstrap_rtc
    echo 'This settings build is already running.'
    exit 0
fi
was_running=0
if [ -n "$old" ] && "$target" status; then was_running=1; "$target" stop; fi
replace_current() {
    ln -s "$1" "$stage/current"
    mv -Tf "$stage/current" "$base/current"
}
had_hook=0
[ ! -L "$hook" ] || had_hook=1
apply() {
    replace_current "$digest" || return 1
    if [ "$had_hook" -eq 0 ]; then ln -s "$target" "$hook" || return 1; fi
    "$hook" start 8>&- || return 1
    sleep 1
    "$hook" status
}
if ! apply; then
    if [ -x "$hook" ]; then "$hook" stop || exit 5; fi
    if [ "$had_hook" -eq 0 ] && [ "$(readlink "$hook" || :)" = "$target" ]; then rm "$hook"; fi
    if [ -n "$old" ]; then
        replace_current "$old"
        if [ "$was_running" -eq 1 ]; then "$target" start 8>&-; fi
    else
        rm -f "$base/current"
    fi
    exit 1
fi
# Defer the independent hook until the widget transaction has passed. A
# failed widget update restores its previous release without installing an RTC hook.
bootstrap_rtc
sync
echo 'Settings supervisor running. Check each enabled local interface independently.'
