/*
 * ESP32-C5 sensor firmware for the recycled WLAN Pi (NanoPi NEO2).
 *
 * Talks over the USB-Serial/JTAG port (/dev/ttyACM0 on the sensor).
 *
 * At boot it prints   READY|esp32c5-sensor|<version>
 * and waits WAIT_CMD_MS for one command line:
 *
 *   CAPTURE <channel> <snaplen> <filter>
 *       channel : 1-14 (2.4 GHz) or a 5 GHz channel (36-177)
 *       snaplen : bytes kept per frame (64-2346), e.g. 256 for headers only
 *       filter  : any of m (management), c (control), d (data), e.g. "mcd" or "m"
 *     -> prints "PCAP" on its own line, then a binary pcap stream
 *        (LINKTYPE_IEEE802_11_RADIOTAP: flags, channel, antenna signal and noise)
 *        until the board is reset. Errors are reported as "ERR|<reason>".
 *
 * Without a command it scans, like esp32c5/wifi-scan, every SCAN_PERIOD_MS:
 *   APLINE|round|channel|band|rssi|bssid|ssid
 *   SCANDONE|round|total
 *
 * Timestamps in the stream are microseconds since boot: the host rewrites them
 * to wall-clock time. Frames that do not fit in the ring buffer are dropped.
 *
 * Based on the ESP-IDF wifi/scan and network/simple_sniffer examples (CC0).
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/ringbuf.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "nvs_flash.h"
#include "driver/usb_serial_jtag.h"
#include "driver/usb_serial_jtag_vfs.h"

#define FW_VERSION       "1"
#define WAIT_CMD_MS      1500
#define SCAN_LIST_SIZE   40
#define SCAN_PERIOD_MS   10000
#define RING_SIZE        (64 * 1024)
#define LINKTYPE_RADIOTAP 127
/* On the ESP32-C5, rx_ctrl.dump_len counts 8 bytes of driver data after the frame
 * (checked on ACK/RTS/CTS and beacons, ESP-IDF v6.1.1). The FCS is not delivered. */
#define RX_TRAILER_LEN   8

/* ---- pcap structures (little-endian, as the ESP32-C5) ------------------- */
typedef struct __attribute__((packed)) {
    uint32_t magic;          /* 0xa1b2c3d4: microsecond timestamps */
    uint16_t major, minor;   /* 2.4 */
    int32_t  thiszone;
    uint32_t sigfigs;
    uint32_t snaplen;
    uint32_t linktype;
} pcap_global_t;

typedef struct __attribute__((packed)) {
    uint32_t ts_sec, ts_usec, incl_len, orig_len;
} pcap_rec_t;

/* Radiotap: flags (bit 1), channel (bit 3), dBm antenna signal (bit 5), dBm noise (bit 6) */
typedef struct __attribute__((packed)) {
    uint8_t  version, pad;
    uint16_t len;
    uint32_t present;
    uint8_t  flags;
    uint8_t  pad2;           /* channel field is 2-byte aligned */
    uint16_t freq;
    uint16_t chan_flags;
    int8_t   signal;
    int8_t   noise;
} radiotap_t;

#define RT_PRESENT ((1u << 1) | (1u << 3) | (1u << 5) | (1u << 6))
#define CHAN_2GHZ  0x0080
#define CHAN_5GHZ  0x0100

static RingbufHandle_t ring;
static uint32_t snaplen = 2346;
static volatile uint32_t drops;

/* ---- USB serial I/O ------------------------------------------------------ */
static void usb_write(const void *buf, size_t len)
{
    const uint8_t *p = buf;
    while (len) {
        int n = usb_serial_jtag_write_bytes(p, len, portMAX_DELAY);
        if (n <= 0) {
            continue;
        }
        p += n;
        len -= n;
    }
}

static void say(const char *line)
{
    usb_write(line, strlen(line));
    usb_write("\n", 1);
}

/* Read one line (without the newline) within timeout_ms. Returns its length, or -1. */
static int read_line(char *buf, size_t size, int timeout_ms)
{
    size_t n = 0;
    int64_t deadline = esp_timer_get_time() + (int64_t)timeout_ms * 1000;
    while (esp_timer_get_time() < deadline && n < size - 1) {
        char c;
        if (usb_serial_jtag_read_bytes(&c, 1, pdMS_TO_TICKS(20)) == 1) {
            if (c == '\n' || c == '\r') {
                if (n) {
                    break;
                }
                continue;
            }
            buf[n++] = c;
        }
    }
    buf[n] = 0;
    return n ? (int)n : -1;
}

static uint16_t ch_to_freq(int ch)
{
    if (ch == 14) {
        return 2484;
    }
    return ch <= 14 ? 2407 + 5 * ch : 5000 + 5 * ch;
}

/* ---- capture ------------------------------------------------------------- */
static void rx_cb(void *buf, wifi_promiscuous_pkt_type_t type)
{
    if (type == WIFI_PKT_MISC) {
        return;
    }
    const wifi_promiscuous_pkt_t *pkt = buf;
    const wifi_pkt_rx_ctrl_t *rx = &pkt->rx_ctrl;
    if (rx->dump_len < RX_TRAILER_LEN + 10) {             /* shortest frame: ACK/CTS, 10 bytes */
        return;
    }
    uint32_t frame_len = rx->dump_len - RX_TRAILER_LEN;   /* MPDU without FCS */
    if (frame_len > 2346) {
        return;
    }
    uint32_t keep = frame_len < snaplen ? frame_len : snaplen;
    size_t total = sizeof(pcap_rec_t) + sizeof(radiotap_t) + keep;

    uint8_t *item;
    if (xRingbufferSendAcquire(ring, (void **)&item, total, 0) != pdTRUE) {
        drops++;
        return;
    }
    int64_t t = esp_timer_get_time();
    pcap_rec_t *rec = (pcap_rec_t *)item;
    rec->ts_sec = (uint32_t)(t / 1000000);
    rec->ts_usec = (uint32_t)(t % 1000000);
    rec->incl_len = sizeof(radiotap_t) + keep;
    rec->orig_len = sizeof(radiotap_t) + frame_len;

    radiotap_t *rt = (radiotap_t *)(item + sizeof(pcap_rec_t));
    memset(rt, 0, sizeof(*rt));
    rt->len = sizeof(radiotap_t);
    rt->present = RT_PRESENT;
    rt->freq = ch_to_freq(rx->channel);
    rt->chan_flags = rx->channel <= 14 ? CHAN_2GHZ : CHAN_5GHZ;
    rt->signal = rx->rssi;
    rt->noise = rx->noise_floor;

    memcpy(item + sizeof(pcap_rec_t) + sizeof(radiotap_t), pkt->payload, keep);
    xRingbufferSendComplete(ring, item);
}

static void writer_task(void *arg)
{
    for (;;) {
        size_t len;
        void *item = xRingbufferReceive(ring, &len, portMAX_DELAY);
        if (item) {
            usb_write(item, len);
            vRingbufferReturnItem(ring, item);
        }
    }
}

static bool valid_channel(int ch)
{
    if (ch >= 1 && ch <= 14) {
        return true;
    }
    static const int ch5[] = {36, 40, 44, 48, 52, 56, 60, 64, 100, 104, 108, 112, 116, 120,
                              124, 128, 132, 136, 140, 144, 149, 153, 157, 161, 165, 169, 173, 177};
    for (size_t i = 0; i < sizeof(ch5) / sizeof(ch5[0]); i++) {
        if (ch5[i] == ch) {
            return true;
        }
    }
    return false;
}

static void capture(const char *args)
{
    int ch = 0, snap = 0;
    char filt[8] = "mcd";
    if (sscanf(args, "%d %d %7s", &ch, &snap, filt) < 2 || !valid_channel(ch) || snap < 64 || snap > 2346) {
        say("ERR|usage: CAPTURE <channel> <snaplen 64-2346> <filter m/c/d>");
        return;
    }
    uint32_t mask = 0;
    for (const char *f = filt; *f; f++) {
        mask |= *f == 'm' ? WIFI_PROMIS_FILTER_MASK_MGMT :
                *f == 'c' ? WIFI_PROMIS_FILTER_MASK_CTRL :
                *f == 'd' ? WIFI_PROMIS_FILTER_MASK_DATA : 0;
    }
    if (!mask) {
        say("ERR|filter must contain m, c and/or d");
        return;
    }
    snaplen = snap;

    ring = xRingbufferCreate(RING_SIZE, RINGBUF_TYPE_NOSPLIT);
    if (!ring) {
        say("ERR|out of memory");
        return;
    }
    wifi_promiscuous_filter_t pf = {.filter_mask = mask};
    esp_err_t e = esp_wifi_set_promiscuous_filter(&pf);
    if (e == ESP_OK && (mask & WIFI_PROMIS_FILTER_MASK_CTRL)) {
        wifi_promiscuous_filter_t cf = {.filter_mask = WIFI_PROMIS_CTRL_FILTER_MASK_ALL};
        e = esp_wifi_set_promiscuous_ctrl_filter(&cf);
    }
    if (e == ESP_OK) {
        e = esp_wifi_set_promiscuous_rx_cb(rx_cb);
    }
    if (e == ESP_OK) {
        e = esp_wifi_set_promiscuous(true);
    }
    if (e == ESP_OK) {
        e = esp_wifi_set_channel(ch, WIFI_SECOND_CHAN_NONE);
    }
    if (e != ESP_OK) {
        char msg[64];
        snprintf(msg, sizeof(msg), "ERR|wifi: %s", esp_err_to_name(e));
        say(msg);
        return;
    }

    esp_log_level_set("*", ESP_LOG_NONE);       /* nothing else may write into the stream */
    say("PCAP");
    pcap_global_t g = {.magic = 0xa1b2c3d4, .major = 2, .minor = 4,
                       .snaplen = sizeof(radiotap_t) + snaplen, .linktype = LINKTYPE_RADIOTAP};
    usb_write(&g, sizeof(g));
    xTaskCreate(writer_task, "pcap_writer", 4096, NULL, 10, NULL);
    for (;;) {
        vTaskDelay(portMAX_DELAY);              /* stream until the host resets the board */
    }
}

/* ---- scan (same output as esp32c5/wifi-scan) ----------------------------- */
static void scan_loop(void)
{
    static wifi_ap_record_t ap[SCAN_LIST_SIZE];
    char line[128];
    for (int round = 1;; round++) {
        uint16_t n = SCAN_LIST_SIZE, total = 0;
        memset(ap, 0, sizeof(ap));
        if (esp_wifi_scan_start(NULL, true) == ESP_OK) {
            esp_wifi_scan_get_ap_num(&total);
            esp_wifi_scan_get_ap_records(&n, ap);
        } else {
            n = 0;
        }
        for (int i = 0; i < n; i++) {
            snprintf(line, sizeof(line), "APLINE|%d|%d|%s|%d|%02x:%02x:%02x:%02x:%02x:%02x|%s", round,
                     ap[i].primary, ap[i].primary > 14 ? "5" : "2.4", ap[i].rssi,
                     ap[i].bssid[0], ap[i].bssid[1], ap[i].bssid[2],
                     ap[i].bssid[3], ap[i].bssid[4], ap[i].bssid[5], (char *)ap[i].ssid);
            say(line);
        }
        snprintf(line, sizeof(line), "SCANDONE|%d|%u", round, total);
        say(line);
        vTaskDelay(pdMS_TO_TICKS(SCAN_PERIOD_MS));
    }
}

void app_main(void)
{
    esp_err_t ret = nvs_flash_init();
    if (ret == ESP_ERR_NVS_NO_FREE_PAGES || ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ret = nvs_flash_init();
    }
    ESP_ERROR_CHECK(ret);

    usb_serial_jtag_driver_config_t ucfg = {.tx_buffer_size = 16384, .rx_buffer_size = 256};
    ESP_ERROR_CHECK(usb_serial_jtag_driver_install(&ucfg));
    usb_serial_jtag_vfs_use_driver();

    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    esp_netif_create_default_wifi_sta();
    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&cfg));
    ESP_ERROR_CHECK(esp_wifi_set_storage(WIFI_STORAGE_RAM));
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_country_code("CA", false));
    ESP_ERROR_CHECK(esp_wifi_start());
#if SOC_WIFI_SUPPORT_5G
    ESP_ERROR_CHECK(esp_wifi_set_band_mode(WIFI_BAND_MODE_AUTO));   /* must follow esp_wifi_start() */
#endif

    say("READY|esp32c5-sensor|" FW_VERSION);
    char cmd[64];
    if (read_line(cmd, sizeof(cmd), WAIT_CMD_MS) > 0 && strncmp(cmd, "CAPTURE ", 8) == 0) {
        capture(cmd + 8);
        /* only reached on error: fall back to scanning */
    }
    scan_loop();
}
