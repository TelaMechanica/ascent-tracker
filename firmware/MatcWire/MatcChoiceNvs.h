#pragma once
#include "MatcChoice.h"
#include <nvs.h>

namespace matc {
struct ChoiceNvs {
  const char *key;

  Record read(Choice &choice) {
    nvs_handle_t h;
    esp_err_t err = nvs_open("matc", NVS_READONLY, &h);
    if (err == ESP_ERR_NVS_NOT_FOUND) return Record::Empty;
    if (err != ESP_OK) return Record::Invalid;
    size_t len = sizeof(choice);
    err = nvs_get_blob(h, key, &choice, &len);
    nvs_close(h);
    if (err == ESP_ERR_NVS_NOT_FOUND) return Record::Empty;
    return err == ESP_OK && len == sizeof(choice) ? Record::Data : Record::Invalid;
  }
  bool write(const Choice &choice) {
    nvs_handle_t h;
    if (nvs_open("matc", NVS_READWRITE, &h) != ESP_OK) return false;
    const bool ok = nvs_set_blob(h, key, &choice, sizeof(choice)) == ESP_OK && nvs_commit(h) == ESP_OK;
    nvs_close(h);
    return ok;
  }
  bool erase() {
    nvs_handle_t h;
    if (nvs_open("matc", NVS_READWRITE, &h) != ESP_OK) return false;
    esp_err_t err = nvs_erase_key(h, key);
    const bool ok = err == ESP_ERR_NVS_NOT_FOUND || (err == ESP_OK && nvs_commit(h) == ESP_OK);
    nvs_close(h);
    return ok;
  }
};
}
