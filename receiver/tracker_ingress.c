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

#ifndef TRACKER_RUNTIME_DIR
#define TRACKER_RUNTIME_DIR "/tmp/ascent-tracker"
#endif
#ifndef INDEPENDENT_PANEL_DIR
#define INDEPENDENT_PANEL_DIR "/tmp/ascent-panel"
#endif
static const struct sockaddr_un track_source = {
    .sun_family = AF_UNIX, .sun_path = TRACKER_RUNTIME_DIR "/panel-track.sock"
};
static const struct sockaddr_un track_sink = {
    .sun_family = AF_UNIX, .sun_path = INDEPENDENT_PANEL_DIR "/tracker.sock"
};

static int private_directory(const char *path)
{
    struct stat info;
    return !lstat(path, &info) && S_ISDIR(info.st_mode) &&
           info.st_uid == geteuid() && !(info.st_mode & 077);
}

/* The station launcher serializes ingress. Retire only a stale socket in
 * our own directory. The independent panel owns its endpoint at all times. */
static int open_track_socket(void)
{
    struct stat info;
    if (!private_directory(TRACKER_RUNTIME_DIR)) return -1;
    if (!lstat(track_source.sun_path, &info)) {
        if (!S_ISSOCK(info.st_mode) || info.st_uid != geteuid() ||
            unlink(track_source.sun_path)) return -1;
    } else if (errno != ENOENT) return -1;
    int fd = socket(AF_UNIX, SOCK_DGRAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    if (fd < 0) return -1;
    if (bind(fd, (const struct sockaddr *)&track_source, sizeof(track_source)) < 0) {
        close(fd);
        return -1;
    }
    if (chmod(track_source.sun_path, 0600) < 0) {
        unlink(track_source.sun_path);
        close(fd);
        return -1;
    }
    return fd;
}

static void forward_track(int outlet, const uint8_t *track)
{
    if (track[0] != 1 || !(track[1] | track[2] | track[3] | track[4]) ||
        track[31] || !track[32] || track[32] > 96) return;
    unsigned lifetime = track[5] | (track[6] << 8);
    if (!lifetime || lifetime > 3000) return;
    struct stat info;
    /* Resolve the receiver anew for every snapshot. No retries, spool
     * or dependence on the panel being up when the bridge starts. */
    if (outlet >= 0 && private_directory(INDEPENDENT_PANEL_DIR) &&
        !lstat(track_sink.sun_path, &info) && S_ISSOCK(info.st_mode) &&
        info.st_uid == geteuid() && !(info.st_mode & 077))
        (void)sendto(outlet, track, TRACK_SIZE, MSG_DONTWAIT,
                     (const struct sockaddr *)&track_sink, sizeof(track_sink));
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
    if (!capture_only && !no_panel) return 2;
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
    int packet = socket(AF_PACKET, SOCK_DGRAM | SOCK_CLOEXEC, htons(ETH_P_IP));
    if (packet < 0) { perror("passive IPv4 receive socket"); return 1; }
    int egress = open_ethernet_egress();
    if (egress < 0) perror("passive Ethernet egress socket");
    int outlet = open_track_socket();
    struct pollfd descriptors[] = {
        {STDIN_FILENO, POLLIN, 0}, {packet, POLLIN, 0}, {egress, POLLIN, 0}
    };
    a_ring_reader tap;
    a_ring_reader_init(&tap, A_RING_PATH_TX);
    uint64_t tap_previous = 0, tap_last_data = 0;
    uint8_t track[TRACK_SIZE];
    size_t used = 0;
    fprintf(stderr, "TRACKER_INGRESS_READY\n");
    for (;;) {
        if (poll(descriptors, 3, 50) < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (descriptors[0].revents & (POLLIN | POLLHUP)) {
            ssize_t count = read(STDIN_FILENO, track + used, sizeof(track) - used);
            if (count <= 0) break;
            used += (size_t)count;
            if (used == sizeof(track)) {
                forward_track(outlet, track);
                used = 0;
            }
        }
        if (descriptors[1].revents & POLLIN) read_network(packet);
        if (descriptors[2].revents & POLLIN) read_ethernet_egress(egress, 0);
        poll_tap(&tap, &tap_previous, &tap_last_data);
    }
    if (outlet >= 0) { close(outlet); unlink(track_source.sun_path); }
    a_ring_reader_detach(&tap);
    if (egress >= 0) close(egress);
    close(packet);
    return 0;
}
