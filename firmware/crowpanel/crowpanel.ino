#include <Arduino.h>
#include <WiFi.h>
#include <Preferences.h>
#include <SPI.h>
#include <esp_now.h>
#include <esp_idf_version.h>
#include <esp_wifi.h>
#include <GxEPD2_BW.h>
#include <MatcWire.h>
#include <MatcChoiceNvs.h>

#ifndef MATC_AAT_BAUD
#define MATC_AAT_BAUD 57600
#endif

uint8_t maxMac[6]{};
constexpr int buttons[] = {6, 4, 5, 2, 1}; // up, down, confirm, top Play, bottom Stop
GxEPD2_BW<GxEPD2_213_B74, GxEPD2_213_B74::HEIGHT> display(
    GxEPD2_213_B74(14, 13, 10, 9));
#if ESP_IDF_VERSION_MAJOR >= 5 || ARDUINO_USB_CDC_ON_BOOT
HardwareSerial &aatSerial = Serial0;
#else
HardwareSerial &aatSerial = Serial;
#endif
QueueHandle_t inbox, presenceInbox, screenQueue;
struct SourceRow {
  char name[25];
  char type[5];
  char seen[13];
  bool highlighted;
};
struct Screen {
  char header[33];
  SourceRow rows[3];
  char footer[34];
  bool idle, peerAlive, zeroFresh, dark;
  uint8_t buttonFeedback;
};
struct Received {
  matc::Track track;
  uint32_t at;
};
struct PeerPresence {
  matc::Presence report;
  uint32_t at;
};
PeerPresence peer{};
Received tracks[matc::maxSources + 1]{}; // Keep a stale selection alongside a full live list.
matc::ChoiceMemory<matc::ChoiceNvs> savedPlay(matc::Role::Playback, {"crow-play"});
matc::Playback playback;
uint32_t cursor = 0;
bool choiceSaveFailed = false, rebindPending = false;
uint32_t lastRender = 0, lastControl = 0, sentAt = 0, sentId = 0, lastOutput = 0;
constexpr uint32_t replayIntervalMs = 1000;
constexpr uint32_t feedbackMs = 1600;
enum ButtonFeedback : uint8_t { noFeedback, playFeedback, stopFeedback };
ButtonFeedback buttonFeedback = noFeedback;
uint32_t feedbackAt = 0;
bool radioReady = false, canAcknowledge = false;
bool darkDisplay = true;
Screen rendered{};

void receivePacket(const uint8_t *sender, const uint8_t *data, int size) {
  if (memcmp(sender, maxMac, 6)) return;
  if (size == sizeof(matc::Presence) && presenceInbox) {
    PeerPresence incoming{};
    memcpy(&incoming.report, data, sizeof(incoming.report));
    incoming.at = millis();
    if (matc::valid(incoming.report)) xQueueOverwrite(presenceInbox, &incoming);
    return;
  }
  if (size != sizeof(matc::Track)) return;
  Received item{};
  memcpy(&item.track, data, sizeof(item.track));
  item.at = millis();
  if (matc::valid(item.track)) xQueueSend(inbox, &item, 0);
}

#if ESP_IDF_VERSION_MAJOR >= 5
void receive(const esp_now_recv_info_t *info, const uint8_t *data, int size) {
  receivePacket(info->src_addr, data, size);
}
#else
void receive(const uint8_t *sender, const uint8_t *data, int size) {
  receivePacket(sender, data, size);
}
#endif

bool fresh(const Received &item, uint32_t now) {
  return item.track.id && now - item.at < item.track.remainingMs;
}

uint32_t sourceAge(const Received &item, uint32_t now) {
  return matc::staleMs - item.track.remainingMs + now - item.at;
}

bool visibleSource(const Received &item, uint32_t now) {
  return item.track.id && sourceAge(item, now) < matc::sourceRowMs;
}

const Received *lookup(uint32_t id) {
  if (id) for (const auto &item : tracks) if (item.track.id == id) return &item;
  return nullptr;
}

void ingest(const Received &item) {
  Received *slot = nullptr;
  for (auto &entry : tracks) {
    if (entry.track.id == item.track.id) {
      entry = item;
      return;
    }
    if (!slot && (!playback.source || entry.track.id != playback.source) && !visibleSource(entry, millis())) slot = &entry;
  }
  if (slot) *slot = item;
}

size_t liveSources(const Received *(&sources)[matc::maxSources], uint32_t now) {
  size_t count = 0;
  for (const auto &track : tracks) {
    if (visibleSource(track, now) && count < matc::maxSources) sources[count++] = &track;
  }
  return count;
}

size_t cursorIndex(const Received *const *sources, size_t count) {
  for (size_t i = 0; i < count; ++i) {
    if (sources[i]->track.id == cursor) return i;
  }
  return count;
}

void browse(int direction, uint32_t now) {
  const Received *sources[matc::maxSources];
  const size_t count = liveSources(sources, now);
  if (!count) return;
  size_t index = cursorIndex(sources, count);
  if (index == count) index = direction > 0 ? 0 : count - 1;
  else index = (index + count + direction) % count;
  cursor = sources[index]->track.id;
}

bool pressed(size_t button, uint32_t now) {
  static bool sample[5]{}, stable[5]{};
  static uint32_t changed[5]{};
  bool down = digitalRead(buttons[button]) == LOW;
  if (down != sample[button]) {
    sample[button] = down;
    changed[button] = now;
  }
  if (down == stable[button] || now - changed[button] < 18) return false;
  stable[button] = down;
  return down;
}

void show(uint32_t now) {
  if (now - lastRender < 650) return;
  const Received *sources[matc::maxSources];
  const size_t count = liveSources(sources, now);
  size_t index = cursorIndex(sources, count);
  if (index == count && count) {
    index = 0;
    // Keep the selected or explicitly browsed ID while it is absent.
    if (!cursor) cursor = sources[index]->track.id;
  }

  Screen screen{};
  screen.dark = darkDisplay;
  screen.peerAlive = matc::valid(peer.report) && now - peer.at <= 3500;
  screen.zeroFresh = count == 0;
  if (screen.peerAlive && !peer.report.forwarding) {
    snprintf(screen.header, sizeof(screen.header), "MAX stopped    Sources: %u", unsigned(count));
  } else if (radioReady) snprintf(screen.header, sizeof(screen.header), "MATC+    Sources: %u", unsigned(count));
  else snprintf(screen.header, sizeof(screen.header), "MATC+    Set up radio");

  const size_t start = count >= 3 ? (index + count - 1) % count : 0;
  for (size_t i = 0; i < 3 && i < count; ++i) {
    const auto &item = *sources[(start + i) % count];
    auto &row = screen.rows[i];
    const char *separator = strchr(item.track.label, ' ');
    const size_t prefix = separator ? separator - item.track.label : 0;
    const bool typed = prefix && prefix < sizeof(row.type);
    snprintf(row.type, sizeof(row.type), "%.*s", int(typed ? prefix : 0), item.track.label);
    snprintf(row.name, sizeof(row.name), "%s", typed ? separator + 1 : item.track.label);
    uint32_t age = sourceAge(item, now);
    snprintf(row.seen, sizeof(row.seen), "%lus ago", static_cast<unsigned long>(age / 1000));
    row.highlighted = item.track.id == cursor;
  }
  screen.idle = !count && now - lastControl >= 8000;
  const auto *selected = lookup(playback.source);
  screen.buttonFeedback = buttonFeedback;
  if (choiceSaveFailed || rebindPending) {
    snprintf(screen.footer, sizeof(screen.footer), "%s",
             rebindPending ? "Peer saved. Reset to apply." : "Choice not saved");
  } else if (playback.playing && selected && visibleSource(*selected, now)) {
    snprintf(screen.footer, sizeof(screen.footer), "Active: %.25s", selected->track.label);
  } else if (playback.wanted) {
    snprintf(screen.footer, sizeof(screen.footer), "Waiting for selected source");
  } else {
    snprintf(screen.footer, sizeof(screen.footer), "Stopped");
  }
  bool changed = screen.dark != rendered.dark || screen.idle != rendered.idle || screen.peerAlive != rendered.peerAlive ||
                 screen.zeroFresh != rendered.zeroFresh || screen.buttonFeedback != rendered.buttonFeedback ||
                 strcmp(screen.header, rendered.header) || strcmp(screen.footer, rendered.footer);
  for (size_t i = 0; i < 3; ++i) {
    const auto &row = screen.rows[i];
    const auto &old = rendered.rows[i];
    changed |= row.highlighted != old.highlighted || strcmp(row.name, old.name) ||
               strcmp(row.type, old.type) || strcmp(row.seen, old.seen);
  }
  if (!changed) return;
  rendered = screen;
  lastRender = now;
  if (screenQueue) xQueueOverwrite(screenQueue, &screen);
}

void drawMascot(uint8_t pose, bool peerAlive, uint16_t ink, uint16_t paper) {
  const int x = 61, y = 56;
  // Boots, coat and radio pack.
  display.fillRoundRect(x - 11, y + 23, 9, 7, 2, ink);
  display.fillRoundRect(x + 2, y + 23, 9, 7, 2, ink);
  display.fillRoundRect(x - 15, y + 11, 30, 15, 5, ink);
  display.drawLine(x - 4, y + 15, x, y + 20, paper);
  display.drawLine(x, y + 20, x + 4, y + 15, paper);
  display.fillRoundRect(x + 13, y + 6, 9, 17, 3, ink);
  display.drawLine(x + 19, y + 8, x + 25, y - 18, ink);
  display.fillCircle(x + 25, y - 18, 2, ink);
  // Head, bangs and headset.
  display.fillRoundRect(x - 20, y - 18, 40, 30, 11, ink);
  display.fillRoundRect(x - 15, y - 8, 30, 19, 7, paper);
  display.fillTriangle(x - 16, y - 9, x - 1, y - 13, x - 12, y + 1, ink);
  display.fillTriangle(x - 3, y - 11, x + 15, y - 10, x + 13, y + 1, ink);
  display.fillRoundRect(x + 13, y - 2, 6, 9, 2, ink);
  for (int eye : {-6, 5}) {
    if (pose == 2) display.drawFastHLine(x + eye - 2, y + 2, 4, ink);
    else display.fillRoundRect(x + eye + (pose == 3), y, 3, 5, 1, ink);
  }
  display.drawFastHLine(x - 1, y + 7, 3, ink);
  if (pose == 3) {
    display.fillRoundRect(x + 15, y + 1, 5, 19, 2, ink);
    display.fillCircle(x + 18, y + 1, 4, ink);
    display.drawLine(x + 29, y - 16, x + 33, y - 21, ink);
    display.drawLine(x + 31, y - 13, x + 37, y - 16, ink);
    display.drawLine(x + 32, y - 9, x + 39, y - 9, ink);
  }
  display.setCursor(105, 55);
  display.print("Waiting for Sources");
}

void renderTask(void *) {
  pinMode(7, OUTPUT);
  digitalWrite(7, HIGH);
  SPI.begin(12, -1, 11, 14);
  display.init();
  display.setRotation(3);
  display.setFullWindow();
  Screen screen{};
  Screen incoming{};
  constexpr uint8_t poses[] = {1, 2, 1, 3};
  constexpr uint32_t holdMs[] = {1500, 1300, 1200, 2100};
  size_t frame = 0;
  bool first = true;
  TickType_t wait = portMAX_DELAY;
  for (;;) {
    const bool updated = xQueueReceive(screenQueue, &incoming, wait);
    const bool themeChanged = updated && screen.dark != incoming.dark;
    if (updated) {
      if (screen.idle != incoming.idle) frame = 0;
      screen = incoming;
    } else {
      frame = (frame + 1) % (sizeof(poses) / sizeof(*poses));
    }
    if (first || themeChanged) display.setFullWindow();
    else if (!updated) display.setPartialWindow(32, 24, 192, 72);
    else display.setPartialWindow(0, 0, display.width(), display.height());
    first = false;
    const uint16_t ink = screen.dark ? GxEPD_WHITE : GxEPD_BLACK;
    const uint16_t paper = screen.dark ? GxEPD_BLACK : GxEPD_WHITE;
    display.firstPage();
    do {
      display.fillScreen(paper);
      display.setTextColor(ink);
      display.setCursor(5, 10);
      display.print(screen.header);
      if (screen.idle) {
        drawMascot(poses[frame], screen.peerAlive, ink, paper);
      } else {
        display.drawRect(4, 23, 237, 74, ink);
        display.setCursor(9, 29);
        display.print("SOURCE");
        display.setCursor(128, 29);
        display.print("TYPE");
        display.setCursor(171, 29);
        display.print("LAST SEEN");
        for (int i = 0; i < 3; ++i) {
          const auto &row = screen.rows[i];
          int y = 44 + i * 17;
          if (row.highlighted) display.fillRect(6, y - 3, 233, 15, ink);
          display.setTextColor(row.highlighted ? paper : ink);
          display.setCursor(9, y);
          char name[20];
          snprintf(name, sizeof(name), "%.19s", row.name);
          display.print(name);
          display.setCursor(128, y);
          display.print(row.type);
          display.setCursor(171, y);
          display.print(row.seen);
        }
        if (screen.zeroFresh) {
          display.setTextColor(ink);
          display.setCursor(9, 48);
          display.print("Waiting for Sources");
        }
      }
      display.setTextColor(ink);
      display.setCursor(5, 107);
      display.print(screen.footer);
      display.fillTriangle(224, 6, 224, 18, 236, 12, ink);
      display.fillRect(224, 103, 12, 12, ink);
      if (screen.buttonFeedback != noFeedback) {
        const int outlineY = screen.buttonFeedback == playFeedback ? 2 : 99;
        display.drawRect(220, outlineY, 21, 21, ink);
        display.drawRect(221, outlineY + 1, 19, 19, ink);
      }
    } while (display.nextPage());
    // Start timing after the panel finishes updating so slow refreshes can't skip poses.
    wait = screen.idle ? pdMS_TO_TICKS(holdMs[frame]) : portMAX_DELAY;
  }
}

void reportSavedPeer() {
  nvs_handle_t handle;
  esp_err_t result = nvs_open("matc", NVS_READONLY, &handle);
  uint8_t saved[6]{};
  size_t length = sizeof(saved);
  if (result == ESP_OK) {
    result = nvs_get_blob(handle, "max-mac", saved, &length);
    nvs_close(handle);
  }
  if (result == ESP_ERR_NVS_NOT_FOUND) {
    aatSerial.println("peer none");
  } else if (result != ESP_OK || length != sizeof(saved) || !matc::usablePeer(saved)) {
    aatSerial.println("peer unavailable");
  } else {
    aatSerial.printf("peer %02X:%02X:%02X:%02X:%02X:%02X\r\n",
                     saved[0], saved[1], saved[2], saved[3], saved[4], saved[5]);
  }
}

void configureFromUsb() {
  static char command[24];
  static size_t used = 0;
  static bool overflow = false;
  while (aatSerial.available()) {
    int ch = aatSerial.read();
    if (ch == '\r') continue;
    if (ch != '\n') {
      if (used < sizeof(command) - 1) command[used++] = ch;
      else overflow = true;
      continue;
    }
    command[used] = 0;
    if (!overflow && used == 3 && !strcmp(command, "mac")) {
      aatSerial.println(WiFi.macAddress());
    }
    if (!overflow && used == 5 && !strcmp(command, "peer?")) reportSavedPeer();
    if (!overflow && !playback.playing) {
      if (!strcmp(command, "theme")) {
        aatSerial.println(darkDisplay ? "theme dark" : "theme light");
      } else if (!strcmp(command, "theme dark") || !strcmp(command, "theme light")) {
        const bool dark = !strcmp(command, "theme dark");
        Preferences settings;
        if (settings.begin("matc", false)) {
          const bool saved = settings.putBool("dark-display", dark) != 0;
          settings.end();
          if (saved) {
            darkDisplay = dark;
            aatSerial.println(darkDisplay ? "theme dark" : "theme light");
          }
        }
      }
    }
    if (!overflow && used == 21 && !strncmp(command, "peer ", 5)) {
      aatSerial.println("Use peer followed by the 17-character station MAC");
    }
    if (!overflow && used == 22 && !strncmp(command, "peer ", 5)) {
      unsigned int parts[6]{};
      int end = 0;
      if (sscanf(command + 5, "%2x:%2x:%2x:%2x:%2x:%2x%n",
                 &parts[0], &parts[1], &parts[2], &parts[3], &parts[4], &parts[5], &end) == 6 &&
          end == 17 && !(parts[0] & 1)) {
        uint8_t peer[6];
        for (size_t i = 0; i < 6; ++i) peer[i] = parts[i];
        const uint8_t empty[6]{};
        Preferences settings;
        if (memcmp(peer, empty, 6) && settings.begin("matc", false)) {
          uint8_t previous[6]{};
          const bool same = settings.getBytes("max-mac", previous, sizeof(previous)) == sizeof(previous) &&
                            matc::samePeer(previous, peer);
          bool saved = same;
          if (!same) {
            playback.choose(0, false);
            cursor = 0;
            choiceSaveFailed = !savedPlay.clear();
            saved = !choiceSaveFailed && settings.putBytes("max-mac", peer, sizeof(peer)) == sizeof(peer);
            rebindPending = saved;
          }
          settings.end();
          aatSerial.println(saved ? "Peer saved. Reset to apply." : "Peer write failed.");
        }
      }
    }
    used = 0;
    overflow = false;
  }
}

void setup() {
  aatSerial.begin(MATC_AAT_BAUD);
  for (int pin : buttons) pinMode(pin, INPUT_PULLUP);
  inbox = xQueueCreate(2 * matc::maxSources, sizeof(Received));
  presenceInbox = xQueueCreate(1, sizeof(PeerPresence));
  const bool stationReady = WiFi.mode(WIFI_STA);
  Preferences settings;
  if (settings.begin("matc", true)) {
    settings.getBytes("max-mac", maxMac, sizeof(maxMac));
    darkDisplay = settings.getBool("dark-display", true);
    settings.end();
  }
  choiceSaveFailed = !savedPlay.load(maxMac);
  playback.choose(savedPlay.current.source, savedPlay.current.enabled);
  cursor = playback.source;
  const uint8_t empty[6]{};
  radioReady = stationReady && inbox && presenceInbox &&
               !(maxMac[0] & 1) && memcmp(maxMac, empty, sizeof(maxMac)) &&
               esp_wifi_set_channel(matc::channel, WIFI_SECOND_CHAN_NONE) == ESP_OK &&
               esp_now_init() == ESP_OK && esp_now_register_recv_cb(receive) == ESP_OK;
  if (radioReady) {
    esp_now_peer_info_t peerConfig{};
    memcpy(peerConfig.peer_addr, maxMac, sizeof(maxMac));
    peerConfig.channel = matc::channel;
    peerConfig.ifidx = WIFI_IF_STA;
    canAcknowledge = esp_now_add_peer(&peerConfig) == ESP_OK;
  }
  screenQueue = xQueueCreate(1, sizeof(Screen));
  if (screenQueue) xTaskCreate(renderTask, "e-paper", 4096, nullptr, 1, nullptr);
}

void loop() {
  configureFromUsb();
  Received item;
  if (presenceInbox && xQueueReceive(presenceInbox, &peer, 0) && canAcknowledge) {
    const matc::PresenceAck ack{matc::presenceAckTag, matc::version, peer.report.sequence};
    esp_now_send(maxMac, reinterpret_cast<const uint8_t *>(&ack), sizeof(ack));
  }
  for (size_t i = 0; inbox && i < matc::maxSources && xQueueReceive(inbox, &item, 0); ++i) ingest(item);
  uint32_t now = millis();
  bool control[5];
  for (size_t i = 0; i < 5; ++i) {
    control[i] = pressed(i, now);
    if (control[i]) lastControl = now;
  }
  for (const auto &track : tracks) {
    if (fresh(track, now)) {
      lastControl = now;
      break;
    }
  }
  if (control[0]) browse(-1, now);
  if (control[1]) browse(1, now);
  const auto *highlighted = lookup(cursor);
  if (now - feedbackAt >= feedbackMs) buttonFeedback = noFeedback;
  if (!rebindPending) {
    bool stop = control[4];
    bool select = highlighted && visibleSource(*highlighted, now) &&
                  ((control[2] && cursor != playback.source) || control[3]);
    if (stop || select) {
      uint32_t id = stop ? playback.source : cursor;
      bool play = !stop && control[3];
      choiceSaveFailed = !savedPlay.set(maxMac, id, play);
      playback.choose(id, play && !choiceSaveFailed);
      sentId = 0;
      if (stop || play) {
        buttonFeedback = stop ? stopFeedback : playFeedback;
        feedbackAt = now;
      }
    }
  }
  const auto *selected = lookup(playback.source);
  const bool current = selected && fresh(*selected, now);
  const bool forwarding = radioReady && canAcknowledge && !rebindPending &&
                          matc::valid(peer.report) && peer.report.forwarding && now - peer.at <= 3500;
  if (playback.canOutput(forwarding, selected ? selected->track.id : 0, current,
                         selected && visibleSource(*selected, now))) {
    const bool newTrack = selected->at != sentAt || playback.source != sentId;
    // Repeat only a position this run already delivered while it was fresh.
    const bool repeat = !current && !newTrack && matc::hasMavlinkPosition(selected->track) &&
                        now - lastOutput >= replayIntervalMs;
    if ((current && newTrack) || repeat) {
      aatSerial.write(selected->track.frames, selected->track.length);
      sentAt = selected->at;
      sentId = playback.source;
      lastOutput = now;
    }
  }
  show(now);
  delay(2);
}
