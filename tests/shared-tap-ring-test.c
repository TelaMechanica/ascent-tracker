#define main tracker_ingress_main
#include "../receiver/tracker_ingress.c"
#undef main
#include <assert.h>

int main(int argc, char **argv)
{
    assert(argc == 2);
    a_ring_writer writer;
    a_ring_reader reader;
    uint64_t previous = 0, last_data = 0;
    assert(a_ring_writer_open(&writer, argv[1], 1));
    a_ring_reader_init(&reader, argv[1]);
    const uint8_t historical[] = {0xaa};
    a_ring_write(&writer, historical, sizeof historical);
    poll_tap(&reader, &previous, &last_data); /* Do not emit old data. */
    const uint8_t fresh[] = {0xca, 0xfe};
    a_ring_write(&writer, fresh, sizeof fresh);
    poll_tap(&reader, &previous, &last_data);
    assert(reader.rpos == writer.hdr->wpos);
    a_ring_writer_bind(&writer, writer.hdr, 2); /* Producer restart. */
    poll_tap(&reader, &previous, &last_data);
    assert(!reader.ok);
    poll_tap(&reader, &previous, &last_data);
    uint8_t backlog[8192] = {0};
    a_ring_write(&writer, backlog, sizeof backlog);
    poll_tap(&reader, &previous, &last_data);
    assert(!reader.ok);
    a_ring_writer_close(&writer);
    return 0;
}
