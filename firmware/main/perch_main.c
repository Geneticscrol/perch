/*
 * PERCH — 802.11 management census for Vicharak Shrike-fi (ESP-IDF).
 *
 * Passive by default (PERCH_TX_ENABLE == 0). Opt-in TX (PERCH_TX_ENABLE == 1)
 * boots disarmed and requires explicit serial/button arming before calling
 * esp_wifi_80211_tx() for benign Test Beacon or Probe Request frames only.
 */

#include <stdio.h>
#include <stdlib.h>
#include <stdbool.h>
#include <stdarg.h>
#include <string.h>
#include <inttypes.h>
#include <fcntl.h>
#include <unistd.h>
#include <errno.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"

#include "esp_err.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_random.h"
#include "esp_rom_sys.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "nvs_flash.h"
#include "driver/gpio.h"

#include "mbedtls/sha256.h"

#define PERCH_FW               "perch-0.3"
#define PERCH_SCHEMA_VERSION   1

#ifndef PERCH_COUNTRY_CODE
#define PERCH_COUNTRY_CODE     "IN"
#endif

#ifndef PERCH_DWELL_MS
#define PERCH_DWELL_MS         300
#endif

#ifndef PERCH_REPORT_MS
#define PERCH_REPORT_MS        2000
#endif

#ifndef PERCH_CHANNELS
#define PERCH_CHANNELS         13
#endif

#ifndef PERCH_STATION_TTL_MS
#define PERCH_STATION_TTL_MS   60000
#endif

#ifndef PERCH_SSID_TTL_S
#define PERCH_SSID_TTL_S       180
#endif

#ifndef PERCH_MAX_STATIONS
#define PERCH_MAX_STATIONS     64
#endif

#ifndef PERCH_MAX_SSIDS
#define PERCH_MAX_SSIDS        24
#endif

#ifndef PERCH_QUEUE_LEN
#define PERCH_QUEUE_LEN        64
#endif

#ifndef PERCH_LOCK_CHANNEL
#define PERCH_LOCK_CHANNEL     0
#endif

#ifndef PERCH_LED_PIN
#define PERCH_LED_PIN          21
#endif

#ifndef PERCH_FPGA_STROBE
#define PERCH_FPGA_STROBE      1
#endif

#ifndef PERCH_FPGA_STROBE_PIN
#define PERCH_FPGA_STROBE_PIN  14
#endif

#ifndef PERCH_LOG_PROBES
#define PERCH_LOG_PROBES       0
#endif

#ifndef PERCH_LOG_TO_FS
#define PERCH_LOG_TO_FS        0
#endif

#ifndef PERCH_LOG_MAX_BYTES
#define PERCH_LOG_MAX_BYTES    65536
#endif

#ifndef PERCH_TX_ENABLE
#define PERCH_TX_ENABLE        0
#endif

#ifndef PERCH_TX_BUTTON
#define PERCH_TX_BUTTON        0
#endif

#ifndef PERCH_TX_BUTTON_PIN
#define PERCH_TX_BUTTON_PIN    0
#endif

#ifndef PERCH_TX_MAX_RATE_HZ
#define PERCH_TX_MAX_RATE_HZ   5
#endif

#ifndef PERCH_TX_MAX_BURST
#define PERCH_TX_MAX_BURST     20
#endif

#ifndef PERCH_TX_DEFAULT_TTL_S
#define PERCH_TX_DEFAULT_TTL_S 30
#endif

#ifndef PERCH_TX_MAX_TTL_S
#define PERCH_TX_MAX_TTL_S     120
#endif

#ifndef PERCH_TX_SSID
#define PERCH_TX_SSID          "PERCH-TEST"
#endif

#define PERCH_SSID_TTL_MS      ((int64_t)PERCH_SSID_TTL_S * 1000LL)

typedef struct {
    uint8_t subtype;
    int8_t rssi;
    uint8_t channel;
    uint8_t addr2[6];
    uint8_t addr3[6];
    uint8_t ssid_len;
    uint8_t hidden;
    uint8_t ht;
    uint8_t saw_ssid;
    char ssid[33];
} perch_evt_t;

typedef struct {
    char hash[9];
    int8_t rssi;
    uint8_t channel;
    int64_t last_ms;
    uint8_t used;
} perch_sta_t;

typedef struct {
    char ssid[33];
    char bss[9];
    uint8_t channel;
    int8_t rssi;
    uint8_t hidden;
    uint8_t ht;
    int64_t last_ms;
    uint8_t used;
} perch_ssid_t;

static QueueHandle_t s_q;
static SemaphoreHandle_t s_radio_mtx;
static uint8_t s_salt[16];
static uint8_t s_channel = 1;
static perch_sta_t s_stas[PERCH_MAX_STATIONS];
static perch_ssid_t s_ssids[PERCH_MAX_SSIDS];
static uint32_t s_beacons;
static uint32_t s_probes;
static uint32_t s_other;
static uint32_t s_dwell_frames;
static uint16_t s_ch_counts[PERCH_CHANNELS];
static int64_t s_window_start;
static uint32_t s_led_hold;
static uint32_t s_fpga_strobe_enabled = (PERCH_FPGA_STROBE != 0) ? 1U : 0U;

#if PERCH_TX_ENABLE
typedef enum {
    TX_KIND_PROBE_REQ = 0,
    TX_KIND_BEACON_TEST = 1
} perch_tx_kind_t;

static uint8_t s_tx_mac[6];
static uint8_t s_sta_mac[6];
static uint32_t s_tx_mac_valid;
static bool s_tx_armed;
static int64_t s_tx_arm_deadline_ms;
static uint32_t s_tx_frames;
static uint16_t s_burst_rem;
static uint16_t s_burst_total;
static uint16_t s_burst_sent;
static uint8_t s_burst_ch = 1;
static perch_tx_kind_t s_burst_kind = TX_KIND_PROBE_REQ;
static char s_burst_ssid[33] = PERCH_TX_SSID;
static int64_t s_burst_next_ms;
#if PERCH_TX_BUTTON
static int s_btn_last_raw = 1;
static int s_btn_stable = 1;
static int64_t s_btn_changed_ms;
#endif
#endif

static int64_t now_ms(void)
{
    return esp_timer_get_time() / 1000LL;
}

static long long uptime_s(void)
{
    int64_t us = esp_timer_get_time();
    return us > 0 ? (long long)(us / 1000000LL) : 0LL;
}

static void json_escape(const char *in, char *out, size_t out_len)
{
    if (!out || out_len == 0) {
        return;
    }
    if (!in) {
        out[0] = '\0';
        return;
    }
    size_t j = 0;
    for (size_t i = 0; in[i] != '\0'; i++) {
        unsigned char c = (unsigned char)in[i];
        const char *esc = NULL;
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
            if (j + 2 >= out_len) {
                break;
            }
            out[j++] = esc[0];
            out[j++] = esc[1];
        } else if (c < 0x20 || c == 0x7f) {
            if (j + 6 >= out_len) {
                break;
            }
            snprintf(out + j, out_len - j, "\\u%04x", (unsigned int)c);
            j += 6;
        } else {
            if (j + 1 >= out_len) {
                break;
            }
            out[j++] = (char)c;
        }
    }
    out[j] = '\0';
}

static void emit_fault(const char *code, const char *fmt, ...)
{
    char msg[256];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(msg, sizeof(msg), fmt ? fmt : "", ap);
    va_end(ap);

    char c_esc[64];
    char m_esc[256];
    json_escape(code ? code : "", c_esc, sizeof(c_esc));
    json_escape(msg, m_esc, sizeof(m_esc));
    printf("{\"t\":\"fault\",\"schema\":%d,\"uptime_s\":%lld,\"code\":\"%s\",\"msg\":\"%s\"}\n",
           PERCH_SCHEMA_VERSION, uptime_s(), c_esc, m_esc);
    fflush(stdout);
}

static bool set_channel_checked(uint8_t ch)
{
    if (s_radio_mtx) {
        xSemaphoreTake(s_radio_mtx, portMAX_DELAY);
    }
    esp_err_t err = esp_wifi_set_channel(ch, WIFI_SECOND_CHAN_NONE);
    if (s_radio_mtx) {
        xSemaphoreGive(s_radio_mtx);
    }
    if (err != ESP_OK) {
        emit_fault("ch_set", "ch=%u err=%s", (unsigned int)ch, esp_err_to_name(err));
        return false;
    }
    return true;
}

static void hash8(const uint8_t addr[6], char out[9])
{
    uint8_t dig[32];
    mbedtls_sha256_context ctx;
    mbedtls_sha256_init(&ctx);
    mbedtls_sha256_starts(&ctx, 0);
    mbedtls_sha256_update(&ctx, s_salt, sizeof(s_salt));
    mbedtls_sha256_update(&ctx, addr, 6);
    mbedtls_sha256_update(&ctx, s_salt, sizeof(s_salt));
    mbedtls_sha256_finish(&ctx, dig);
    mbedtls_sha256_free(&ctx);
    snprintf(out, 9, "%02x%02x%02x%02x", dig[0], dig[1], dig[2], dig[3]);
}

static void ie_walk(const uint8_t *ies, int ies_len, perch_evt_t *ev)
{
    int i = 0;
    if (!ies || ies_len <= 0 || !ev) {
        return;
    }
    while (i + 2 <= ies_len) {
        uint8_t id = ies[i];
        uint8_t elen = ies[i + 1];
        if (i + 2 + (int)elen > ies_len) {
            break;
        }
        const uint8_t *v = ies + i + 2;
        if (id == 0 && !ev->saw_ssid) {
            if (elen == 0) {
                ev->saw_ssid = 1;
                ev->hidden = 1;
                ev->ssid_len = 0;
                ev->ssid[0] = '\0';
            } else if (elen <= 32) {
                ev->saw_ssid = 1;
                bool all_zero = true;
                for (uint8_t k = 0; k < elen; k++) {
                    if (v[k] != 0) {
                        all_zero = false;
                        break;
                    }
                }
                if (all_zero) {
                    ev->hidden = 1;
                    ev->ssid_len = 0;
                    ev->ssid[0] = '\0';
                } else {
                    ev->hidden = 0;
                    ev->ssid_len = elen;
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

static void promisc_cb(void *buf, wifi_promiscuous_pkt_type_t type)
{
    if (type != WIFI_PKT_MGMT || !buf || !s_q) {
        return;
    }
    const wifi_promiscuous_pkt_t *pp = (const wifi_promiscuous_pkt_t *)buf;
    if (pp->rx_ctrl.rx_state != 0) {
        return;
    }
    int len = (int)pp->rx_ctrl.sig_len - 4;
    if (len < 24 || len > 1500) {
        return;
    }
    const uint8_t *f = pp->payload;
    uint16_t fc = (uint16_t)f[0] | ((uint16_t)f[1] << 8);
    if ((fc & 0x000f) != 0) {
        return;
    }
#if PERCH_TX_ENABLE
    if (__atomic_load_n(&s_tx_mac_valid, __ATOMIC_ACQUIRE)) {
        if (memcmp(f + 10, s_tx_mac, 6) == 0 || memcmp(f + 10, s_sta_mac, 6) == 0) {
            return;
        }
    }
#endif
    uint8_t rx_ch = (uint8_t)pp->rx_ctrl.channel;
    uint8_t subtype = (fc >> 4) & 0x0f;
    perch_evt_t ev = {0};
    ev.subtype = subtype;
    ev.rssi = pp->rx_ctrl.rssi;
    ev.channel = (rx_ch >= 1 && rx_ch <= PERCH_CHANNELS) ? rx_ch : 0;
    if (subtype == 8 || subtype == 4 || subtype == 5) {
        memcpy(ev.addr2, f + 10, 6);
        memcpy(ev.addr3, f + 16, 6);
        if (subtype == 8 || subtype == 5) {
            if (len >= 36) {
                ie_walk(f + 36, len - 36, &ev);
            }
        } else {
            ie_walk(f + 24, len - 24, &ev);
        }
    }
    (void)xQueueSend(s_q, &ev, 0);
}

static void note_station(const perch_evt_t *ev, int64_t now)
{
    char h[9];
    hash8(ev->addr2, h);
    int free_ix = -1;
    int oldest = -1;
    for (int i = 0; i < PERCH_MAX_STATIONS; i++) {
        if (!s_stas[i].used) {
            if (free_ix < 0) {
                free_ix = i;
            }
            continue;
        }
        if (strcmp(s_stas[i].hash, h) == 0) {
            s_stas[i].rssi = ev->rssi;
            s_stas[i].channel = ev->channel;
            s_stas[i].last_ms = now;
            return;
        }
        if (now - s_stas[i].last_ms > PERCH_STATION_TTL_MS) {
            s_stas[i].used = 0;
            if (free_ix < 0) {
                free_ix = i;
            }
            continue;
        }
        if (oldest < 0 || s_stas[i].last_ms < s_stas[oldest].last_ms) {
            oldest = i;
        }
    }
    int ix = (free_ix >= 0) ? free_ix : oldest;
    if (ix < 0) {
        return;
    }
    memset(&s_stas[ix], 0, sizeof(s_stas[ix]));
    memcpy(s_stas[ix].hash, h, 9);
    s_stas[ix].rssi = ev->rssi;
    s_stas[ix].channel = ev->channel;
    s_stas[ix].last_ms = now;
    s_stas[ix].used = 1;
}

static void note_ssid(const perch_evt_t *ev, int64_t now)
{
    if (!ev->saw_ssid) {
        return;
    }
    if (ev->subtype == 8) {
        /* beacon with SSID IE */
    } else if (ev->subtype == 5) {
        if (!PERCH_LOG_PROBES && ev->ssid_len == 0 && !ev->hidden) {
            return;
        }
    } else if (ev->subtype == 4) {
        if (!PERCH_LOG_PROBES || ev->ssid_len == 0) {
            return;
        }
    } else {
        return;
    }

    static const uint8_t bcast_mac[6] = {0xff, 0xff, 0xff, 0xff, 0xff, 0xff};
    const uint8_t *bss_src =
        (ev->subtype == 4 && memcmp(ev->addr3, bcast_mac, 6) == 0) ? ev->addr2 : ev->addr3;
    char bss[9];
    hash8(bss_src, bss);

    int free_ix = -1;
    int oldest = -1;
    for (int i = 0; i < PERCH_MAX_SSIDS; i++) {
        if (!s_ssids[i].used) {
            if (free_ix < 0) {
                free_ix = i;
            }
            continue;
        }
        if (now - s_ssids[i].last_ms > PERCH_SSID_TTL_MS) {
            s_ssids[i].used = 0;
            if (free_ix < 0) {
                free_ix = i;
            }
            continue;
        }
        if (strcmp(s_ssids[i].bss, bss) == 0 &&
            (ev->subtype != 4 || strcmp(s_ssids[i].ssid, ev->ssid) == 0)) {
            s_ssids[i].rssi = ev->rssi;
            s_ssids[i].channel = ev->channel;
            s_ssids[i].ht = ev->ht;
            s_ssids[i].last_ms = now;
            if (!ev->hidden || s_ssids[i].hidden) {
                memcpy(s_ssids[i].ssid, ev->ssid, sizeof(s_ssids[i].ssid));
                s_ssids[i].hidden = ev->hidden;
            }
            return;
        }
        if (oldest < 0 || s_ssids[i].last_ms < s_ssids[oldest].last_ms) {
            oldest = i;
        }
    }

    int ix = (free_ix >= 0) ? free_ix : oldest;
    if (ix < 0) {
        return;
    }
    memset(&s_ssids[ix], 0, sizeof(s_ssids[ix]));
    memcpy(s_ssids[ix].ssid, ev->ssid, sizeof(s_ssids[ix].ssid));
    memcpy(s_ssids[ix].bss, bss, 9);
    s_ssids[ix].channel = ev->channel;
    s_ssids[ix].rssi = ev->rssi;
    s_ssids[ix].hidden = ev->hidden;
    s_ssids[ix].ht = ev->ht;
    s_ssids[ix].last_ms = now;
    s_ssids[ix].used = 1;
}

static int live_stations(int64_t now)
{
    int n = 0;
    for (int i = 0; i < PERCH_MAX_STATIONS; i++) {
        if (!s_stas[i].used) {
            continue;
        }
        if (now - s_stas[i].last_ms > PERCH_STATION_TTL_MS) {
            s_stas[i].used = 0;
            continue;
        }
        n++;
    }
    return n;
}

static void prune_ssids(int64_t now)
{
    for (int i = 0; i < PERCH_MAX_SSIDS; i++) {
        if (!s_ssids[i].used) {
            continue;
        }
        if (now - s_ssids[i].last_ms > PERCH_SSID_TTL_MS) {
            s_ssids[i].used = 0;
        }
    }
}

static void emit_hello(void)
{
    bool fpga_en = (__atomic_load_n(&s_fpga_strobe_enabled, __ATOMIC_RELAXED) != 0);
    printf("{\"t\":\"hello\",\"schema\":%d,\"fw\":\"%s\",\"board\":\"shrike-fi\","
           "\"salted\":true,\"channels\":%d,\"dwell_ms\":%d,\"lock_ch\":%d,"
           "\"fpga_strobe\":%s,\"log_to_fs\":false,\"tx_capable\":%s}\n",
           PERCH_SCHEMA_VERSION, PERCH_FW, PERCH_CHANNELS, PERCH_DWELL_MS,
           PERCH_LOCK_CHANNEL, fpga_en ? "true" : "false",
           PERCH_TX_ENABLE ? "true" : "false");
    fflush(stdout);
}

static void emit_census(int64_t now)
{
    double dt = (double)(now - s_window_start) / 1000.0;
    if (dt < 0.2) {
        dt = 0.2;
    }
    uint32_t frames = s_beacons + s_probes + s_other;
    double rate = (double)frames / dt;
    int stas = live_stations(now);
    prune_ssids(now);

    uint8_t cur_ch = (uint8_t)__atomic_load_n(&s_channel, __ATOMIC_RELAXED);
    printf("{\"t\":\"census\",\"schema\":%d,\"uptime_s\":%lld,\"ch\":%u,\"dwell_ms\":%d,"
           "\"mgmt_rate\":%.1f,\"beacons\":%" PRIu32 ",\"probes\":%" PRIu32
           ",\"other_mgmt\":%" PRIu32 ",\"stations\":%d,\"ch_counts\":[",
           PERCH_SCHEMA_VERSION, uptime_s(), (unsigned int)cur_ch, PERCH_DWELL_MS,
           rate, s_beacons, s_probes, s_other, stas);
    for (int i = 0; i < PERCH_CHANNELS; i++) {
        printf("%s%u", i ? "," : "", (unsigned int)s_ch_counts[i]);
    }
    printf("],\"ssids\":[");
    int first = 1;
    for (int i = 0; i < PERCH_MAX_SSIDS; i++) {
        if (!s_ssids[i].used) {
            continue;
        }
        char esc[196];
        json_escape(s_ssids[i].ssid, esc, sizeof(esc));
        printf("%s{\"ssid\":\"%s\",\"ch\":%u,\"rssi\":%d,\"hidden\":%s,\"ht\":%s,\"bss\":\"%s\"}",
               first ? "" : ",", esc, (unsigned int)s_ssids[i].channel, (int)s_ssids[i].rssi,
               s_ssids[i].hidden ? "true" : "false",
               s_ssids[i].ht ? "true" : "false", s_ssids[i].bss);
        first = 0;
    }
    printf("]");
#if PERCH_TX_ENABLE
    printf(",\"tx\":{\"enabled\":true,\"armed\":%s,\"frames\":%" PRIu32 "}",
           s_tx_armed ? "true" : "false", s_tx_frames);
#endif
    printf("}\n");
    fflush(stdout);
    s_beacons = 0;
    s_probes = 0;
    s_other = 0;
    s_window_start = now;
}

#if PERCH_TX_ENABLE
static void emit_tx(uint8_t ch, const char *kind, const char *status, const char *msg)
{
    char k_esc[32];
    char s_esc[24];
    char m_esc[128];
    json_escape(kind ? kind : "", k_esc, sizeof(k_esc));
    json_escape(status ? status : "", s_esc, sizeof(s_esc));
    json_escape(msg ? msg : "", m_esc, sizeof(m_esc));
    printf("{\"t\":\"tx\",\"schema\":%d,\"uptime_s\":%lld,\"ch\":%u,\"kind\":\"%s\","
           "\"status\":\"%s\",\"tx_frames\":%" PRIu32 ",\"msg\":\"%s\"}\n",
           PERCH_SCHEMA_VERSION, uptime_s(), (unsigned int)ch,
           k_esc, s_esc, s_tx_frames, m_esc);
    fflush(stdout);
}

static size_t build_probe_req_frame(uint8_t *buf, size_t max_len, uint8_t ch, const char *ssid)
{
    size_t slen = ssid ? strlen(ssid) : 0;
    if (slen > 32) {
        slen = 32;
    }
    size_t total = 24 + 2 + slen + 10 + 3;
    if (total > max_len) {
        return 0;
    }
    memset(buf, 0, total);
    buf[0] = 0x40;
    buf[1] = 0x00;
    memset(buf + 4, 0xff, 6);
    memcpy(buf + 10, s_tx_mac, 6);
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

static size_t build_beacon_test_frame(uint8_t *buf, size_t max_len, uint8_t ch, const char *ssid)
{
    size_t slen = ssid ? strlen(ssid) : 0;
    if (slen > 32) {
        slen = 32;
    }
    size_t total = 36 + 2 + slen + 10 + 3;
    if (total > max_len) {
        return 0;
    }
    memset(buf, 0, total);
    buf[0] = 0x80;
    buf[1] = 0x00;
    memset(buf + 4, 0xff, 6);
    memcpy(buf + 10, s_tx_mac, 6);
    memcpy(buf + 16, s_tx_mac, 6);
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
static const char *json_find_value(const char *json, const char *key)
{
    if (!json || !key) {
        return NULL;
    }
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
            if (*p != '"') {
                return NULL;
            }
            size_t tok_len = (size_t)(p - start);
            const char *after = p + 1;
            while (*after == ' ' || *after == '\t') {
                after++;
            }
            if (*after == ':' && tok_len == klen && memcmp(start, key, klen) == 0) {
                after++;
                while (*after == ' ' || *after == '\t') {
                    after++;
                }
                return after;
            }
            p++;
        } else {
            p++;
        }
    }
    return NULL;
}

static bool json_get_string(const char *json, const char *key, char *out, size_t out_size)
{
    if (!out || out_size == 0) {
        return false;
    }
    const char *v = json_find_value(json, key);
    if (!v || *v != '"') {
        return false;
    }
    v++;
    size_t j = 0;
    while (*v != '\0' && *v != '"') {
        char c = *v++;
        if (c == '\\') {
            if (*v == '\0') {
                return false;
            }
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
        if (j + 1 < out_size) {
            out[j++] = c;
        }
    }
    if (*v != '"') {
        return false;
    }
    out[j] = '\0';
    return true;
}

#if PERCH_FPGA_STROBE
static bool json_get_bool(const char *json, const char *key, bool *val)
{
    const char *v = json_find_value(json, key);
    if (!v) {
        return false;
    }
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
static bool json_get_int(const char *json, const char *key, long *val)
{
    const char *v = json_find_value(json, key);
    if (!v) {
        return false;
    }
    char *endp = NULL;
    long parsed = strtol(v, &endp, 10);
    if (endp == v) {
        return false;
    }
    *val = parsed;
    return true;
}
#endif

static void handle_command(const char *line, int64_t now)
{
    char cmd[32];
    if (!json_get_string(line, "cmd", cmd, sizeof(cmd))) {
        emit_fault("bad_cmd", "missing cmd");
        return;
    }
#if PERCH_FPGA_STROBE
    if (strcmp(cmd, "fpga") == 0) {
        bool en = false;
        if (!json_get_bool(line, "enable", &en)) {
            emit_fault("bad_cmd", "fpga requires bool enable");
            return;
        }
        __atomic_store_n(&s_fpga_strobe_enabled, en ? 1U : 0U, __ATOMIC_RELAXED);
        if (!en) {
            gpio_set_level(PERCH_FPGA_STROBE_PIN, 0);
        }
        return;
    }
#endif
#if PERCH_TX_ENABLE
    uint8_t cur_ch = (uint8_t)__atomic_load_n(&s_channel, __ATOMIC_RELAXED);
    if (strcmp(cmd, "tx_arm") == 0) {
        long ttl = PERCH_TX_DEFAULT_TTL_S;
        (void)json_get_int(line, "ttl_s", &ttl);
        if (ttl < 1) {
            ttl = 1;
        }
        if (ttl > PERCH_TX_MAX_TTL_S) {
            ttl = PERCH_TX_MAX_TTL_S;
        }
        s_tx_armed = true;
        s_tx_arm_deadline_ms = now + (int64_t)ttl * 1000LL;
        char msg[32];
        snprintf(msg, sizeof(msg), "ttl=%lds", ttl);
        emit_tx(cur_ch, "arm", "armed", msg);
        return;
    }
    if (strcmp(cmd, "tx_disarm") == 0) {
        s_tx_armed = false;
        s_burst_rem = 0;
        emit_tx(cur_ch, "disarm", "disarmed", "manual");
        return;
    }
    if (strcmp(cmd, "tx_send") == 0) {
        char kind_str[24] = "";
        (void)json_get_string(line, "kind", kind_str, sizeof(kind_str));
        if (!s_tx_armed) {
            emit_tx(cur_ch, kind_str[0] ? kind_str : "probe_req", "blocked", "disarmed");
            return;
        }
        perch_tx_kind_t k;
        if (strcmp(kind_str, "probe_req") == 0) {
            k = TX_KIND_PROBE_REQ;
        } else if (strcmp(kind_str, "beacon_test") == 0) {
            k = TX_KIND_BEACON_TEST;
        } else {
            emit_tx(cur_ch, kind_str[0] ? kind_str : "unknown", "blocked", "invalid_kind");
            return;
        }
        long ch_val = cur_ch;
        if (json_get_int(line, "ch", &ch_val)) {
            if (ch_val < 1 || ch_val > PERCH_CHANNELS) {
                emit_tx(cur_ch, kind_str, "blocked", "invalid_ch");
                return;
            }
        }
        long count_val = 1;
        (void)json_get_int(line, "count", &count_val);
        if (count_val < 1) {
            count_val = 1;
        }
        if (count_val > PERCH_TX_MAX_BURST) {
            count_val = PERCH_TX_MAX_BURST;
        }
        char ssid_val[33] = PERCH_TX_SSID;
        (void)json_get_string(line, "ssid", ssid_val, sizeof(ssid_val));

        s_burst_kind = k;
        s_burst_ch = (uint8_t)ch_val;
        s_burst_rem = (uint16_t)count_val;
        s_burst_total = (uint16_t)count_val;
        s_burst_sent = 0;
        memcpy(s_burst_ssid, ssid_val, sizeof(s_burst_ssid));
        s_burst_ssid[32] = '\0';
        s_burst_next_ms = now;
        return;
    }
#else
    (void)now;
#endif
    emit_fault("bad_cmd", "%s", cmd);
}

static void poll_serial_commands(int64_t now)
{
    static char cmd_buf[256];
    static size_t cmd_len = 0;
    static bool cmd_overflow = false;

    uint8_t c = 0;
    for (;;) {
        ssize_t r = read(STDIN_FILENO, &c, 1);
        if (r <= 0) {
            break;
        }
        if (c == '\n' || c == '\r') {
            if (cmd_overflow) {
                cmd_overflow = false;
                cmd_len = 0;
                emit_fault("cmd_overflow", "line > 255 bytes");
            } else if (cmd_len > 0) {
                cmd_buf[cmd_len] = '\0';
                cmd_len = 0;
                handle_command(cmd_buf, now);
            }
        } else if (!cmd_overflow) {
            if (cmd_len + 1 < sizeof(cmd_buf)) {
                cmd_buf[cmd_len++] = (char)c;
            } else {
                cmd_overflow = true;
            }
        }
    }
}
#endif

static void fold_task(void *arg)
{
    (void)arg;
#if PERCH_TX_ENABLE || PERCH_FPGA_STROBE
    int flags = fcntl(STDIN_FILENO, F_GETFL, 0);
    if (flags >= 0) {
        (void)fcntl(STDIN_FILENO, F_SETFL, flags | O_NONBLOCK);
    }
#endif
#if PERCH_TX_ENABLE && PERCH_TX_BUTTON
    gpio_config_t btn_io = {
        .pin_bit_mask = (1ULL << PERCH_TX_BUTTON_PIN),
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    gpio_config(&btn_io);
#endif

    perch_evt_t ev;
    int64_t boot_ms = now_ms();
    int64_t next_hop = boot_ms + PERCH_DWELL_MS;
    int64_t next_rep = boot_ms + PERCH_REPORT_MS;
    s_window_start = boot_ms;

    while (1) {
        if (xQueueReceive(s_q, &ev, pdMS_TO_TICKS(20)) == pdTRUE) {
            int drained = 0;
            do {
                int64_t now = now_ms();
                uint8_t cur_ch = (uint8_t)__atomic_load_n(&s_channel, __ATOMIC_RELAXED);
                if (ev.channel == 0) {
                    ev.channel = cur_ch;
                }
                s_dwell_frames++;
                __atomic_store_n(&s_led_hold, 1U, __ATOMIC_RELAXED);
                if (ev.subtype == 8) {
                    s_beacons++;
                    note_station(&ev, now);
                    if (ev.saw_ssid) {
                        note_ssid(&ev, now);
                    }
                } else if (ev.subtype == 4 || ev.subtype == 5) {
                    s_probes++;
                    note_station(&ev, now);
                    if (ev.saw_ssid) {
                        note_ssid(&ev, now);
                    }
                } else {
                    s_other++;
                }
                drained++;
            } while (drained < PERCH_QUEUE_LEN && xQueueReceive(s_q, &ev, 0) == pdTRUE);
        }

        int64_t now = now_ms();
#if PERCH_TX_ENABLE || PERCH_FPGA_STROBE
        poll_serial_commands(now);
#endif

        if (now >= next_hop) {
            uint8_t cur_ch = (uint8_t)__atomic_load_n(&s_channel, __ATOMIC_RELAXED);
            if (cur_ch >= 1 && cur_ch <= PERCH_CHANNELS) {
                s_ch_counts[cur_ch - 1] =
                    s_dwell_frames > 65535 ? 65535 : (uint16_t)s_dwell_frames;
            }
            s_dwell_frames = 0;
            if (PERCH_LOCK_CHANNEL == 0) {
                uint8_t next_ch = (uint8_t)((cur_ch % PERCH_CHANNELS) + 1);
                if (set_channel_checked(next_ch)) {
                    __atomic_store_n(&s_channel, next_ch, __ATOMIC_RELAXED);
                }
            }
            next_hop = now + PERCH_DWELL_MS;
        }

#if PERCH_TX_ENABLE
#if PERCH_TX_BUTTON
        int raw_btn = gpio_get_level(PERCH_TX_BUTTON_PIN);
        if (raw_btn != s_btn_last_raw) {
            s_btn_last_raw = raw_btn;
            s_btn_changed_ms = now;
        } else if (now - s_btn_changed_ms >= 50 && raw_btn != s_btn_stable) {
            s_btn_stable = raw_btn;
            if (s_btn_stable == 0) {
                uint8_t cur_ch = (uint8_t)__atomic_load_n(&s_channel, __ATOMIC_RELAXED);
                if (!s_tx_armed) {
                    s_tx_armed = true;
                    s_tx_arm_deadline_ms = now + (int64_t)PERCH_TX_DEFAULT_TTL_S * 1000LL;
                    emit_tx(cur_ch, "arm", "armed", "button");
                    s_burst_kind = TX_KIND_PROBE_REQ;
                    s_burst_ch = cur_ch;
                    s_burst_rem = 3;
                    s_burst_total = 3;
                    s_burst_sent = 0;
                    snprintf(s_burst_ssid, sizeof(s_burst_ssid), "%s", PERCH_TX_SSID);
                    s_burst_next_ms = now;
                } else {
                    s_tx_armed = false;
                    s_burst_rem = 0;
                    emit_tx(cur_ch, "disarm", "disarmed", "button");
                }
            }
        }
#endif

        if (s_tx_armed && now >= s_tx_arm_deadline_ms) {
            uint8_t cur_ch = (uint8_t)__atomic_load_n(&s_channel, __ATOMIC_RELAXED);
            s_tx_armed = false;
            s_burst_rem = 0;
            emit_tx(cur_ch, "disarm", "disarmed", "ttl_expired");
        }

        if (s_tx_armed && s_burst_rem > 0 && now >= s_burst_next_ms) {
            uint8_t frame[128];
            size_t flen = 0;
            const char *kind_name =
                (s_burst_kind == TX_KIND_BEACON_TEST) ? "beacon_test" : "probe_req";
            if (s_burst_kind == TX_KIND_BEACON_TEST) {
                flen = build_beacon_test_frame(frame, sizeof(frame), s_burst_ch, s_burst_ssid);
            } else {
                flen = build_probe_req_frame(frame, sizeof(frame), s_burst_ch, s_burst_ssid);
            }
            uint8_t cur_ch = (uint8_t)__atomic_load_n(&s_channel, __ATOMIC_RELAXED);
            bool switched = false;
            bool ch_ok = true;
            if (s_burst_ch != cur_ch) {
                ch_ok = set_channel_checked(s_burst_ch);
                switched = ch_ok;
            }
            esp_err_t tx_err = ESP_FAIL;
            if (ch_ok) {
                if (s_radio_mtx) {
                    xSemaphoreTake(s_radio_mtx, portMAX_DELAY);
                }
                tx_err = esp_wifi_80211_tx(WIFI_IF_STA, frame, (int)flen, true);
                if (s_radio_mtx) {
                    xSemaphoreGive(s_radio_mtx);
                }
            }
            if (switched) {
                (void)set_channel_checked(cur_ch);
            }
            s_burst_rem--;
            s_burst_sent++;
            s_burst_next_ms = now + (1000LL / PERCH_TX_MAX_RATE_HZ);
            if (tx_err == ESP_OK) {
                s_tx_frames++;
                char msg[32];
                snprintf(msg, sizeof(msg), "burst %u/%u",
                         (unsigned int)s_burst_sent, (unsigned int)s_burst_total);
                emit_tx(s_burst_ch, kind_name, "ok", msg);
            } else {
                s_burst_rem = 0;
                emit_tx(s_burst_ch, kind_name, "error", esp_err_to_name(tx_err));
            }
        }
#endif

        if (now >= next_rep) {
            emit_census(now);
            next_rep = now + PERCH_REPORT_MS;
        }
    }
}

static void led_task(void *arg)
{
    (void)arg;
    gpio_config_t io = {
        .pin_bit_mask = (1ULL << PERCH_LED_PIN)
#if PERCH_FPGA_STROBE
            | (1ULL << PERCH_FPGA_STROBE_PIN)
#endif
        ,
        .mode = GPIO_MODE_OUTPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    gpio_config(&io);
    gpio_set_level(PERCH_LED_PIN, 0);
#if PERCH_FPGA_STROBE
    gpio_set_level(PERCH_FPGA_STROBE_PIN, 0);
#endif

    while (1) {
        if (__atomic_exchange_n(&s_led_hold, 0U, __ATOMIC_RELAXED) != 0U) {
            gpio_set_level(PERCH_LED_PIN, 1);
#if PERCH_FPGA_STROBE
            if (__atomic_load_n(&s_fpga_strobe_enabled, __ATOMIC_RELAXED) != 0U) {
                gpio_set_level(PERCH_FPGA_STROBE_PIN, 1);
                vTaskDelay(pdMS_TO_TICKS(1)); /* >= 100 us strobe pulse */
                gpio_set_level(PERCH_FPGA_STROBE_PIN, 0);
                vTaskDelay(pdMS_TO_TICKS(24));
            } else {
                vTaskDelay(pdMS_TO_TICKS(25));
            }
#else
            vTaskDelay(pdMS_TO_TICKS(25));
#endif
            gpio_set_level(PERCH_LED_PIN, 0);
            vTaskDelay(pdMS_TO_TICKS(75));
        } else {
            vTaskDelay(pdMS_TO_TICKS(25));
        }
    }
}

static void radio_up(void)
{
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&cfg));
    ESP_ERROR_CHECK(esp_wifi_set_storage(WIFI_STORAGE_RAM));
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_start());

    /* Draw hardware RNG strictly after esp_wifi_start() enables RF entropy. */
    esp_fill_random(s_salt, sizeof(s_salt));
#if PERCH_TX_ENABLE
    esp_fill_random(s_tx_mac, sizeof(s_tx_mac));
    s_tx_mac[0] = (uint8_t)((s_tx_mac[0] & 0xfe) | 0x02);
    if (esp_wifi_get_mac(WIFI_IF_STA, s_sta_mac) != ESP_OK) {
        memset(s_sta_mac, 0, sizeof(s_sta_mac));
    }
    __atomic_store_n(&s_tx_mac_valid, 1U, __ATOMIC_RELEASE);
#endif

    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE));
    ESP_ERROR_CHECK(esp_wifi_set_protocol(WIFI_IF_STA,
        WIFI_PROTOCOL_11B | WIFI_PROTOCOL_11G | WIFI_PROTOCOL_11N));

    wifi_country_t country = {0};
    country.cc[0] = PERCH_COUNTRY_CODE[0];
    country.cc[1] = PERCH_COUNTRY_CODE[1];
    country.cc[2] = PERCH_COUNTRY_CODE[2] ? PERCH_COUNTRY_CODE[2] : ' ';
    country.schan = 1;
    country.nchan = PERCH_CHANNELS;
    country.policy = WIFI_COUNTRY_POLICY_MANUAL;
    esp_err_t cerr = esp_wifi_set_country(&country);
    if (cerr != ESP_OK) {
        emit_fault("country_set", "%s", esp_err_to_name(cerr));
    }

    wifi_promiscuous_filter_t filt = {
        .filter_mask = WIFI_PROMIS_FILTER_MASK_MGMT
    };
    ESP_ERROR_CHECK(esp_wifi_set_promiscuous_filter(&filt));
    ESP_ERROR_CHECK(esp_wifi_set_promiscuous_rx_cb(promisc_cb));
    ESP_ERROR_CHECK(esp_wifi_set_promiscuous(true));

    uint8_t init_ch = (PERCH_LOCK_CHANNEL >= 1 && PERCH_LOCK_CHANNEL <= PERCH_CHANNELS)
                          ? (uint8_t)PERCH_LOCK_CHANNEL
                          : 1;
    __atomic_store_n(&s_channel, init_ch, __ATOMIC_RELAXED);
    (void)set_channel_checked(init_ch);
}

void app_main(void)
{
    esp_log_level_set("*", ESP_LOG_NONE);

    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ESP_ERROR_CHECK(nvs_flash_init());
    }
    s_q = xQueueCreate(PERCH_QUEUE_LEN, sizeof(perch_evt_t));
    if (!s_q) {
        emit_fault("queue_alloc", "xQueueCreate failed");
    }
    s_radio_mtx = xSemaphoreCreateMutex();
    if (!s_radio_mtx) {
        emit_fault("mtx_alloc", "xSemaphoreCreateMutex failed");
    }

    radio_up();
    emit_hello();
    xTaskCreate(fold_task, "perch_fold", 6144, NULL, 5, NULL);
    xTaskCreate(led_task, "perch_led", 2048, NULL, 3, NULL);
}
