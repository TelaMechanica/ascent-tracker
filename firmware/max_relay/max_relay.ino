#include <Arduino.h>
#include <WiFi.h>
#include <esp_now.h>
#include <esp_wifi.h>
#include <MatcWire.h>

// Reference sender on a standalone S3. Native USB CDC is the bench input.
// The production MAX panel must call forwardTrack from its existing UART handling.
constexpr uint8_t crowPanelMac[6] = {0, 0, 0, 0, 0, 0};
bool ready = false;

bool forwardTrack(const matc::Track &track) {
  return ready && matc::valid(track) &&
         esp_now_send(crowPanelMac, reinterpret_cast<const uint8_t *>(&track),
                      sizeof(track)) == ESP_OK;
}

void setup() {
  Serial.begin(matc::uartBaud);
  WiFi.mode(WIFI_STA);
  const uint8_t empty[6]{};
  if (!memcmp(crowPanelMac, empty, 6)) return;
  if (esp_wifi_set_channel(matc::channel, WIFI_SECOND_CHAN_NONE) != ESP_OK ||
      esp_now_init() != ESP_OK) return;
  esp_now_peer_info_t peer{};
  memcpy(peer.peer_addr, crowPanelMac, 6);
  peer.channel = matc::channel;
  peer.ifidx = WIFI_IF_STA;
  ready = esp_now_add_peer(&peer) == ESP_OK;
}

void loop() {
  static char line[2 * sizeof(matc::Track)];
  static size_t used = 0;
  static bool overflow = false;
  while (Serial.available()) {
    const char ch = Serial.read();
    if (ch != '\n') {
      if (used < sizeof(line)) line[used++] = ch;
      else overflow = true;
      continue;
    }
    if (!overflow && used == sizeof(line)) {
      matc::Track track{};
      auto *bytes = reinterpret_cast<uint8_t *>(&track);
      bool valid = true;
      for (size_t i = 0; i < sizeof(track); ++i) {
        auto nibble = [](char c) -> int {
          if (c >= '0' && c <= '9') return c - '0';
          if (c >= 'a' && c <= 'f') return c - 'a' + 10;
          return -1;
        };
        int high = nibble(line[2 * i]), low = nibble(line[2 * i + 1]);
        if (high < 0 || low < 0) {
          valid = false;
          break;
        }
        bytes[i] = (high << 4) | low;
      }
      if (valid && forwardTrack(track)) delay(3);
    }
    used = 0;
    overflow = false;
  }
}
