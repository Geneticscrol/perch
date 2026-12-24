#pragma once

// PERCH — passive-by-default 802.11 management census for Vicharak ShrikeFi.
// Opt-in transmit path (PERCH_TX_ENABLE) is disabled (0) by default and
// boots disarmed even when compiled in.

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

// 0 = hop 1..PERCH_CHANNELS. 1..13 = park on that channel.
#ifndef PERCH_LOCK_CHANNEL
#define PERCH_LOCK_CHANNEL     0
#endif

#ifndef PERCH_LED_PIN
#define PERCH_LED_PIN          21
#endif

// Pulse a header GPIO for the FPGA activity stretcher.
// GPIO14 is not the config SPI bus (that is GPIO8-13). Wire it to an FPGA input.
#ifndef PERCH_FPGA_STROBE
#define PERCH_FPGA_STROBE      1
#endif

#ifndef PERCH_FPGA_STROBE_PIN
#define PERCH_FPGA_STROBE_PIN  14
#endif

// Directed probe SSIDs are counted, not stored, unless this is 1.
#ifndef PERCH_LOG_PROBES
#define PERCH_LOG_PROBES       0
#endif

// Append census lines to LittleFS /census.log. Off by default: no residue.
#ifndef PERCH_LOG_TO_FS
#define PERCH_LOG_TO_FS        0
#endif

#ifndef PERCH_LOG_MAX_BYTES
#define PERCH_LOG_MAX_BYTES    65536
#endif

// Dual-gated opt-in TX (disabled by default; boots disarmed when enabled).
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
