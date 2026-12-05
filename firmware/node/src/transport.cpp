#include "transport.h"
#include "parse.h"
#include <WiFi.h>
#include <esp_now.h>
#include <esp_wifi.h>

// The send callback runs on the Wi-Fi task, not the main task — volatile
// so the wait loop actually sees the change.
static volatile bool sendDone = false;
static volatile bool sendOk = false;
static volatile bool downlinkGot = false;

static void onSent(const wifi_tx_info_t *info, esp_now_send_status_t status)
{
    (void)info; // we only care about the status, not the destination
    sendOk = (status == ESP_NOW_SEND_SUCCESS);
    sendDone = true;
}

static char downlinkBuf[128];

// The gateway beacon's channel field, captured by onDownlink when a beacon
// arrives (issue #56 fix). 0 = no beacon heard yet. The beacon is the
// ground truth for the gateway's channel — the send-scan can "succeed" on
// an adjacent channel because Wi-Fi channels overlap, so a MAC-ACK on ch 5
// does not prove the gateway is on 5.
static volatile uint8_t beaconChannel = 0;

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

static void onDownlink(const esp_now_recv_info_t *info, const uint8_t *data, int len)
{
    (void)info;
    // Gateway beacons (issue #21) are for pairing nodes, not for us — but
    // the beacon's channel field is the ground truth for the gateway's
    // channel (issue #56 fix), so capture it before ignoring the beacon.
    // A beacon is not a command, so it must not set downlinkGot.
    if (len >= 16 && data[0] == '{' && memcmp(data, "{\"type\":\"beacon\"", 16) == 0)
    {
        char buf[128];
        int n = len < (int)sizeof(buf) - 1 ? len : (int)sizeof(buf) - 1;
        memcpy(buf, data, n);
        buf[n] = '\0';
        uint8_t ch = parseBeaconChannel(buf);
        if (ch != 0)
            beaconChannel = ch;
        return;
    }
    int n = len < (int)sizeof(downlinkBuf) - 1 ? len : (int)sizeof(downlinkBuf) - 1;
    memcpy(downlinkBuf, data, n);
    downlinkBuf[n] = '\0';
    downlinkGot = true;
    Serial.printf("Downlink received: %d bytes\n", len);
}

static bool parseMac(const String &s, uint8_t mac[6])
{
    int v[6];
    if (sscanf(s.c_str(), "%x:%x:%x:%x:%x:%x", &v[0], &v[1], &v[2], &v[3], &v[4], &v[5]) != 6)
        return false;
    for (int i = 0; i < 6; i++)
    {
        if (v[i] < 0 || v[i] > 255)
            return false;
        mac[i] = (uint8_t)v[i];
    }
    return true;
}

// One send attempt: queue the packet, then wait up to 500 ms for the
// MAC-ACK callback. esp_now_send() only queues — the callback is the truth.
static bool sendOnce(const uint8_t *peer, const SensorPayload &pkt)
{
    sendDone = false;
    sendOk = false;
    if (esp_now_send(peer, (uint8_t *)&pkt, sizeof(pkt)) != ESP_OK)
        return false;
    unsigned long start = millis();
    while (!sendDone && millis() - start < 500)
        delay(5);
    return sendDone && sendOk;
}

// Scan channels 1-13 for the gateway: send the payload once per channel
// and stop at the first MAC-ACK. Returns the working channel, or 0.
// (Issue #56, Module 1 — channel learning by send-scan.) The peer is
// deleted and re-added per channel because ESP-NOW sends on the peer's
// stored channel, not the radio's current one.
static uint8_t scanChannelForGateway(const uint8_t *gwMac, const SensorPayload &pkt)
{
    for (uint8_t ch = 1; ch <= 13; ch++)
    {
        esp_wifi_set_channel(ch, WIFI_SECOND_CHAN_NONE);
        esp_now_del_peer(gwMac); // ignore failure — peer may not exist yet
        esp_now_peer_info_t peer = {};
        memcpy(peer.peer_addr, gwMac, 6);
        peer.channel = ch;
        peer.encrypt = false;
        if (esp_now_add_peer(&peer) != ESP_OK)
            continue;
        if (sendOnce(gwMac, pkt))
        {
            Serial.printf("Channel scan: gateway answered on channel %d\n", ch);
            return ch;
        }
    }
    Serial.println("Channel scan: no channel answered");
    return 0;
}

SendResult sendPayload(const SensorPayload &pkt, const String &gwMacStr, uint8_t channel, bool channelConfirmed, char *urlOut, size_t urlOutLen, RenameCmd *renameOut)
{
    uint8_t gwMac[6];
    if (!parseMac(gwMacStr, gwMac))
    {
        Serial.printf("Bad gateway MAC in NVS - cannot send");
        return {false, false, 0, false};
    }

    WiFi.mode(WIFI_STA); // no WiFi.begin — nodes never join the AP
    if (esp_now_init() != ESP_OK)
    {
        Serial.printf("ESP-NOW init failed");
        return {false, false, 0, false};
    }
    esp_now_register_send_cb(onSent);
    esp_now_register_recv_cb(onDownlink);
    beaconChannel = 0; // fresh capture for this cycle (issue #56 fix)

    bool delivered = false;
    uint8_t usedChannel = channel;
    if (channel == 0)
    {
        // No channel learned yet (issue #56, D1) — scan for the gateway.
        Serial.println("No channel stored — scanning 1-13 for the gateway...");
        usedChannel = scanChannelForGateway(gwMac, pkt);
        delivered = (usedChannel != 0);
    }
    else
    {
        esp_wifi_set_channel(channel, WIFI_SECOND_CHAN_NONE);
        esp_now_peer_info_t peer = {};
        memcpy(peer.peer_addr, gwMac, 6);
        peer.channel = channel;
        peer.encrypt = false;
        if (esp_now_add_peer(&peer) != ESP_OK)
        {
            Serial.printf("Failed to add gateway peer");
            return {false, false, 0, false};
        }
        for (int attempt = 1; attempt <= 3 && !delivered; attempt++)
        {
            delivered = sendOnce(gwMac, pkt);
            if (!delivered)
            {
                Serial.printf("Send attempt %d failed - retrying\n", attempt);
                delay(100); // small delay before retrying
            }
        }
        Serial.println(delivered ? "Delivered (MAC-ACK)" : "Failed to deliver after 3 attempts - sleeping anyway");
    }

    if (!delivered)
        return {false, false, 0, false}; // nothing heard us — no downlink to wait for

    // Confirm the channel from the beacon (issue #56 fix). The send-scan
    // can "succeed" on an adjacent channel because Wi-Fi channels overlap,
    // so a stored channel learned by the old scan may be wrong. Until the
    // stored channel is confirmed by a beacon, wait up to 5 s (one beacon
    // interval) for a beacon and adopt its channel — this guarantees the
    // correction on the next boot instead of relying on a beacon landing
    // in the short listen window. Once confirmed, skip the long wait.
    bool confirmed = channelConfirmed;
    if (!confirmed)
    {
        unsigned long bstart = millis();
        while (beaconChannel == 0 && millis() - bstart < 5000 && !downlinkGot)
            delay(50);
    }
    if (beaconChannel != 0)
    {
        if (beaconChannel != usedChannel)
        {
            Serial.printf("Beacon: gateway is on channel %d (was using %d) — correcting\n", beaconChannel, usedChannel);
            usedChannel = beaconChannel;
            esp_wifi_set_channel(usedChannel, WIFI_SECOND_CHAN_NONE);
        }
        confirmed = true;
    }

    // Downlink listen window: the gateway may send a command (OTA trigger).
    // The receive callback is live from esp_now_init, so a command arriving
    // even before this window still gets caught — the window is just a wait.
    unsigned long start = millis();
    while (millis() - start < 2000 && !downlinkGot)
        delay(10);

    // A beacon may have arrived during the listen window — adopt it and
    // confirm (covers the stored path, and the confirmed path when a
    // beacon happens to arrive).
    if (beaconChannel != 0)
    {
        if (beaconChannel != usedChannel)
        {
            Serial.printf("Beacon: gateway is on channel %d (was using %d) — correcting\n", beaconChannel, usedChannel);
            usedChannel = beaconChannel;
            esp_wifi_set_channel(usedChannel, WIFI_SECOND_CHAN_NONE);
        }
        confirmed = true;
    }

    if (!downlinkGot)
        return {true, false, usedChannel, confirmed};
    // OTA command: {"ota": true, "url": "http://..."}. Substring checks
    // are enough for this fixed shape; if commands grow, switch to
    // ArduinoJson.
    if (strstr(downlinkBuf, "\"ota\"") != nullptr && strstr(downlinkBuf, "true") != nullptr)
    {
        Serial.println("Downlink: OTA command received");
        urlOut[0] = '\0';
        // Extract "url": "..." if present.
        const char *u = strstr(downlinkBuf, "\"url\"");
        if (u != nullptr)
        {
            u = strchr(u + 5, '"'); // opening quote of the value
            if (u != nullptr)
            {
                const char *end = strchr(u + 1, '"'); // closing quote
                if (end != nullptr)
                {
                    size_t n = (size_t)(end - (u + 1));
                    if (n >= urlOutLen)
                        n = urlOutLen - 1;
                    memcpy(urlOut, u + 1, n);
                    urlOut[n] = '\0';
                }
            }
        }
        Serial.printf("Downlink: firmware URL: %s\n", urlOut);
        return {true, true, usedChannel, confirmed};
    }

    // Rename command (issue #21): {"rename": {"node_id": "...",
    // "node_name": "..."}}. Same substring extraction as the OTA URL —
    // the shape is fixed. Reported via renameOut; result.ota stays false.
    if (strstr(downlinkBuf, "\"rename\"") != nullptr)
    {
        Serial.println("Downlink: rename command received");
        renameOut->present = false;
        char newId[16] = {0};
        char newName[32] = {0};
        if (extractStringValue(downlinkBuf, "\"node_id\"", newId, sizeof(newId)) &&
            extractStringValue(downlinkBuf, "\"node_name\"", newName, sizeof(newName)) &&
            validNodeId(newId))
        {
            snprintf(renameOut->node_id, sizeof(renameOut->node_id), "%s", newId);
            snprintf(renameOut->node_name, sizeof(renameOut->node_name), "%s", newName);
            renameOut->present = true;
            Serial.printf("Downlink: rename to %s (%s)\n", newId, newName);
        }
        else
        {
            Serial.println("Downlink: rename ignored — bad or missing fields");
        }
        return {true, false, usedChannel, confirmed};
    }

    Serial.printf("Downlink: unknown command ignored: %s\n", downlinkBuf);
    return {true, false, usedChannel, confirmed};
}

bool sendStatus(const String &gwMacStr, uint8_t channel, const String &json)
{
    esp_now_register_send_cb(onSent);

    uint8_t gwMac[6];
    if (!parseMac(gwMacStr, gwMac))
    {
        Serial.println("Bad gateway MAC in NVS - cannot send status");
        return false;
    }
    // The peer was added by sendPayload; add again harmlessly (fails if it
    // already exists, which we ignore) so this also works standalone.
    esp_now_peer_info_t peer = {};
    memcpy(peer.peer_addr, gwMac, 6);
    peer.channel = channel;
    peer.encrypt = false;
    esp_now_add_peer(&peer);

    for (int attempt = 1; attempt <= 3; attempt++)
    {
        sendDone = false;
        sendOk = false;
        if (esp_now_send(gwMac, (const uint8_t *)json.c_str(), json.length()) == ESP_OK)
        {
            unsigned long start = millis();
            while (!sendDone && millis() - start < 500)
                delay(5);
            if (sendDone && sendOk)
                return true;
        }
        Serial.printf("Status send attempt %d failed - retrying\n", attempt);
        delay(100);
    }
    return false;
}
