#pragma once
#include <stdint.h>
#include <string.h>

namespace matc {

// Local preferences only. A source is the opaque Track.id assigned by this MAX.
// Neither display labels, row indexes, positions nor telemetry are persisted.
enum class Role : uint8_t { Forward = 1, Playback };
struct __attribute__((packed)) Choice {
  uint8_t version;
  Role role;
  uint8_t peer[6];
  uint32_t source;
  uint8_t enabled;
};

inline bool samePeer(const uint8_t *left, const uint8_t *right) {
  return memcmp(left, right, 6) == 0;
}
inline bool usablePeer(const uint8_t *peer) {
  const uint8_t zero[6]{};
  return !(peer[0] & 1) && !samePeer(peer, zero);
}
inline bool validChoice(const Choice &value, Role role) {
  return value.version == 1 && value.role == role && usablePeer(value.peer) && value.enabled <= 1 &&
         (role == Role::Forward ? value.source == 0 : (!value.enabled || value.source != 0));
}

// Storage returns Empty for a new installation, Data for the exact record size,
// and Invalid for errors. Never infer enabled from an invalid read.
enum class Record { Empty, Data, Invalid };
template <typename Storage>
class ChoiceMemory {
 public:
  ChoiceMemory(Role role, Storage storage) : role_(role), storage_(storage) {}
  Choice current{};

  // A generic replacement panel image can reuse the peer in its existing NVS record.
  bool loadSaved() {
    current = {};
    Choice saved{};
    Record result = storage_.read(saved);
    if (result == Record::Empty) return true;
    if (result != Record::Data || !validChoice(saved, role_)) return false;
    current = saved;
    return true;
  }

  bool load(const uint8_t *peer) {
    if (!loadSaved()) return false;
    if (!current.version || samePeer(peer, current.peer)) return true;
    current = {};
    return storage_.erase();
  }

  bool set(const uint8_t *peer, uint32_t source, bool enabled) {
    Choice next{1, role_, {}, source, uint8_t(enabled)};
    memcpy(next.peer, peer, 6);
    if (!validChoice(next, role_)) return false;
    if (!memcmp(&current, &next, sizeof(next))) return true;
    if (storage_.write(next)) {
      Choice check{};
      if (storage_.read(check) == Record::Data && !memcmp(&next, &check, sizeof(check))) {
        current = next;
        return true;
      }
    }
    // Even if a preference write fails, don't leave an old armed record
    // behind when the storage still permits removing it.
    current = {};
    storage_.erase();
    return false;
  }

  bool clear() {
    current = {};
    return storage_.erase();
  }

 private:
  Role role_;
  Storage storage_;
};

class Playback {
 public:
  uint32_t source = 0;
  bool wanted = false, playing = false;
  void choose(uint32_t id, bool enabled) {
    source = id;
    wanted = enabled && id;
    playing = false;
  }
  // A repeat belongs only to a play session established by a fresh frame.
  // A loss of peer or source disarms runtime delivery until fresh data returns.
  bool canOutput(bool peerForwarding, uint32_t id, bool isFresh, bool visible) {
    if (!wanted || !peerForwarding || !visible || !source || id != source) playing = false;
    else if (isFresh) playing = true;
    return playing;
  }
};
}
