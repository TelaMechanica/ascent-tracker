#pragma once
#include <string.h>
#include "MatcWire.h"

namespace matc {

using TrackSender = bool (*)(const Track &);

// Called by the custom panel's existing frame dispatcher after its framing
// and checksum checks. Other opcodes continue through the panel dispatcher.
inline bool dispatchTrack(uint8_t assignedOpcode, uint8_t opcode,
                          const uint8_t *payload, size_t size, TrackSender send) {
  if (assignedOpcode < 0x80 || assignedOpcode == 0xe1 || assignedOpcode == 0xe2 ||
      opcode != assignedOpcode || !payload || size != sizeof(Track) || !send) {
    return false;
  }
  Track track{};
  memcpy(&track, payload, sizeof(track));
  return valid(track) && send(track);
}

}
