/* Run the production UART handlers on an inherited socket pair and temporary
 * local station socket. No packet taps or physical devices are used. */
#define main receiver_ingress_main
#include "../receiver/tracker_ingress.c"
#undef main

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
