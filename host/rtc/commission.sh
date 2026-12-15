#!/bin/sh
# Provision the MAX WF 19.2.17 calendar using a trusted UTC value from the host.
# Run through an already authenticated, receiver-bound management connection.
set -eu
export LC_ALL=C TZ=UTC0
mode=${1:?inspect or apply}
reference=${2:?trusted current Unix time in seconds}
boot=${3:?selected kernel boot ID}
payload=${4:?path to reviewed startup hook}
case "$mode" in inspect|apply) ;; *) exit 2 ;; esac
case "$reference" in ''|*[!0-9]*) exit 2 ;; esac
[ "${#reference}" = 10 ] && [ "$reference" -ge 1767225600 ] && [ "$reference" -lt 2145916800 ] || exit 2
refuse() { echo "MAX_RTC_$1"; exit 1; }
expected_hook=ee7851f3997c1e868ff8ba7e942d293e438c3289b1c7853a1d36ada0fba4f753
hook=/etc/init.d/S99y-ascent-rtc
check_boot() { [ "$(cat /proc/sys/kernel/random/boot_id)" = "$boot" ] || refuse BOOT_CHANGED; }
digest() { sha256sum "$1" | cut -d' ' -f1; }
check_boot
[ "$(id -u)" = 0 ] || refuse PERMISSION
if [ "$payload" != - ]; then
    [ -f "$payload" ] && [ ! -L "$payload" ] && [ "$(digest "$payload")" = "$expected_hook" ] || refuse PAYLOAD
fi
set -- $(pidof ar_ldy_gnd)
[ "$#" = 1 ] && [ "$(digest "/proc/$1/exe")" = 3168957c0e259f4fe6ccc68c0752bef431c4a5e79e123252966bf0014ba71db0 ] || refuse FIRMWARE
case "$(cat /sys/class/rtc/rtc0/name)" in rk808-rtc*) ;; *) refuse PROFILE ;; esac
[ ! -e /usrdata/record/Ascent_time.txt ] || refuse PENDING_VENDOR_SEED
[ ! -L "$hook" ] || refuse UNKNOWN_HOOK
if [ -e "$hook" ]; then
    [ -f "$hook" ] && [ "$(digest "$hook")" = "$expected_hook" ] || refuse UNKNOWN_HOOK
    ls -ldn "$hook" | awk '$1=="-rwxr-xr-x" && $3==0 {ok=1} END {exit !ok}' || refuse HOOK_PERMISSIONS
    installed=yes
else
    installed=no
fi
idle() {
    [ ! -L /sys/bus/i2c/devices/1-0051/driver ] || refuse BUS_IN_USE
    if ls -l /proc/[0-9]*/fd/* 2>/dev/null | grep -q ' -> /dev/i2c-1$'; then refuse BUS_IN_USE; fi
}
calendar() {
    idle
    bytes=$(/usr/sbin/i2ctransfer -y 1 w1@0x51 0x00 r9) || refuse CALENDAR_READ
    set -- $bytes
    [ "$#" = 9 ] || refuse CALENDAR_READ
    for b in "$@"; do case "$b" in 0x[0-9a-fA-F][0-9a-fA-F]) ;; *) refuse CALENDAR_READ ;; esac; done
    [ "$(($1 & 32))" = 0 ] || refuse OSCILLATOR_STOPPED
    vl=$(($3 & 128))
    bcd=$(printf '%02x%02x%02x%02x%02x%02x' "$(($3 & 127))" "$(($4 & 127))" "$(($5 & 63))" "$(($6 & 63))" "$(($8 & 31))" "$9")
}
calendar_ok() {
    [ "$vl" = 0 ] || return 1
    for delta in 0 -1 1 -2 2 -3 3 -4 4 -5 5; do
        wanted=$(busybox date -u -d "@$(($1 + 28800 + delta))" '+%S%M%H%d%m%y') || return 1
        [ "$wanted" != "$bcd" ] || return 0
    done
    return 1
}
uptime_s() { cut -d. -f1 /proc/uptime; }
start=$(uptime_s)
trusted_now() {
    elapsed=$(( $(uptime_s) - start ))
    [ "$elapsed" -ge 0 ] && [ "$elapsed" -le 30 ] || refuse STALE_REFERENCE
    now=$((reference + elapsed))
}
near() { [ "$1" -ge "$(($2 - 5))" ] && [ "$1" -le "$(($2 + 5))" ]; }
assess() {
    calendar
    trusted_now
    linux=$(date -u +%s)
    pmic=$(cat /sys/class/rtc/rtc0/since_epoch)
    for epoch in "$linux" "$pmic"; do
        case "$epoch" in ''|*[!0-9]*) refuse CLOCK_READ ;; esac
    done
    system_ok=no; pmic_ok=no; external_ok=no
    if near "$linux" "$now"; then system_ok=yes; fi
    if near "$pmic" "$now"; then pmic_ok=yes; fi
    if calendar_ok "$now"; then external_ok=yes; fi
}
assess
if [ "$mode" = inspect ]; then
    printf 'MAX_RTC_INSPECT system=%s pmic=%s external=%s hook=%s\n' "$system_ok" "$pmic_ok" "$external_ok" "$installed"
    exit 0
fi
check_boot
if [ "$system_ok" = no ]; then busybox date -u -s "@$now" >/dev/null || refuse SYSTEM_WRITE; fi
if [ "$pmic_ok" = no ]; then busybox hwclock -w -u -f /dev/rtc0 || refuse PMIC_WRITE; fi
if [ "$external_ok" = no ]; then
    idle
    trusted_now
    set -- $(busybox date -u -d "@$((now + 28800))" '+0x%S 0x%M 0x%H 0x%d 0x%w 0x%m 0x%y')
    [ "$#" = 7 ] || refuse CALENDAR_ENCODING
    /usr/sbin/i2ctransfer -y 1 w8@0x51 0x02 "$@" || refuse CALENDAR_WRITE
fi
assess
[ "$system_ok:$pmic_ok:$external_ok" = yes:yes:yes ] || refuse CLOCK_READBACK
check_boot
if [ "$installed" = no ]; then
    stage=$(mktemp /etc/init.d/.ascent-rtc.XXXXXX)
    trap 'rm -f "$stage"' EXIT
    if [ "$payload" = - ]; then cat > "$stage"; else cat "$payload" > "$stage"; fi
    chmod 0755 "$stage"
    [ "$(digest "$stage")" = "$expected_hook" ] || refuse HOOK_DIGEST
    ln -T "$stage" "$hook" || refuse HOOK_INSTALL
fi
[ "$(digest "$hook")" = "$expected_hook" ] && [ -x "$hook" ] || refuse HOOK_READBACK
check_boot
echo MAX_RTC_VERIFIED
