#pragma once
#include <stdint.h>
#include <stddef.h>

namespace matc {
constexpr uint8_t version = 1;
constexpr uint8_t channel = 6;
constexpr size_t maxFrames = 96;
constexpr size_t maxSources = 100;
constexpr uint32_t staleMs = 3000;
constexpr uint32_t sourceRowMs = 90000;
constexpr uint32_t uartBaud = 460800;

// Link presence is distinct from a selectable tracking snapshot.
constexpr uint8_t presenceTag = 0xa7;
constexpr uint8_t presenceAckTag = 0xa8;
struct Presence {
  uint8_t tag;
  uint8_t version;
  uint8_t freshSources;
  uint8_t forwarding;
  uint8_t sequence;
};
static_assert(sizeof(Presence) == 5, "presence format changed");
inline bool valid(const Presence &presence) {
  return presence.tag == presenceTag && presence.version == version &&
         presence.freshSources <= maxSources && presence.forwarding <= 1;
}

struct PresenceAck {
  uint8_t tag;
  uint8_t version;
  uint8_t sequence;
};
static_assert(sizeof(PresenceAck) == 3, "presence acknowledgment format changed");
inline bool valid(const PresenceAck &ack) {
  return ack.tag == presenceAckTag && ack.version == version;
}

// Little-endian. One complete snapshot per source. Source zero is reserved.
struct __attribute__((packed)) Track {
  uint8_t version;
  uint32_t id;
  uint16_t remainingMs;
  char label[25];
  uint8_t length;
  uint8_t frames[maxFrames];
};
static_assert(sizeof(Track) == 129, "wire format changed");
inline bool valid(const Track &track) {
  return track.version == version && track.id && track.remainingMs &&
         track.remainingMs <= staleMs && track.label[24] == 0 &&
         track.length && track.length <= maxFrames;
}
// Tracker emits MAVLink 1 GPS_RAW_INT followed by GLOBAL_POSITION_INT.
inline bool hasMavlinkPosition(const Track &track) {
  constexpr size_t gpsFrameSize = 38;
  constexpr size_t globalFrameSize = 36;
  const auto &frames = track.frames;
  return track.length == gpsFrameSize + globalFrameSize &&
         frames[0] == 0xfe && frames[1] == 30 && frames[5] == 24 &&
         frames[gpsFrameSize] == 0xfe && frames[gpsFrameSize + 1] == 28 &&
         frames[gpsFrameSize + 5] == 33;
}

}
