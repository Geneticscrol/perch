/*
 * PERCH — 802.11 management census for Vicharak ShrikeFi (ESP32-S3).
 * Open this folder in Arduino IDE or build via PlatformIO / arduino-cli.
 * Settings in config.h.
 *
 * Passive by default (PERCH_TX_ENABLE == 0). Opt-in TX (PERCH_TX_ENABLE == 1)
 * boots disarmed and requires explicit serial/button arming before calling
 * esp_wifi_80211_tx() for benign Test Beacon or Probe Request frames only.
 */

#include <WiFi.h>
#include "esp_wifi.h"
#include "esp_timer.h"
#include "esp_random.h"
#include "esp_err.h"
#include "freertos/queue.h"
#include "mbedtls/sha256.h"
#include "config.h"

#if PERCH_LOG_TO_FS
#include <LittleFS.h>
#endif

struct PerchEvt {
  uint8_t subtype;
  int8_t rssi;
  uint8_t channel;
  uint8_t addr2[6];
  uint8_t addr3[6];
  uint8_t ssidLen;
  uint8_t hidden;
  uint8_t ht;
  uint8_t sawSsid;
  char ssid[33];
};

struct Sta {
  char hash[9];
  int8_t rssi;
  uint8_t ch;
  uint32_t lastMs;
  bool used;
};

struct SsidRow {
  char ssid[33];
  char bss[9];
  uint8_t ch;
  int8_t rssi;
  bool hidden;
  bool ht;
  uint32_t lastMs;
  bool used;
};

static constexpr uint32_t PERCH_SSID_TTL_MS = (uint32_t)PERCH_SSID_TTL_S * 1000UL;

static QueueHandle_t rxQueue = nullptr;
static uint8_t salt[16];
static uint8_t channel = 1;
static Sta stas[PERCH_MAX_STATIONS];
static SsidRow ssids[PERCH_MAX_SSIDS];
static uint32_t beacons = 0;
static uint32_t probes = 0;
static uint32_t otherMgmt = 0;
static uint32_t dwellFrames = 0;
static uint16_t chCounts[PERCH_CHANNELS];
static uint32_t windowStart = 0;
static uint32_t nextHop = 0;
static uint32_t nextReport = 0;

static bool ledOn = false;
static uint32_t ledOffAtMs = 0;
static uint32_t ledCooldownUntilMs = 0;

#if PERCH_FPGA_STROBE
static bool fpgaStrobeEnabled = true;
static bool fpgaPulseActive = false;
static int64_t fpgaPulseOffUs = 0;
static int64_t fpgaCooldownUntilUs = 0;
#else
static bool fpgaStrobeEnabled = false;
#endif

#if PERCH_LOG_TO_FS
static bool fsReady = false;
#endif

#if PERCH_TX_ENABLE
enum TxKind : uint8_t {
  TX_KIND_PROBE_REQ = 0,
  TX_KIND_BEACON_TEST = 1
};

static uint8_t txMac[6];
static uint8_t staMac[6];
static bool txMacReady = false;
static bool txArmed = false;
static uint32_t txDisarmAtMs = 0;
static uint32_t txFrames = 0;
static uint16_t txBurstRem = 0;
static uint16_t txBurstTotal = 0;
static uint16_t txBurstSent = 0;
static uint8_t txBurstCh = 1;
static TxKind txBurstKind = TX_KIND_PROBE_REQ;
static char txBurstSsid[33] = PERCH_TX_SSID;
static uint32_t nextTxMs = 0;
#if PERCH_TX_BUTTON
static int btnLastRaw = HIGH;
static int btnStable = HIGH;
static uint32_t btnChangedMs = 0;
#endif
#endif

static uint64_t uptimeSeconds() {
  int64_t us = esp_timer_get_time();
  return us > 0 ? (uint64_t)(us / 1000000LL) : 0ULL;
}

static void jsonEscape(const char *in, char *out, size_t outSize) {
  if (!out || outSize == 0) return;
  if (!in) {
    out[0] = '\0';
    return;
  }
  size_t j = 0;
  for (size_t i = 0; in[i] != '\0'; i++) {
    unsigned char c = (unsigned char)in[i];
    const char *esc = nullptr;
    switch (c) {
      case '"':  esc = "\\\""; break;
      case '\\': esc = "\\\\"; break;
      case '\b': esc = "\\b"; break;
      case '\f': esc = "\\f"; break;
      case '\n': esc = "\\n"; break;
      case '\r': esc = "\\r"; break;
      case '\t': esc = "\\t"; break;
      default: break;
    }
    if (esc) {
      if (j + 2 >= outSize) break;
      out[j++] = esc[0];
      out[j++] = esc[1];
    } else if (c < 0x20 || c == 0x7f) {
      if (j + 6 >= outSize) break;
      snprintf(out + j, outSize - j, "\\u%04x", (unsigned int)c);
      j += 6;
    } else {
      if (j + 1 >= outSize) break;
      out[j++] = (char)c;
    }
  }
  out[j] = '\0';
}

#if PERCH_LOG_TO_FS
static void logCensus(const char *line) {
  if (!fsReady || !line) return;
  if (!LittleFS.exists("/census.log")) {
    File created = LittleFS.open("/census.log", "w");
    if (created) created.close();
  }
  File f = LittleFS.open("/census.log", "a");
  if (!f) return;
  if (f.size() > PERCH_LOG_MAX_BYTES) {
    f.close();
    LittleFS.remove("/census.log.1");
    LittleFS.rename("/census.log", "/census.log.1");
    f = LittleFS.open("/census.log", "w");
    if (!f) return;
  }
  f.println(line);
  f.close();
}
#endif

static void emitFault(const char *code, const char *msg) {
  char cEsc[64];
  char mEsc[256];
  jsonEscape(code ? code : "", cEsc, sizeof(cEsc));
  jsonEscape(msg ? msg : "", mEsc, sizeof(mEsc));
  Serial.printf("{\"t\":\"fault\",\"schema\":%d,\"uptime_s\":%llu,\"code\":\"%s\",\"msg\":\"%s\"}\n",
                PERCH_SCHEMA_VERSION, (unsigned long long)uptimeSeconds(), cEsc, mEsc);
#if PERCH_LOG_TO_FS
  if (fsReady) {
    char line[512];
    snprintf(line, sizeof(line),
             "{\"t\":\"fault\",\"schema\":%d,\"uptime_s\":%llu,\"code\":\"%s\",\"msg\":\"%s\"}",
             PERCH_SCHEMA_VERSION, (unsigned long long)uptimeSeconds(), cEsc, mEsc);
    logCensus(line);
  }
#endif
}

static bool setChannelChecked(uint8_t ch) {
  esp_err_t err = esp_wifi_set_channel(ch, WIFI_SECOND_CHAN_NONE);
  if (err != ESP_OK) {
    char msg[64];
    snprintf(msg, sizeof(msg), "ch=%u err=%s", (unsigned int)ch, esp_err_to_name(err));
    emitFault("ch_set", msg);
    return false;
  }
  return true;
}

static void hash8(const uint8_t *addr, char out[9]) {
  uint8_t dig[32];
  mbedtls_sha256_context ctx;
  mbedtls_sha256_init(&ctx);
  mbedtls_sha256_starts(&ctx, 0);
  mbedtls_sha256_update(&ctx, salt, sizeof(salt));
  mbedtls_sha256_update(&ctx, addr, 6);
  mbedtls_sha256_update(&ctx, salt, sizeof(salt));
  mbedtls_sha256_finish(&ctx, dig);
  mbedtls_sha256_free(&ctx);
  snprintf(out, 9, "%02x%02x%02x%02x", dig[0], dig[1], dig[2], dig[3]);
}

static void walkIes(const uint8_t *ies, int iesLen, PerchEvt *ev) {
  int i = 0;
  if (!ies || iesLen <= 0 || !ev) return;
  while (i + 2 <= iesLen) {
    uint8_t id = ies[i];
    uint8_t elen = ies[i + 1];
    if (i + 2 + (int)elen > iesLen) break;
    const uint8_t *v = ies + i + 2;
    if (id == 0 && !ev->sawSsid) {
      if (elen == 0) {
        ev->sawSsid = 1;
        ev->hidden = 1;
        ev->ssidLen = 0;
        ev->ssid[0] = '\0';
      } else if (elen <= 32) {
        ev->sawSsid = 1;
        bool allZero = true;
        for (uint8_t k = 0; k < elen; k++) {
          if (v[k] != 0) {
            allZero = false;
            break;
          }
        }
        if (allZero) {
          ev->hidden = 1;
          ev->ssidLen = 0;
          ev->ssid[0] = '\0';
        } else {
          ev->hidden = 0;
          ev->ssidLen = elen;
          for (uint8_t k = 0; k < elen; k++) {
            char c = (char)v[k];
            ev->ssid[k] = (c >= 32 && c < 127) ? c : '?';
          }
          ev->ssid[elen] = '\0';
        }
      }
    } else if (id == 3 && elen == 1 && v[0] >= 1 && v[0] <= PERCH_CHANNELS) {
      ev->channel = v[0];
    } else if (id == 45) {
      ev->ht = 1;
    }
    i += 2 + (int)elen;
  }
}

static void promiscCb(void *buf, wifi_promiscuous_pkt_type_t type) {
  if (type != WIFI_PKT_MGMT || !buf || !rxQueue) return;
  const wifi_promiscuous_pkt_t *pp = (const wifi_promiscuous_pkt_t *)buf;
  if (pp->rx_ctrl.rx_state != 0) return;
  int len = (int)pp->rx_ctrl.sig_len - 4;
  if (len < 24 || len > 1500) return;
  const uint8_t *f = pp->payload;
  uint16_t fc = (uint16_t)f[0] | ((uint16_t)f[1] << 8);
  if ((fc & 0x000f) != 0) return; // require protocol version 0 & mgmt type 0
#if PERCH_TX_ENABLE
  if (txMacReady && (memcmp(f + 10, txMac, 6) == 0 || memcmp(f + 10, staMac, 6) == 0)) {
    return;
  }
#endif
  uint8_t rxCh = (uint8_t)pp->rx_ctrl.channel;
  uint8_t subtype = (fc >> 4) & 0x0f;
  PerchEvt ev = {};
  ev.subtype = subtype;
  ev.rssi = pp->rx_ctrl.rssi;
  ev.channel = (rxCh >= 1 && rxCh <= PERCH_CHANNELS) ? rxCh : 0;
  if (subtype == 8 || subtype == 4 || subtype == 5) {
    memcpy(ev.addr2, f + 10, 6);
    memcpy(ev.addr3, f + 16, 6);
    if (subtype == 8 || subtype == 5) {
      if (len >= 36) {
        walkIes(f + 36, len - 36, &ev);
      }
    } else {
      walkIes(f + 24, len - 24, &ev);
    }
  }
  (void)xQueueSend(rxQueue, &ev, 0);
}

static void noteSta(const uint8_t *addr, int8_t rssi, uint8_t ch, uint32_t nowMs) {
  char h[9];
  hash8(addr, h);
  int freeIx = -1;
  int oldest = -1;
  for (int i = 0; i < PERCH_MAX_STATIONS; i++) {
    if (!stas[i].used) {
      if (freeIx < 0) freeIx = i;
      continue;
    }
    if (strcmp(stas[i].hash, h) == 0) {
      stas[i].rssi = rssi;
      stas[i].ch = ch;
      stas[i].lastMs = nowMs;
      return;
    }
    if ((uint32_t)(nowMs - stas[i].lastMs) > (uint32_t)PERCH_STATION_TTL_MS) {
      stas[i].used = false;
      if (freeIx < 0) freeIx = i;
      continue;
    }
    if (oldest < 0 ||
        (uint32_t)(nowMs - stas[i].lastMs) > (uint32_t)(nowMs - stas[oldest].lastMs)) {
      oldest = i;
    }
  }
  int ix = (freeIx >= 0) ? freeIx : oldest;
  if (ix < 0) return;
  memset(&stas[ix], 0, sizeof(stas[ix]));
  memcpy(stas[ix].hash, h, 9);
  stas[ix].rssi = rssi;
  stas[ix].ch = ch;
  stas[ix].lastMs = nowMs;
  stas[ix].used = true;
}

static void noteSsid(const PerchEvt &ev, uint32_t nowMs) {
  if (!ev.sawSsid) return;
  if (ev.subtype == 8) {
    // beacon with SSID IE
  } else if (ev.subtype == 5) {
    if (!PERCH_LOG_PROBES && ev.ssidLen == 0 && !ev.hidden) return;
  } else if (ev.subtype == 4) {
    if (!PERCH_LOG_PROBES || ev.ssidLen == 0) return;
  } else {
    return;
  }

  static const uint8_t bcastMac[6] = {0xff, 0xff, 0xff, 0xff, 0xff, 0xff};
  const uint8_t *bssSrc =
      (ev.subtype == 4 && memcmp(ev.addr3, bcastMac, 6) == 0) ? ev.addr2 : ev.addr3;
  char bss[9];
  hash8(bssSrc, bss);

  int freeIx = -1;
  int oldest = -1;
  for (int i = 0; i < PERCH_MAX_SSIDS; i++) {
    if (!ssids[i].used) {
      if (freeIx < 0) freeIx = i;
      continue;
    }
    if ((uint32_t)(nowMs - ssids[i].lastMs) > PERCH_SSID_TTL_MS) {
      ssids[i].used = false;
      if (freeIx < 0) freeIx = i;
      continue;
    }
    if (strcmp(ssids[i].bss, bss) == 0 &&
        (ev.subtype != 4 || strcmp(ssids[i].ssid, ev.ssid) == 0)) {
      ssids[i].rssi = ev.rssi;
      ssids[i].ch = ev.channel;
      ssids[i].ht = (ev.ht != 0);
      ssids[i].lastMs = nowMs;
      if (!ev.hidden || ssids[i].hidden) {
        memcpy(ssids[i].ssid, ev.ssid, sizeof(ssids[i].ssid));
        ssids[i].hidden = (ev.hidden != 0);
      }
      return;
    }
    if (oldest < 0 ||
        (uint32_t)(nowMs - ssids[i].lastMs) > (uint32_t)(nowMs - ssids[oldest].lastMs)) {
      oldest = i;
    }
  }

  int ix = (freeIx >= 0) ? freeIx : oldest;
  if (ix < 0) return;
  memset(&ssids[ix], 0, sizeof(ssids[ix]));
  memcpy(ssids[ix].ssid, ev.ssid, sizeof(ssids[ix].ssid));
  memcpy(ssids[ix].bss, bss, 9);
  ssids[ix].ch = ev.channel;
  ssids[ix].rssi = ev.rssi;
  ssids[ix].hidden = (ev.hidden != 0);
  ssids[ix].ht = (ev.ht != 0);
  ssids[ix].lastMs = nowMs;
  ssids[ix].used = true;
}

static int liveStations(uint32_t nowMs) {
  int n = 0;
  for (int i = 0; i < PERCH_MAX_STATIONS; i++) {
    if (!stas[i].used) continue;
    if ((uint32_t)(nowMs - stas[i].lastMs) > (uint32_t)PERCH_STATION_TTL_MS) {
      stas[i].used = false;
      continue;
    }
    n++;
  }
  return n;
}

static void pruneSsids(uint32_t nowMs) {
  for (int i = 0; i < PERCH_MAX_SSIDS; i++) {
    if (!ssids[i].used) continue;
    if ((uint32_t)(nowMs - ssids[i].lastMs) > PERCH_SSID_TTL_MS) {
      ssids[i].used = false;
    }
  }
}

static void emitHello() {
#if PERCH_LOG_TO_FS
  bool logFs = fsReady;
#else
  bool logFs = false;
#endif
  Serial.printf(
      "{\"t\":\"hello\",\"schema\":%d,\"fw\":\"%s\",\"board\":\"shrike-fi\","
      "\"salted\":true,\"channels\":%d,\"dwell_ms\":%d,\"lock_ch\":%d,"
      "\"fpga_strobe\":%s,\"log_to_fs\":%s,\"tx_capable\":%s}\n",
      PERCH_SCHEMA_VERSION, PERCH_FW, PERCH_CHANNELS, PERCH_DWELL_MS,
      PERCH_LOCK_CHANNEL, fpgaStrobeEnabled ? "true" : "false",
      logFs ? "true" : "false", PERCH_TX_ENABLE ? "true" : "false");
}

static void emitCensus(uint32_t nowMs) {
  float dt = (uint32_t)(nowMs - windowStart) / 1000.0f;
  if (dt < 0.2f) dt = 0.2f;
  float rate = (float)(beacons + probes + otherMgmt) / dt;
  int stasLive = liveStations(nowMs);
  pruneSsids(nowMs);
  uint64_t upS = uptimeSeconds();

  Serial.printf(
      "{\"t\":\"census\",\"schema\":%d,\"uptime_s\":%llu,\"ch\":%u,\"dwell_ms\":%d,"
      "\"mgmt_rate\":%.1f,\"beacons\":%lu,\"probes\":%lu,"
      "\"other_mgmt\":%lu,\"stations\":%d,\"ch_counts\":[",
      PERCH_SCHEMA_VERSION, (unsigned long long)upS, (unsigned int)channel,
      PERCH_DWELL_MS, rate, (unsigned long)beacons, (unsigned long)probes,
      (unsigned long)otherMgmt, stasLive);
  for (int i = 0; i < PERCH_CHANNELS; i++) {
    Serial.printf("%s%u", i ? "," : "", (unsigned int)chCounts[i]);
  }
  Serial.print("],\"ssids\":[");
  bool first = true;
  for (int i = 0; i < PERCH_MAX_SSIDS; i++) {
    if (!ssids[i].used) continue;
    char esc[196];
    jsonEscape(ssids[i].ssid, esc, sizeof(esc));
    Serial.printf(
        "%s{\"ssid\":\"%s\",\"ch\":%u,\"rssi\":%d,\"hidden\":%s,\"ht\":%s,\"bss\":\"%s\"}",
        first ? "" : ",", esc, (unsigned int)ssids[i].ch, (int)ssids[i].rssi,
        ssids[i].hidden ? "true" : "false", ssids[i].ht ? "true" : "false",
        ssids[i].bss);
    first = false;
  }
  Serial.print("]");
#if PERCH_TX_ENABLE
  Serial.printf(",\"tx\":{\"enabled\":true,\"armed\":%s,\"frames\":%lu}",
                txArmed ? "true" : "false", (unsigned long)txFrames);
#endif
  Serial.println("}");

#if PERCH_LOG_TO_FS
  if (fsReady) {
    static char fsLine[3584];
    static constexpr size_t TAIL_RESERVE = 96;
    size_t pos = 0;
    int w = snprintf(
        fsLine, sizeof(fsLine),
        "{\"t\":\"census\",\"schema\":%d,\"uptime_s\":%llu,\"ch\":%u,\"dwell_ms\":%d,"
        "\"mgmt_rate\":%.1f,\"beacons\":%lu,\"probes\":%lu,"
        "\"other_mgmt\":%lu,\"stations\":%d,\"ch_counts\":[",
        PERCH_SCHEMA_VERSION, (unsigned long long)upS, (unsigned int)channel,
        PERCH_DWELL_MS, rate, (unsigned long)beacons, (unsigned long)probes,
        (unsigned long)otherMgmt, stasLive);
    if (w > 0 && (size_t)w < sizeof(fsLine)) pos = (size_t)w;
    for (int i = 0; i < PERCH_CHANNELS && pos + TAIL_RESERVE < sizeof(fsLine); i++) {
      w = snprintf(fsLine + pos, sizeof(fsLine) - pos, "%s%u",
                   i ? "," : "", (unsigned int)chCounts[i]);
      if (w > 0 && pos + (size_t)w < sizeof(fsLine)) pos += (size_t)w;
      else break;
    }
    if (pos + TAIL_RESERVE < sizeof(fsLine)) {
      w = snprintf(fsLine + pos, sizeof(fsLine) - pos, "],\"ssids\":[");
      if (w > 0 && pos + (size_t)w < sizeof(fsLine)) pos += (size_t)w;
    }
    bool fsFirst = true;
    for (int i = 0; i < PERCH_MAX_SSIDS; i++) {
      if (!ssids[i].used) continue;
      char esc[196];
      char item[320];
      jsonEscape(ssids[i].ssid, esc, sizeof(esc));
      int iw = snprintf(
          item, sizeof(item),
          "%s{\"ssid\":\"%s\",\"ch\":%u,\"rssi\":%d,\"hidden\":%s,\"ht\":%s,\"bss\":\"%s\"}",
          fsFirst ? "" : ",", esc, (unsigned int)ssids[i].ch, (int)ssids[i].rssi,
          ssids[i].hidden ? "true" : "false", ssids[i].ht ? "true" : "false",
          ssids[i].bss);
      if (iw <= 0 || pos + (size_t)iw + TAIL_RESERVE >= sizeof(fsLine)) break;
      memcpy(fsLine + pos, item, (size_t)iw);
      pos += (size_t)iw;
      fsFirst = false;
    }
#if PERCH_TX_ENABLE
    w = snprintf(fsLine + pos, sizeof(fsLine) - pos,
                 "],\"tx\":{\"enabled\":true,\"armed\":%s,\"frames\":%lu}}",
                 txArmed ? "true" : "false", (unsigned long)txFrames);
#else
    w = snprintf(fsLine + pos, sizeof(fsLine) - pos, "]}");
#endif
    if (w > 0 && pos + (size_t)w < sizeof(fsLine)) {
      logCensus(fsLine);
    }
  }
#endif

  beacons = 0;
  probes = 0;
  otherMgmt = 0;
  windowStart = nowMs;
}

#if PERCH_TX_ENABLE
static void emitTx(uint8_t ch, const char *kind, const char *status, const char *msg) {
  char kEsc[32];
  char sEsc[24];
  char mEsc[128];
  jsonEscape(kind ? kind : "", kEsc, sizeof(kEsc));
  jsonEscape(status ? status : "", sEsc, sizeof(sEsc));
  jsonEscape(msg ? msg : "", mEsc, sizeof(mEsc));
  Serial.printf(
      "{\"t\":\"tx\",\"schema\":%d,\"uptime_s\":%llu,\"ch\":%u,\"kind\":\"%s\","
      "\"status\":\"%s\",\"tx_frames\":%lu,\"msg\":\"%s\"}\n",
      PERCH_SCHEMA_VERSION, (unsigned long long)uptimeSeconds(), (unsigned int)ch,
      kEsc, sEsc, (unsigned long)txFrames, mEsc);
}

static size_t buildProbeReqFrame(uint8_t *buf, size_t maxLen, uint8_t ch, const char *ssid) {
  size_t slen = ssid ? strlen(ssid) : 0;
  if (slen > 32) slen = 32;
  size_t total = 24 + 2 + slen + 10 + 3;
  if (total > maxLen) return 0;
  memset(buf, 0, total);
  buf[0] = 0x40;
  buf[1] = 0x00;
  memset(buf + 4, 0xff, 6);
  memcpy(buf + 10, txMac, 6);
  memset(buf + 16, 0xff, 6);
  size_t p = 24;
  buf[p++] = 0x00;
  buf[p++] = (uint8_t)slen;
  if (slen > 0) {
    memcpy(buf + p, ssid, slen);
    p += slen;
  }
  static const uint8_t rates[10] = {0x01, 0x08, 0x82, 0x84, 0x8b, 0x96, 0x0c, 0x12, 0x18, 0x24};
  memcpy(buf + p, rates, sizeof(rates));
  p += sizeof(rates);
  buf[p++] = 0x03;
  buf[p++] = 0x01;
  buf[p++] = ch;
  return p;
}

static size_t buildBeaconTestFrame(uint8_t *buf, size_t maxLen, uint8_t ch, const char *ssid) {
  size_t slen = ssid ? strlen(ssid) : 0;
  if (slen > 32) slen = 32;
  size_t total = 36 + 2 + slen + 10 + 3;
  if (total > maxLen) return 0;
  memset(buf, 0, total);
  buf[0] = 0x80;
  buf[1] = 0x00;
  memset(buf + 4, 0xff, 6);
  memcpy(buf + 10, txMac, 6);
  memcpy(buf + 16, txMac, 6);
  uint64_t ts = (uint64_t)esp_timer_get_time();
  for (int i = 0; i < 8; i++) {
    buf[24 + i] = (uint8_t)((ts >> (8 * i)) & 0xffU);
  }
  buf[32] = 0x64;
  buf[33] = 0x00;
  buf[34] = 0x21;
  buf[35] = 0x04;
  size_t p = 36;
  buf[p++] = 0x00;
  buf[p++] = (uint8_t)slen;
  if (slen > 0) {
    memcpy(buf + p, ssid, slen);
    p += slen;
  }
  static const uint8_t rates[10] = {0x01, 0x08, 0x82, 0x84, 0x8b, 0x96, 0x0c, 0x12, 0x18, 0x24};
  memcpy(buf + p, rates, sizeof(rates));
  p += sizeof(rates);
  buf[p++] = 0x03;
  buf[p++] = 0x01;
  buf[p++] = ch;
  return p;
}
#endif

#if PERCH_TX_ENABLE || PERCH_FPGA_STROBE
static const char *jsonFindValue(const char *json, const char *key) {
  if (!json || !key) return nullptr;
  size_t klen = strlen(key);
  const char *p = json;
  while (*p != '\0') {
    if (*p == '"') {
      p++;
      const char *start = p;
      bool escaped = false;
      while (*p != '\0') {
        if (escaped) {
          escaped = false;
        } else if (*p == '\\') {
          escaped = true;
        } else if (*p == '"') {
          break;
        }
        p++;
      }
      if (*p != '"') return nullptr;
      size_t tokLen = (size_t)(p - start);
      const char *after = p + 1;
      while (*after == ' ' || *after == '\t') after++;
      if (*after == ':' && tokLen == klen && memcmp(start, key, klen) == 0) {
        after++;
        while (*after == ' ' || *after == '\t') after++;
        return after;
      }
      p++;
    } else {
      p++;
    }
  }
  return nullptr;
}

static bool jsonGetString(const char *json, const char *key, char *out, size_t outSize) {
  if (!out || outSize == 0) return false;
  const char *v = jsonFindValue(json, key);
  if (!v || *v != '"') return false;
  v++;
  size_t j = 0;
  while (*v != '\0' && *v != '"') {
    char c = *v++;
    if (c == '\\') {
      if (*v == '\0') return false;
      char e = *v++;
      switch (e) {
        case '"':  c = '"'; break;
        case '\\': c = '\\'; break;
        case '/':  c = '/'; break;
        case 'b':  c = '\b'; break;
        case 'f':  c = '\f'; break;
        case 'n':  c = '\n'; break;
        case 'r':  c = '\r'; break;
        case 't':  c = '\t'; break;
        default:   c = e; break;
      }
    }
    if (j + 1 < outSize) {
      out[j++] = c;
    }
  }
  if (*v != '"') return false;
  out[j] = '\0';
  return true;
}

#if PERCH_FPGA_STROBE
static bool jsonGetBool(const char *json, const char *key, bool *val) {
  const char *v = jsonFindValue(json, key);
  if (!v) return false;
  if (strncmp(v, "true", 4) == 0) {
    char next = v[4];
    if (next == '\0' || next == ',' || next == '}' || next == ' ' || next == '\t') {
      *val = true;
      return true;
    }
  }
  if (strncmp(v, "false", 5) == 0) {
    char next = v[5];
    if (next == '\0' || next == ',' || next == '}' || next == ' ' || next == '\t') {
      *val = false;
      return true;
    }
  }
  return false;
}
#endif

#if PERCH_TX_ENABLE
static bool jsonGetInt(const char *json, const char *key, long *val) {
  const char *v = jsonFindValue(json, key);
  if (!v) return false;
  char *endp = nullptr;
  long parsed = strtol(v, &endp, 10);
  if (endp == v) return false;
  *val = parsed;
  return true;
}
#endif

static void handleCommand(const char *line, uint32_t nowMs) {
  char cmd[32];
  if (!jsonGetString(line, "cmd", cmd, sizeof(cmd))) {
    emitFault("bad_cmd", "missing cmd");
    return;
  }
#if PERCH_FPGA_STROBE
  if (strcmp(cmd, "fpga") == 0) {
    bool en = false;
    if (!jsonGetBool(line, "enable", &en)) {
      emitFault("bad_cmd", "fpga requires bool enable");
      return;
    }
    fpgaStrobeEnabled = en;
    if (!fpgaStrobeEnabled) {
      fpgaPulseActive = false;
      digitalWrite(PERCH_FPGA_STROBE_PIN, LOW);
    }
    return;
  }
#endif
#if PERCH_TX_ENABLE
  if (strcmp(cmd, "tx_arm") == 0) {
    long ttl = PERCH_TX_DEFAULT_TTL_S;
    (void)jsonGetInt(line, "ttl_s", &ttl);
    if (ttl < 1) ttl = 1;
    if (ttl > PERCH_TX_MAX_TTL_S) ttl = PERCH_TX_MAX_TTL_S;
    txArmed = true;
    txDisarmAtMs = nowMs + (uint32_t)ttl * 1000UL;
    char msg[32];
    snprintf(msg, sizeof(msg), "ttl=%lds", ttl);
    emitTx(channel, "arm", "armed", msg);
    return;
  }
  if (strcmp(cmd, "tx_disarm") == 0) {
    txArmed = false;
    txBurstRem = 0;
    emitTx(channel, "disarm", "disarmed", "manual");
    return;
  }
  if (strcmp(cmd, "tx_send") == 0) {
    char kindStr[24] = "";
    (void)jsonGetString(line, "kind", kindStr, sizeof(kindStr));
    if (!txArmed) {
      emitTx(channel, kindStr[0] ? kindStr : "probe_req", "blocked", "disarmed");
      return;
    }
    TxKind k;
    if (strcmp(kindStr, "probe_req") == 0) {
      k = TX_KIND_PROBE_REQ;
    } else if (strcmp(kindStr, "beacon_test") == 0) {
      k = TX_KIND_BEACON_TEST;
    } else {
      emitTx(channel, kindStr[0] ? kindStr : "unknown", "blocked", "invalid_kind");
      return;
    }
    long chVal = channel;
    if (jsonGetInt(line, "ch", &chVal)) {
      if (chVal < 1 || chVal > PERCH_CHANNELS) {
        emitTx(channel, kindStr, "blocked", "invalid_ch");
        return;
      }
    }
    long countVal = 1;
    (void)jsonGetInt(line, "count", &countVal);
    if (countVal < 1) countVal = 1;
    if (countVal > PERCH_TX_MAX_BURST) countVal = PERCH_TX_MAX_BURST;

    char ssidVal[33] = PERCH_TX_SSID;
    (void)jsonGetString(line, "ssid", ssidVal, sizeof(ssidVal));

    txBurstKind = k;
    txBurstCh = (uint8_t)chVal;
    txBurstRem = (uint16_t)countVal;
    txBurstTotal = (uint16_t)countVal;
    txBurstSent = 0;
    memcpy(txBurstSsid, ssidVal, sizeof(txBurstSsid));
    txBurstSsid[32] = '\0';
    nextTxMs = nowMs;
    return;
  }
#else
  (void)nowMs;
#endif
  emitFault("bad_cmd", cmd);
}

static void processSerialCommands(uint32_t nowMs) {
  static char cmdBuf[256];
  static size_t cmdLen = 0;
  static bool cmdOverflow = false;

  while (Serial.available() > 0) {
    int r = Serial.read();
    if (r < 0) break;
    char c = (char)r;
    if (c == '\n' || c == '\r') {
      if (cmdOverflow) {
        cmdOverflow = false;
        cmdLen = 0;
        emitFault("cmd_overflow", "line > 255 bytes");
      } else if (cmdLen > 0) {
        cmdBuf[cmdLen] = '\0';
        cmdLen = 0;
        handleCommand(cmdBuf, nowMs);
      }
    } else if (!cmdOverflow) {
      if (cmdLen + 1 < sizeof(cmdBuf)) {
        cmdBuf[cmdLen++] = c;
      } else {
        cmdOverflow = true;
      }
    }
  }
}
#endif

void setup() {
  Serial.begin(115200);
  delay(200);
  pinMode(PERCH_LED_PIN, OUTPUT);
  digitalWrite(PERCH_LED_PIN, LOW);
#if PERCH_FPGA_STROBE
  pinMode(PERCH_FPGA_STROBE_PIN, OUTPUT);
  digitalWrite(PERCH_FPGA_STROBE_PIN, LOW);
#endif
#if PERCH_TX_ENABLE && PERCH_TX_BUTTON
  pinMode(PERCH_TX_BUTTON_PIN, INPUT_PULLUP);
#endif
#if PERCH_LOG_TO_FS
  fsReady = LittleFS.begin(true);
  if (!fsReady) {
    emitFault("littlefs_mount", "LittleFS.begin(true) failed");
  }
#endif

  rxQueue = xQueueCreate(PERCH_QUEUE_LEN, sizeof(PerchEvt));
  if (!rxQueue) {
    emitFault("queue_alloc", "xQueueCreate failed");
  }

  WiFi.persistent(false);
  WiFi.setAutoReconnect(false);
  if (!WiFi.mode(WIFI_STA)) {
    emitFault("wifi_mode", "WiFi.mode(WIFI_STA) failed");
  }
  WiFi.disconnect(false, false);
  delay(100);

  // Draw hardware RNG strictly after WiFi.mode(WIFI_STA) enables RF entropy.
  esp_fill_random(salt, sizeof(salt));
#if PERCH_TX_ENABLE
  esp_fill_random(txMac, sizeof(txMac));
  txMac[0] = (txMac[0] & 0xFE) | 0x02; // locally administered unicast
  if (esp_wifi_get_mac(WIFI_IF_STA, staMac) != ESP_OK) {
    memset(staMac, 0, sizeof(staMac));
  }
  txMacReady = true;
#endif

  esp_wifi_set_ps(WIFI_PS_NONE);
  esp_wifi_set_protocol(WIFI_IF_STA, WIFI_PROTOCOL_11B | WIFI_PROTOCOL_11G | WIFI_PROTOCOL_11N);

  wifi_country_t country = {};
  country.cc[0] = PERCH_COUNTRY_CODE[0];
  country.cc[1] = PERCH_COUNTRY_CODE[1];
  country.cc[2] = PERCH_COUNTRY_CODE[2] ? PERCH_COUNTRY_CODE[2] : ' ';
  country.schan = 1;
  country.nchan = PERCH_CHANNELS;
  country.policy = WIFI_COUNTRY_POLICY_MANUAL;
  esp_err_t cerr = esp_wifi_set_country(&country);
  if (cerr != ESP_OK) {
    emitFault("country_set", esp_err_to_name(cerr));
  }

  wifi_promiscuous_filter_t filt = {};
  filt.filter_mask = WIFI_PROMIS_FILTER_MASK_MGMT;
  esp_wifi_set_promiscuous_filter(&filt);
  esp_wifi_set_promiscuous_rx_cb(&promiscCb);
  esp_wifi_set_promiscuous(true);

  channel = (PERCH_LOCK_CHANNEL >= 1 && PERCH_LOCK_CHANNEL <= PERCH_CHANNELS)
                ? (uint8_t)PERCH_LOCK_CHANNEL
                : 1;
  (void)setChannelChecked(channel);

  uint32_t nowMs = millis();
  windowStart = nowMs;
  nextHop = nowMs + PERCH_DWELL_MS;
  nextReport = nowMs + PERCH_REPORT_MS;
  ledCooldownUntilMs = nowMs;
  emitHello();
}

void loop() {
  uint32_t nowMs = millis();
  int64_t nowUs = esp_timer_get_time();

#if PERCH_TX_ENABLE || PERCH_FPGA_STROBE
  processSerialCommands(nowMs);
#endif

  if (rxQueue) {
    PerchEvt ev;
    int drained = 0;
    while (drained < PERCH_QUEUE_LEN && xQueueReceive(rxQueue, &ev, 0) == pdTRUE) {
      drained++;
      if (ev.channel == 0) {
        ev.channel = channel;
      }
      dwellFrames++;

      if (!ledOn && (int32_t)(nowMs - ledCooldownUntilMs) >= 0) {
        digitalWrite(PERCH_LED_PIN, HIGH);
        ledOn = true;
        ledOffAtMs = nowMs + 30;
        ledCooldownUntilMs = nowMs + 100;
      }
#if PERCH_FPGA_STROBE
      if (fpgaStrobeEnabled && !fpgaPulseActive && (nowUs - fpgaCooldownUntilUs) >= 0) {
        digitalWrite(PERCH_FPGA_STROBE_PIN, HIGH);
        fpgaPulseActive = true;
        fpgaPulseOffUs = nowUs + 150;
        fpgaCooldownUntilUs = nowUs + 500;
      }
#endif

      if (ev.subtype == 8) {
        beacons++;
        noteSta(ev.addr2, ev.rssi, ev.channel, nowMs);
        if (ev.sawSsid) {
          noteSsid(ev, nowMs);
        }
      } else if (ev.subtype == 4 || ev.subtype == 5) {
        probes++;
        noteSta(ev.addr2, ev.rssi, ev.channel, nowMs);
        if (ev.sawSsid) {
          noteSsid(ev, nowMs);
        }
      } else {
        otherMgmt++;
      }
    }
  }

  if (ledOn && (int32_t)(nowMs - ledOffAtMs) >= 0) {
    digitalWrite(PERCH_LED_PIN, LOW);
    ledOn = false;
  }
#if PERCH_FPGA_STROBE
  if (fpgaPulseActive && (nowUs - fpgaPulseOffUs) >= 0) {
    digitalWrite(PERCH_FPGA_STROBE_PIN, LOW);
    fpgaPulseActive = false;
  }
#else
  (void)nowUs;
#endif

  if ((int32_t)(nowMs - nextHop) >= 0) {
    if (channel >= 1 && channel <= PERCH_CHANNELS) {
      chCounts[channel - 1] = dwellFrames > 65535 ? 65535 : (uint16_t)dwellFrames;
    }
    dwellFrames = 0;
    if (PERCH_LOCK_CHANNEL == 0) {
      uint8_t nextCh = (uint8_t)((channel % PERCH_CHANNELS) + 1);
      if (setChannelChecked(nextCh)) {
        channel = nextCh;
      }
    }
    nextHop = nowMs + PERCH_DWELL_MS;
  }

#if PERCH_TX_ENABLE
#if PERCH_TX_BUTTON
  int rawBtn = digitalRead(PERCH_TX_BUTTON_PIN);
  if (rawBtn != btnLastRaw) {
    btnLastRaw = rawBtn;
    btnChangedMs = nowMs;
  } else if ((uint32_t)(nowMs - btnChangedMs) >= 50 && rawBtn != btnStable) {
    btnStable = rawBtn;
    if (btnStable == LOW) {
      if (!txArmed) {
        txArmed = true;
        txDisarmAtMs = nowMs + (uint32_t)PERCH_TX_DEFAULT_TTL_S * 1000UL;
        emitTx(channel, "arm", "armed", "button");
        txBurstKind = TX_KIND_PROBE_REQ;
        txBurstCh = channel;
        txBurstRem = 3;
        txBurstTotal = 3;
        txBurstSent = 0;
        snprintf(txBurstSsid, sizeof(txBurstSsid), "%s", PERCH_TX_SSID);
        nextTxMs = nowMs;
      } else {
        txArmed = false;
        txBurstRem = 0;
        emitTx(channel, "disarm", "disarmed", "button");
      }
    }
  }
#endif

  if (txArmed && (int32_t)(nowMs - txDisarmAtMs) >= 0) {
    txArmed = false;
    txBurstRem = 0;
    emitTx(channel, "disarm", "disarmed", "ttl_expired");
  }

  if (txArmed && txBurstRem > 0 && (int32_t)(nowMs - nextTxMs) >= 0) {
    uint8_t frame[128];
    size_t flen = 0;
    const char *kindName = (txBurstKind == TX_KIND_BEACON_TEST) ? "beacon_test" : "probe_req";
    if (txBurstKind == TX_KIND_BEACON_TEST) {
      flen = buildBeaconTestFrame(frame, sizeof(frame), txBurstCh, txBurstSsid);
    } else {
      flen = buildProbeReqFrame(frame, sizeof(frame), txBurstCh, txBurstSsid);
    }
    bool switched = false;
    bool chOk = true;
    if (txBurstCh != channel) {
      chOk = setChannelChecked(txBurstCh);
      switched = chOk;
    }
    esp_err_t txErr = chOk ? esp_wifi_80211_tx(WIFI_IF_STA, frame, (int)flen, true) : ESP_FAIL;
    if (switched) {
      (void)setChannelChecked(channel);
    }
    txBurstRem--;
    txBurstSent++;
    nextTxMs = nowMs + (1000UL / PERCH_TX_MAX_RATE_HZ);
    if (txErr == ESP_OK) {
      txFrames++;
      char msg[32];
      snprintf(msg, sizeof(msg), "burst %u/%u",
               (unsigned int)txBurstSent, (unsigned int)txBurstTotal);
      emitTx(txBurstCh, kindName, "ok", msg);
    } else {
      txBurstRem = 0;
      emitTx(txBurstCh, kindName, "error", esp_err_to_name(txErr));
    }
  }
#endif

  if ((int32_t)(nowMs - nextReport) >= 0) {
    emitCensus(nowMs);
    nextReport = nowMs + PERCH_REPORT_MS;
  }
}
