/* Foreground companion to panel_station --panel-only. The supervisor owns
 * the display lease and passes an already exclusive serial descriptor.
 * Only status polls are accepted, even if a full station binds the socket. */
#include <errno.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <termios.h>
#include <time.h>
#include <unistd.h>

#ifndef TRACKER_RUNTIME_DIR
#define TRACKER_RUNTIME_DIR "/tmp/ascent-panel"
#endif
static const struct sockaddr_un station_worker = {
    .sun_family = AF_UNIX, .sun_path = TRACKER_RUNTIME_DIR "/panel-station.sock"
};
static const struct sockaddr_un station_reply = {
    .sun_family = AF_UNIX, .sun_path = TRACKER_RUNTIME_DIR "/panel-reply.sock"
};
enum { STATION_SIZE = 57, STATION_FRAME = STATION_SIZE + 9 };
enum { REPORT = 8, WAITING = 10, REPORT_BARS = 11, ROWS = 15, PANEL_ROWS = 17 };
static volatile sig_atomic_t stopping;
static void stop(int sig) { (void)sig; stopping = 1; }

struct pending {
    uint8_t sequence[8];
    uint64_t deadline;
};
static struct pending polls[19];
static uint64_t last_exchange;

static uint64_t now_ms(void)
{
    struct timespec t;
    if (clock_gettime(CLOCK_MONOTONIC, &t)) return 0;
    return (uint64_t)t.tv_sec * 1000 + t.tv_nsec / 1000000;
}

static unsigned panel_sum(const uint8_t *p, size_t n)
{
    unsigned sum = 0;
    while (n--) sum += *p++;
    return sum;
}

static int valid_message(const uint8_t *p)
{
    uint32_t crc = UINT32_MAX;
    for (unsigned i = 0; i < STATION_SIZE - 4; ++i) {
        crc ^= p[i];
        for (unsigned bit = 0; bit < 8; ++bit)
            crc = (crc >> 1) ^ ((crc & 1) ? UINT32_C(0xedb88320) : 0);
    }
    crc = ~crc;
    for (unsigned i = 0; i < 4; ++i)
        if (p[STATION_SIZE - 4 + i] != (uint8_t)(crc >> (8 * i))) return 0;
    return 1;
}

/* Fixed-length frames only. Slide past noise, including truncated packets.
 * The worker checks the inner CRC and selector semantics before answering. */
static int read_status(int uart, int peer)
{
    static const uint8_t prefix[] = {0xfe, 0xef, 0x72, 0, STATION_SIZE, 'M', 'S', 'L', '1'};
    static uint8_t frame[STATION_FRAME];
    static size_t used;
    uint8_t buf[256];
    ssize_t count = read(uart, buf, sizeof(buf));
    if (count < 0 && (errno == EINTR || errno == EAGAIN)) return 0;
    if (count <= 0) return 1;
    for (ssize_t i = 0; i < count; ++i) {
        frame[used++] = buf[i];
        while (used && memcmp(frame, prefix, used < sizeof(prefix) ? used : sizeof(prefix))) {
            --used;
            memmove(frame, frame + 1, used);
        }
        if (used < sizeof(frame)) continue;
        uint8_t *p = frame + 5;
        if (panel_sum(p, STATION_SIZE) != (unsigned)(p[57] * 256 + p[58]) ||
            p[59] != 13 || p[60] != 10) {
            --used;
            memmove(frame, frame + 1, used);
            continue;
        }
        used = 0;
        if (!valid_message(p)) continue;
        unsigned reply;
        switch (p[4]) {
        case REPORT: case REPORT_BARS: reply = WAITING; break;
        case ROWS: case PANEL_ROWS: reply = p[4] + 1; break;
        default: continue;
        }
        uint64_t now = now_ms();
        if (!now) return 1;
        if (send(peer, p, STATION_SIZE, 0) != STATION_SIZE) {
            if (errno == EAGAIN || errno == EINTR) continue;
            return 1;
        }
        memcpy(polls[reply].sequence, p + 5, 8);
        polls[reply].deadline = now + 1000;
    }
    return 0;
}

/* This bridge never routes settings, pairing, recovery or station writes.
 * Only the local status worker can send to our connected datagram socket. */
static int emit_status(int peer, int uart)
{
    uint8_t frame[STATION_FRAME] = {0xfe, 0xef, 0xf2, 0, STATION_SIZE};
    uint8_t *p = frame + 5;
    ssize_t n = recv(peer, p, STATION_SIZE, MSG_TRUNC);
    if (n < 0) return errno == EAGAIN || errno == EINTR ? 0 : -1;
    if (n != STATION_SIZE || memcmp(p, "MSL1", 4) || !valid_message(p) ||
        (p[4] != 10 && p[4] != 16 && p[4] != 18)) return 0;
    struct pending *pending = &polls[p[4]];
    uint64_t now = now_ms();
    if (!now || now >= pending->deadline || memcmp(pending->sequence, p + 5, 8)) return 0;
    pending->deadline = 0;
    last_exchange = now;
    unsigned sum = panel_sum(p, STATION_SIZE);
    p[STATION_SIZE] = sum >> 8;
    p[STATION_SIZE + 1] = sum;
    p[STATION_SIZE + 2] = 13;
    p[STATION_SIZE + 3] = 10;
    for (size_t offset = 0; offset < sizeof(frame); ) {
        ssize_t written = write(uart, frame + offset, sizeof(frame) - offset);
        if (written < 0 && errno == EINTR && !stopping) continue;
        if (written <= 0) return -1;
        offset += (size_t)written;
    }
    return 0;
}

static int unchanged(const char *path, const struct stat *saved)
{
    struct stat now;
    return !lstat(path, &now) && S_ISSOCK(now.st_mode) && now.st_dev == saved->st_dev &&
           now.st_ino == saved->st_ino;
}

static int bridge_loop(int uart, int peer, const struct stat *worker, const struct stat *bound)
{
    struct pollfd fds[] = {{STDIN_FILENO, POLLIN, 0}, {uart, POLLIN, 0}, {peer, POLLIN, 0}};
    last_exchange = now_ms();
    if (!last_exchange) return 1;
    while (!stopping) {
        if (poll(fds, 3, 250) < 0) {
            if (errno == EINTR) continue;
            return 1;
        }
        if (stopping || fds[0].revents) break;
        /* Three missed two-second polls plus a response window. Return
         * control so the supervisor can restore the stock display. */
        if (now_ms() - last_exchange >= 7000) return 1;
        if (!unchanged(station_worker.sun_path, worker) ||
            !unchanged(station_reply.sun_path, bound)) return 1;
        if ((fds[1].revents | fds[2].revents) & (POLLERR | POLLHUP | POLLNVAL)) return 1;
        if ((fds[1].revents & POLLIN) && read_status(uart, peer)) return 1;
        if ((fds[2].revents & POLLIN) && emit_status(peer, uart)) return 1;
    }
    return 0;
}

int main(int argc, char **argv)
{
    struct stat info, bound, worker;
    struct termios old, raw;
    char *end;
    if (argc != 2 || fstat(STDIN_FILENO, &info) || !S_ISFIFO(info.st_mode)) return 2;
    long descriptor = strtol(argv[1], &end, 10);
    if (*end || descriptor < 3 || descriptor > INT32_MAX) return 2;
    int uart = (int)descriptor;
    if (tcgetattr(uart, &old) || lstat(TRACKER_RUNTIME_DIR, &info) ||
        !S_ISDIR(info.st_mode) || info.st_uid != geteuid() || (info.st_mode & 077)) return 2;
    umask(0077);
    signal(SIGTERM, stop);
    signal(SIGINT, stop);
    signal(SIGHUP, stop);
    int peer = socket(AF_UNIX, SOCK_DGRAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    if (peer < 0 || lstat(station_worker.sun_path, &worker) || !S_ISSOCK(worker.st_mode) ||
        connect(peer, (const struct sockaddr *)&station_worker, sizeof(station_worker)) ||
        bind(peer, (const struct sockaddr *)&station_reply, sizeof(station_reply)) ||
        lstat(station_reply.sun_path, &bound)) return 1;
    raw = old;
    cfmakeraw(&raw);
    int result = 1;
    if (!cfsetispeed(&raw, B115200) && !cfsetospeed(&raw, B115200) &&
        !tcsetattr(uart, TCSANOW, &raw)) {
        result = bridge_loop(uart, peer, &worker, &bound);
        if (tcsetattr(uart, TCSANOW, &old)) result = 1;
    }
    close(peer);
    if (!unchanged(station_reply.sun_path, &bound) || unlink(station_reply.sun_path)) result = 1;
    return result;
}
