#include "pairing.h"
#include <WiFi.h>
#include <esp_now.h>
#include <esp_wifi.h>
#include "payload.h"   // FW_VERSION (ESPNOW_CHANNEL deleted, issue #56 Module 3)
#include "transport.h" // sendStatus()
#include "watchdog.h"

#define PAIR_LISTEN_MS 5000 // listen up to 5 s per channel (one beacon interval)

static volatile bool beaconGot = false;
static char beaconMac[18] = {0};           // "AA:BB:CC:DD:EE:FF" + NUL
static volatile uint8_t beaconChannel = 0; // the beacon's channel field

// Extract the integer after "channel": in a beacon JSON string.
// Returns 0 if not found or out of range.
static uint8_t parseBeaconChannel(const char *json)
{
    const char *p = strstr(json, "\"channel\":");
    if (p == nullptr)
        return 0;
    int ch = atoi(p + 10); // skip past "\"channel\":"
    if (ch < 1 || ch > 13)
        return 0;
    return (uint8_t)ch;
}

// Beacon is JSON: {"type":"beacon","gw_mac":"...","channel":6}.
// The sender address IS the gateway's MAC — no parsing needed for it.
// The channel field is the gateway's true channel (issue #56, D6).
static void onBeacon(const esp_now_recv_info_t *info, const uint8_t *data, int len)
{
    if (len <= 0 || len >= 128)
        return;
    char buf[128];
    memcpy(buf, data, len);
    buf[len] = '\0';
    if (strstr(buf, "\"type\":\"beacon\"") == nullptr)
        return; // not a beacon (e.g. another node's pairing announcement)
    snprintf(beaconMac, sizeof(beaconMac), "%02X:%02X:%02X:%02X:%02X:%02X",
             info->src_addr[0], info->src_addr[1], info->src_addr[2],
             info->src_addr[3], info->src_addr[4], info->src_addr[5]);
    beaconChannel = parseBeaconChannel(buf);
    beaconGot = true;
}

bool runPairingMode(NodeConfig &cfg)
{
    Serial.println("Pairing mode — scanning channels 1-13 for the gateway beacon...");
    WiFi.mode(WIFI_STA); // no WiFi.begin — ESP-NOW only
    if (esp_now_init() != ESP_OK)
    {
        Serial.println("Pairing: ESP-NOW init failed");
        return false;
    }
    esp_now_register_recv_cb(onBeacon);
    beaconGot = false;
    beaconChannel = 0;
    // Scan channels 1-13, up to 5 s per channel (one beacon interval).
    // Worst case ~65 s. A beacon heard on an adjacent channel (overlap)
    // still reports the true channel in its channel field (issue #56).
    uint8_t foundChannel = 0; // the channel we were on when the beacon arrived
    for (uint8_t ch = 1; ch <= 13 && !beaconGot; ch++)
    {
        esp_wifi_set_channel(ch, WIFI_SECOND_CHAN_NONE);
        unsigned long start = millis();
        while (millis() - start < PAIR_LISTEN_MS && !beaconGot)
        {
            watchdogFeed(); // the full scan can exceed the 30 s timeout
            delay(50);
        }
        if (beaconGot)
            foundChannel = ch;
    }

    if (!beaconGot)
    {
        Serial.println("Pairing: no beacon heard — keeping the stored config");
        esp_now_deinit();
        return false;
    }
    // The channel came straight from a beacon's channel field, so it's
    // confirmed by definition — no 5 s beacon wait needed on the next
    // send. If the field was missing (it never is — the gateway always
    // sends it), fall back to the channel we were listening on and leave
    // it unconfirmed so the send path confirms it.
    uint8_t channelToSave = beaconChannel != 0 ? beaconChannel : foundChannel;
    cfg.gw_mac = String(beaconMac);
    cfg.esp_channel = channelToSave;
    cfg.channel_confirmed = (beaconChannel != 0);
    saveConfig(cfg);
    Serial.printf("Pairing: gateway %s, channel %d%s (saved to NVS)\n",
                  beaconMac, channelToSave,
                  cfg.channel_confirmed ? " (confirmed)" : " (unconfirmed)");

    // Announce ourselves so the gateway learns us (and forwards to the Pi).
    char buf[128];
    snprintf(buf, sizeof(buf), "{\"type\":\"pair\",\"node_id\":\"%s\",\"mac\":\"%s\"}",
             cfg.node_id.c_str(), WiFi.macAddress().c_str());
    if (sendStatus(cfg.gw_mac, channelToSave, String(buf)))
        Serial.println("Pairing: announcement sent");
    else
        Serial.println("Pairing: announcement send failed (gateway learns us from the next reading anyway)");
    esp_now_deinit(); // sendPayload re-inits fresh for the normal cycle
    return true;
}
