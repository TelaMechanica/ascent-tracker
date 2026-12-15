#pragma once
#include "MatcPanel.h"

namespace matc {

class SourceList {
 public:
  void expire(uint32_t now) {
    size_t keep = 0;
    for (size_t i = 0; i < count_; ++i) {
      if (uint32_t(now - rows_[i].lastReport) < sourceRowMs) rows_[keep++] = rows_[i];
    }
    count_ = keep;
    if (scroll_ >= count_) scroll_ = count_ ? count_ - 1 : 0;
  }

  bool receive(const Track &track, uint32_t now, TrackSender send) {
    if (!valid(track)) return false;
    expire(now);
    size_t position = 0;
    while (position < count_ && rows_[position].id != track.id) ++position;
    if (position == count_) {
      if (count_ == maxSources) return false;
      ++count_;
    }
    Source &row = rows_[position];
    row.id = track.id;
    row.seen = now;
    row.ttl = track.remainingMs;
    row.lastReport = now - (staleMs - track.remainingMs);
    memcpy(row.label, track.label, sizeof(row.label));
    return streaming_ && send && send(track);
  }

  void scroll(int direction) {
    if (direction < 0 && scroll_ > 0) --scroll_;
    if (direction > 0 && scroll_ + 1 < count_) ++scroll_;
  }
  bool streaming() const { return streaming_; }
  void setStreaming(bool enabled) { streaming_ = enabled; }
  size_t count() const { return count_; }
  size_t freshCount(uint32_t now) const {
    size_t total = 0;
    for (size_t i = 0; i < count_; ++i)
      if (uint32_t(now - rows_[i].seen) < rows_[i].ttl) ++total;
    return total;
  }
  uint32_t ageMs(size_t visibleRow, uint32_t now) const {
    return visibleRow < count_ - scroll_ ? now - rows_[scroll_ + visibleRow].lastReport : 0;
  }
  const char *label(size_t visibleRow) const {
    return visibleRow < count_ - scroll_ ? rows_[scroll_ + visibleRow].label : "";
  }

 private:
  struct Source {
    uint32_t id;
    uint32_t seen;
    uint32_t lastReport;
    uint16_t ttl;
    char label[25];
  };

  Source rows_[maxSources]{};
  size_t count_ = 0;
  size_t scroll_ = 0;
  bool streaming_ = false;
};

}
