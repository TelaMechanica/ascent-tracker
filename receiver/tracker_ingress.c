#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/filter.h>
#include <linux/if_ether.h>
#include <linux/if_packet.h>
#include <net/if.h>
#include <poll.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <termios.h>
#include <time.h>
#include <unistd.h>
#include "ascent_ring.h"

enum { TRACK_SIZE = 129, MAX_DATAGRAM = 8192 };

/* A passive ring reader; the mirror belongs to the receiver, not Tracker.
 * Bounded collection lets us reject a lapped or incomplete read before any
 * of its bytes are passed to a decoder. */
struct tap_buffer { uint8_t bytes[8192]; size_t size; };
static void collect_tap(void *opaque, const au8 *data, ausize size)
{
    struct tap_buffer *buffer = opaque;
    if (size <= sizeof(buffer->bytes) - buffer->size) {
        memcpy(buffer->bytes + buffer->size, data, size);
        buffer->size += size;
    }
}

static uint64_t monotonic_ms(void)
{
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now)) return 0;
    return (uint64_t)now.tv_sec * 1000 + (uint64_t)now.tv_nsec / 1000000;
}

static void tap_reset(a_ring_reader *ring)
{
    a_ring_reader_detach(ring);
    puts("TRACKER_TAP_RESET");
    fflush(stdout);
}

static void poll_tap(a_ring_reader *ring, uint64_t *previous, uint64_t *last_data)
{
    uint64_t now = monotonic_ms();
    if (!now) { if (ring->ok) tap_reset(ring); *previous = 0; return; }
    if (!ring->ok) {
        if (a_ring_reader_attach(ring)) *previous = *last_data = now;
        return; /* Attach starts at the live head, never historical bytes. */
    }
    if (now < *previous || now - *previous > 500) {
        tap_reset(ring); *previous = 0; return;
    }
    au64 head = __atomic_load_n(&ring->hdr->wpos, __ATOMIC_ACQUIRE);
    struct tap_buffer buffer = {{0}, 0};
    int restarted = 0;
    ausize count = a_ring_read(ring, sizeof(buffer.bytes), &restarted,
                               collect_tap, &buffer);
    if (restarted || count >= sizeof(buffer.bytes) || !ring->ok || ring->rpos < head) {
        tap_reset(ring); *previous = 0; return;
    }
    if (buffer.size) {
        printf("TRACKER_TAP %llu ", (unsigned long long)*previous);
        for (size_t i = 0; i < buffer.size; ++i) printf("%02x", buffer.bytes[i]);
        puts("");
        fflush(stdout);
        *last_data = now;
    } else if (now - *last_data >= 5000) {
        /* Recover if the producer's ring file was replaced while mapped. */
        tap_reset(ring); *previous = 0; return;
    }
    *previous = now;
}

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

static int forward_track(int uart, const uint8_t *track)
{
    if (track[0] != 1 || !(track[1] | track[2] | track[3] | track[4]) ||
        track[31] || !track[32] || track[32] > 96) return 0;
    unsigned lifetime = track[5] | (track[6] << 8);
    if (!lifetime || lifetime > 3000) return 0;
    uint8_t frame[TRACK_SIZE + 9] = {0xfe, 0xef, 0xf0, 0, TRACK_SIZE};
    unsigned sum = 0;
    memcpy(frame + 5, track, TRACK_SIZE);
    for (size_t i = 0; i < TRACK_SIZE; ++i) sum += track[i];
    frame[TRACK_SIZE + 5] = sum >> 8;
    frame[TRACK_SIZE + 6] = sum;
    frame[TRACK_SIZE + 7] = '\r';
    frame[TRACK_SIZE + 8] = '\n';
    return write_all(uart, frame, sizeof(frame));
}

static void emit_ipv4(const uint8_t *data, size_t count, int ifindex)
{
    if (count < 28 || (data[0] >> 4) != 4 || data[9] != 17 ||
        ((data[6] & 0x3f) || data[7])) return;
    size_t header = (data[0] & 15) * 4;
    if (header < 20 || (size_t)count < header + 8) return;
    const uint8_t *udp = data + header;
    unsigned port = (udp[2] << 8) | udp[3];
    size_t length = (udp[4] << 8) | udp[5];
    if (port != 4242 && port != 6969 && port != 14550 && port != 9100) return;
    if (length < 8 || length > MAX_DATAGRAM + 8 || header + length > (size_t)count) return;
    unsigned source_port = (udp[0] << 8) | udp[1];
    printf("%u %d %u.%u.%u.%u:%u ", port, ifindex,
           data[12], data[13], data[14], data[15], source_port);
    for (size_t i = 8; i < length; ++i) printf("%02x", udp[i]);
    puts("");
    fflush(stdout);
}

static void read_network(int packet)
{
    uint8_t data[MAX_DATAGRAM + 68];
    struct sockaddr_ll link;
    socklen_t link_size = sizeof(link);
    ssize_t count = recvfrom(packet, data, sizeof(data), 0,
                             (struct sockaddr *)&link, &link_size);
    if (count > 0 && link.sll_pkttype != PACKET_OUTGOING)
        emit_ipv4(data, (size_t)count, link.sll_ifindex);
}

static int open_ethernet_egress(void)
{
    unsigned index = if_nametoindex("eth0");
    if (!index) return -1;
    // Linux delivers outgoing copies only to all-protocol packet taps.
    int fd = socket(AF_PACKET, SOCK_RAW | SOCK_CLOEXEC, 0);
    if (fd < 0) return -1;
    struct sock_filter code[] = {
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, SKF_AD_OFF + SKF_AD_PKTTYPE),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, PACKET_OUTGOING, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, MAX_DATAGRAM + 90),
        BPF_STMT(BPF_RET | BPF_K, 0)
    };
    struct sock_fprog filter = {.len = sizeof(code) / sizeof(code[0]), .filter = code};
    struct sockaddr_ll link = {
        .sll_family = AF_PACKET, .sll_protocol = htons(ETH_P_ALL), .sll_ifindex = (int)index
    };
    if (setsockopt(fd, SOL_SOCKET, SO_ATTACH_FILTER, &filter, sizeof(filter)) == 0 &&
        bind(fd, (struct sockaddr *)&link, sizeof(link)) == 0) return fd;
    int error = errno;
    close(fd);
    errno = error;
    return -1;
}

static void read_ethernet_egress(int fd, int capture_only)
{
    uint8_t frame[MAX_DATAGRAM + 90];
    struct sockaddr_ll link;
    socklen_t link_size = sizeof(link);
    ssize_t count = recvfrom(fd, frame, sizeof(frame), 0,
                             (struct sockaddr *)&link, &link_size);
    if (count < ETH_HLEN || link.sll_pkttype != PACKET_OUTGOING) return;
    size_t ip = ETH_HLEN;
    unsigned type = ((unsigned)frame[12] << 8) | frame[13];
    while (type == ETH_P_8021Q || type == ETH_P_8021AD) {
        if ((size_t)count < ip + 4) return;
        type = ((unsigned)frame[ip + 2] << 8) | frame[ip + 3];
        ip += 4;
    }
    if (type == ETH_P_IP)
        emit_ipv4(frame + ip, (size_t)count - ip,
                  capture_only ? -link.sll_ifindex : link.sll_ifindex);
}

int main(int argc, char **argv)
{
    int capture_only = argc == 2 && strcmp(argv[1], "--capture-only") == 0;
    int no_panel = argc == 2 && strcmp(argv[1], "--no-panel") == 0;
    if (argc != 1 && !capture_only && !no_panel) return 2;
    if (capture_only) {
        int packet = socket(AF_PACKET, SOCK_DGRAM | SOCK_CLOEXEC, htons(ETH_P_IP));
        if (packet < 0) { perror("passive IPv4 receive socket"); return 1; }
        int egress = open_ethernet_egress();
        if (egress < 0) perror("passive Ethernet egress socket");
        struct pollfd descriptors[] = {{packet, POLLIN, 0}, {egress, POLLIN, 0}};
        puts("TRACKER_CAPTURE_READY");
        fflush(stdout);
        for (;;) {
            if (poll(descriptors, 2, -1) < 0) {
                if (errno == EINTR) continue;
                return 1;
            }
            if (descriptors[0].revents & POLLIN) read_network(packet);
            if (descriptors[1].revents & POLLIN) read_ethernet_egress(egress, 1);
        }
    }
    /* Keep network and shared telemetry processing alive on a factory
     * display. A negative descriptor is ignored by poll. No UART open,
     * termios change, station socket or forwarding in this mode. */
    int uart = -1;
    struct termios original, config;
    if (!no_panel) {
        uart = open("/dev/ttyS0", O_RDWR | O_NOCTTY | O_CLOEXEC);
        if (uart < 0) { perror("panel UART"); return 1; }
        if (tcgetattr(uart, &original) < 0) { perror("read UART settings"); return 1; }
        config = original;
        cfmakeraw(&config);
        cfsetispeed(&config, B115200);
        cfsetospeed(&config, B115200);
        if (tcsetattr(uart, TCSANOW, &config) < 0) { perror("configure UART"); return 1; }
    }

    int packet = socket(AF_PACKET, SOCK_DGRAM | SOCK_CLOEXEC, htons(ETH_P_IP));
    if (packet < 0) { perror("passive IPv4 receive socket"); return 1; }
    int egress = open_ethernet_egress();
    if (egress < 0) perror("passive Ethernet egress socket");
    int station = no_panel ? -1 : open_station_socket();
    if (!no_panel && station < 0) perror("station settings socket");
    struct pollfd descriptors[] = {
        {STDIN_FILENO, POLLIN, 0}, {packet, POLLIN, 0}, {egress, POLLIN, 0},
        {uart, POLLIN, 0}, {station, POLLIN, 0}
    };
    a_ring_reader tap;
    a_ring_reader_init(&tap, A_RING_PATH_TX);
    uint64_t tap_previous = 0, tap_last_data = 0;
    uint8_t track[TRACK_SIZE];
    size_t used = 0;
    fprintf(stderr, "TRACKER_INGRESS_READY\n");
    for (;;) {
        if (poll(descriptors, 5, 50) < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (descriptors[0].revents & (POLLIN | POLLHUP)) {
            ssize_t count = read(STDIN_FILENO, track + used, sizeof(track) - used);
            if (count <= 0) break;
            used += (size_t)count;
            if (used == sizeof(track)) {
                if (uart >= 0 && forward_track(uart, track) < 0) break;
                used = 0;
            }
        }
        if (descriptors[1].revents & POLLIN) read_network(packet);
        if (descriptors[2].revents & POLLIN) read_ethernet_egress(egress, 0);
        if (descriptors[3].revents & POLLIN) read_panel(uart, station);
        if (descriptors[4].revents & POLLIN && read_station_reply(station, uart) < 0) break;
        poll_tap(&tap, &tap_previous, &tap_last_data);
    }
    if (station >= 0) { close(station); unlink(station_reply.sun_path); }
    a_ring_reader_detach(&tap);
    if (egress >= 0) close(egress);
    if (uart >= 0) tcsetattr(uart, TCSANOW, &original);
    close(packet);
    if (uart >= 0) close(uart);
    return 0;
}
