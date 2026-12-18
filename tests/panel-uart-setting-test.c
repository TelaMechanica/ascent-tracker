/* Exercise the legacy UART protocol on an inherited socket pair and temporary
 * local station socket. No packet taps or physical devices are used. */
#define main receiver_ingress_main
#include "../receiver/tracker_ingress.c"
#undef main

/* Historical adapter fixture. Never linked into Tracker ingress. */
static int write_all(int fd, const uint8_t *data, size_t length)
{
    while (length) {
        ssize_t written = write(fd, data, length);
        if (written < 0 && errno == EINTR) continue;
        if (written <= 0) return -1;
        data += written;
        length -= (size_t)written;
    }
    return 0;
}

/* One physical UART owner forwards fixed-size station settings messages to
 * an independent local worker. Applying a setting may restart this process. */
enum { PAIRING_SIZE = 21, STATION_SIZE = 57, STATION_FRAME = STATION_SIZE + 9 };
#ifndef TRACKER_RUNTIME_DIR
#define TRACKER_RUNTIME_DIR "/tmp/ascent-tracker"
#endif
static const struct sockaddr_un station_worker = {
    .sun_family = AF_UNIX, .sun_path = TRACKER_RUNTIME_DIR "/panel-station.sock"
};
static const struct sockaddr_un station_reply = {
    .sun_family = AF_UNIX, .sun_path = TRACKER_RUNTIME_DIR "/panel-reply.sock"
};
static const struct sockaddr_un pairing_client = {
    .sun_family = AF_UNIX, .sun_path = TRACKER_RUNTIME_DIR "/panel-pairing.sock"
};
static uint64_t pairing_deadline;
enum { PEER_SIZE = 38 };
static const struct sockaddr_un peer_client = {
    .sun_family = AF_UNIX, .sun_path = TRACKER_RUNTIME_DIR "/panel-peer.sock"
};
static uint64_t peer_deadline;
static uint8_t peer_request[PEER_SIZE];

/* The existing UART owner forwards only typed build and settings requests. */
static const struct sockaddr_un options_client = {
    .sun_family = AF_UNIX, .sun_path = TRACKER_RUNTIME_DIR "/panel-options.sock"
};
static uint64_t options_deadline;
static uint8_t options_opcode, options_id[10];

static int valid_options_request(const uint8_t *p, ssize_t length)
{
    static const uint8_t zero[38];
    if (length == 4) return memcmp(p, zero, 4) != 0;
    if (length != 38 || p[0] != 1 || !memcmp(p+2, zero, 8) || p[37]) return 0;
    if (p[1] == 1) return !memcmp(p+10, zero, 28);
    if (p[1] != 2 || (p[10]&1) || !memcmp(p+10, zero, 6) || !memcmp(p+16, zero, 8)) return 0;
    for (int i=28; i<33; ++i) {
        switch (p[i]) {
        case 0: case 2: case 3: case 4: case 6: case 10: case 11: break;
        default: return 0;
        }
    }
    for (int i=33; i<37; ++i) if (p[i]>8) return 0;
    return 1;
}

static int valid_peer_request(const uint8_t *p)
{
    static const uint8_t zero[PEER_SIZE];
    if (p[0] != 1 || p[2] || p[3] || !memcmp(p + 4, zero, 8)) return 0;
    if (p[1] == 1) return !memcmp(p + 12, zero, PEER_SIZE - 12);
    return p[1] == 2 && memcmp(p + 12, zero, 8) &&
           !(p[20] & 1) && !(p[26] & 1) && !(p[32] & 1) &&
           memcmp(p + 20, zero, 6) && memcmp(p + 32, zero, 6) &&
           memcmp(p + 20, p + 32, 6) && memcmp(p + 26, p + 32, 6);
}
static const struct sockaddr_un status_client = {
    .sun_family = AF_UNIX, .sun_path = TRACKER_RUNTIME_DIR "/panel-status.sock"
};
static uint64_t status_deadline;

static unsigned panel_reply_size(uint8_t opcode)
{
    switch (opcode) {
    case 0x71: return 12;
    case 0x72: return STATION_SIZE;
    case 0x73: return PAIRING_SIZE;
    case 0x74: return 7;
    case 0x76: return 39;
    case 0x77: return PEER_SIZE;
    case 0x78: return 46;
    default: return 0;
    }
}
static const struct sockaddr_un recovery_client = {
    .sun_family = AF_UNIX, .sun_path = TRACKER_RUNTIME_DIR "/panel-recovery.sock"
};
static uint64_t recovery_deadline;
static uint8_t recovery_nonce[4];

static int open_station_socket(void)
{
    int fd = socket(AF_UNIX, SOCK_DGRAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    if (fd < 0) return -1;
    /* uart-session holds the lifetime ownership lock. The old native process
     * may have been killed during a settings transaction. */
    unlink(station_reply.sun_path);
    if (bind(fd, (const struct sockaddr *)&station_reply, sizeof(station_reply)) < 0 ||
        chmod(station_reply.sun_path, 0600) < 0) {
        close(fd);
        return -1;
    }
    return fd;
}

static unsigned panel_sum(const uint8_t *payload, size_t length)
{
    unsigned sum = 0;
    for (size_t i = 0; i < length; ++i) sum += payload[i];
    return sum;
}

static void read_panel(int uart, int station)
{
    static uint8_t frame[STATION_FRAME];
    static size_t used = 0;
    uint8_t buf[256];
    ssize_t count = read(uart, buf, sizeof(buf));
    for (ssize_t i = 0; i < count; ++i) {
        uint8_t byte = buf[i];
        if ((used == 0 && byte != 0xfe) || (used == 1 && byte != 0xef) ||
            (used == 2 && !panel_reply_size(byte)) || (used == 3 && byte != 0) ||
            (used == 4 && byte != panel_reply_size(frame[2]))) {
            used = byte == 0xfe ? 1 : 0;
            if (used) frame[0] = byte;
            continue;
        }
        frame[used++] = byte;
        if (used < 5 || used != (size_t)frame[4] + 9) continue;
        size_t length = frame[4];
        unsigned sum = panel_sum(frame + 5, length);
        if (frame[5 + length] == (sum >> 8) && frame[6 + length] == (sum & 255) &&
            frame[7 + length] == '\r' && byte == '\n') {
            const struct sockaddr_un *dest = NULL;
            if (frame[2] == 0x71 && frame[5] == 1 && status_deadline && frame[6] == 3) {
                uint64_t now = monotonic_ms();
                if (now && now <= status_deadline) dest = &status_client;
                status_deadline = 0;
            }
            if (frame[2] == 0x72 && !memcmp(frame + 5, "MSL1", 4)) dest = &station_worker;
            if (frame[2] == 0x73 && frame[5] == 1 && pairing_deadline) {
                uint64_t now = monotonic_ms();
                if (now && now <= pairing_deadline) dest = &pairing_client;
                pairing_deadline = 0;
            }
            if (frame[2] == 0x74 && frame[5] == 1 && recovery_deadline &&
                !memcmp(frame + 8, recovery_nonce, sizeof(recovery_nonce))) {
                uint64_t now = monotonic_ms();
                if (now && now <= recovery_deadline) dest = &recovery_client;
                recovery_deadline = 0;
            }
            if (options_deadline && frame[2] == options_opcode &&
                (frame[2] == 0x76 ? !memcmp(frame+8, options_id, 4) : !memcmp(frame+5, options_id, 10))) {
                uint64_t now = monotonic_ms();
                if (now && now <= options_deadline) dest = &options_client;
                options_deadline = 0;
            }
            if (frame[2] == 0x77 && peer_deadline) {
                const uint8_t *p = frame + 5;
                uint64_t now = monotonic_ms();
                if (now && now <= peer_deadline && p[0] == 1 && p[1] == peer_request[1] &&
                    p[2] <= 7 && !p[3] && !memcmp(p + 4, peer_request + 4, 8) &&
                    (p[1] == 1 || (!memcmp(p + 12, peer_request + 12, 14) &&
                                    !memcmp(p + 32, peer_request + 32, 6)))) {
                    dest = &peer_client;
                    peer_deadline = 0;
                }
            }
            if (dest) (void)sendto(station, frame + 5, length, MSG_DONTWAIT,
                                   (const struct sockaddr *)dest, sizeof(*dest));
        }
        used = byte == 0xfe ? 1 : 0;
    }
}

static int read_station_reply(int station, int uart)
{
    uint8_t frame[STATION_FRAME] = {0xfe, 0xef, 0xf2, 0, STATION_SIZE};
    struct sockaddr_un sender = {0};
    socklen_t size = sizeof(sender);
    ssize_t n = recvfrom(station, frame + 5, STATION_SIZE, MSG_TRUNC,
                         (struct sockaddr *)&sender, &size);
    if (n == 5 && sender.sun_family == AF_UNIX &&
        !strncmp(sender.sun_path, status_client.sun_path, sizeof(sender.sun_path)) &&
        !memcmp(frame + 5, "STAT?", 5)) {
        static const uint8_t query[] = {0xfe, 0xef, 0xf1, 0, 0, 0, 0, 13, 10};
        uint64_t now = monotonic_ms();
        if (!now || now <= status_deadline) return 0;
        status_deadline = now + 1500;
        return write_all(uart, query, sizeof(query));
    }
    if (n == 9 && sender.sun_family == AF_UNIX &&
        !strncmp(sender.sun_path, recovery_client.sun_path, sizeof(sender.sun_path)) &&
        !memcmp(frame + 5, "BOOT?", 5)) {
        uint64_t now = monotonic_ms();
        if (!now || now <= recovery_deadline) return 0;
        uint8_t query[] = {0xfe, 0xef, 0xf4, 0, 4, 0, 0, 0, 0, 0, 0, 13, 10};
        memcpy(recovery_nonce, frame + 10, 4);
        memcpy(query + 5, recovery_nonce, 4);
        unsigned sum = panel_sum(recovery_nonce, 4);
        query[9] = sum >> 8;
        query[10] = sum;
        recovery_deadline = now + 1500;
        return write_all(uart, query, sizeof(query));
    }
    if (n == 5 && sender.sun_family == AF_UNIX &&
        !strncmp(sender.sun_path, pairing_client.sun_path, sizeof(sender.sun_path)) &&
        !memcmp(frame + 5, "PAIR?", 5)) {
        static const uint8_t query[] = {0xfe, 0xef, 0xf3, 0, 0, 0, 0, '\r', '\n'};
        uint64_t now = monotonic_ms();
        if (!now || now <= pairing_deadline) return 0;
        pairing_deadline = now + 1500;
        return write_all(uart, query, sizeof(query));
    }
    if (sender.sun_family == AF_UNIX &&
        !strncmp(sender.sun_path, options_client.sun_path, sizeof(sender.sun_path)) &&
        valid_options_request(frame+5, n)) {
        uint64_t now = monotonic_ms();
        if (!now || now <= options_deadline) return 0;
        options_deadline = now + 1500;
        options_opcode = n == 4 ? 0x76 : 0x78;
        memcpy(options_id, frame+5, n == 4 ? 4 : 10);
        frame[2] = options_opcode | 0x80;
        frame[4] = (uint8_t)n;
        unsigned sum = panel_sum(frame+5, n);
        frame[5+n] = sum >> 8;
        frame[6+n] = sum;
        frame[7+n] = 13;
        frame[8+n] = 10;
        return write_all(uart, frame, n+9);
    }
    if (n == PEER_SIZE && sender.sun_family == AF_UNIX &&
        !strncmp(sender.sun_path, peer_client.sun_path, sizeof(sender.sun_path)) &&
        valid_peer_request(frame + 5)) {
        uint64_t now = monotonic_ms();
        if (!now || now <= peer_deadline) return 0;
        memcpy(peer_request, frame + 5, PEER_SIZE);
        peer_deadline = now + (peer_request[1] == 1 ? 1500 : 6000);
        frame[2] = 0xf7;
        frame[4] = PEER_SIZE;
        unsigned sum = panel_sum(peer_request, PEER_SIZE);
        frame[5 + PEER_SIZE] = sum >> 8;
        frame[6 + PEER_SIZE] = sum;
        frame[7 + PEER_SIZE] = '\r';
        frame[8 + PEER_SIZE] = '\n';
        return write_all(uart, frame, PEER_SIZE + 9);
    }
    if (n != STATION_SIZE || sender.sun_family != AF_UNIX ||
        strncmp(sender.sun_path, station_worker.sun_path, sizeof(sender.sun_path))) return 0;
    unsigned sum = panel_sum(frame + 5, STATION_SIZE);
    frame[STATION_SIZE + 5] = sum >> 8;
    frame[STATION_SIZE + 6] = sum;
    frame[STATION_SIZE + 7] = '\r';
    frame[STATION_SIZE + 8] = '\n';
    return write_all(uart, frame, sizeof(frame));
}

int main(void)
{
    int station = open_station_socket();
    if (station < 0) return 1;
    struct pollfd fds[] = {{STDIN_FILENO, POLLIN, 0}, {station, POLLIN, 0}};
    for (;;) {
        if (poll(fds, 2, -1) < 0) return 2;
        if (fds[0].revents & POLLHUP) break;
        if (fds[0].revents & POLLIN) read_panel(STDIN_FILENO, station);
        if (fds[1].revents & POLLIN && read_station_reply(station, STDIN_FILENO) < 0) return 3;
    }
    unlink(station_reply.sun_path);
    close(station);
    return 0;
}
