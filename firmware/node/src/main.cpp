#include <Arduino.h>
#include <WiFi.h>
#include <esp_now.h>
#include <esp_sleep.h>
#include "payload.h"
#include "config.h"    // loadConfig() - NVS, provisioning if empty
#include "sensing.h"   // readSensors() - DHT auto-detect
#include "transport.h" // sendPayload() - ESP-NOW unicast + downlink listen
#include "power.h"     // readBattery(), goToSleep()
#include "ota.h"       // runOtaMode() - join Wi-Fi, announce ota_ready, download firmware
#include "watchdog.h"

#define SLEEP_SECONDS 300 // 5 minutes
#define DHT_PIN 4         // same pon as v1 hub DHT - sensing code
#define BATT_ADC_PIN 32   // ADC1 (ADC2 can't read while WiFi is active) - sensing code

RTC_DATA_ATTR uint32_t bootCount = 0;   // incremented on every boot, survives deep sleep
RTC_DATA_ATTR uint8_t failedCycles = 0; // consecutive cycles with no MAC-ACK (#56, D2); survives deep sleep

void setup()
{
    Serial.begin(115200);
    delay(1000); // wait for serial to be ready
    bootCount++;

    watchdogSetup(); // issue #23 — reboot instead of hanging

    // 1. Config - reads NVS; the captive portal
    NodeConfig cfg = loadConfig();
    // No gateway MAC (issue #21): pairing found no beacon. Sleep and
    // retry next cycle instead of sensing a reading that can't be sent.
    if (cfg.gw_mac.isEmpty())
    {
        Serial.println("No gateway MAC — sleeping to retry pairing next cycle");
        goToSleep(SLEEP_SECONDS);
    }

    // 2. Sense — retries internally; returns NaN temp/humidity if the sensor is dead,
    //    so the Pi sees "node alive, sensor dead" instead of silence
    // LED on for the sense + send — the node is awake and updating.
    pinMode(NODE_LED_PIN, OUTPUT);
    digitalWrite(NODE_LED_PIN, LED_ON);
    SensorReading reading = readSensor(DHT_PIN);

    // 3. Battery — USB-powered indoor nodes just report the USB rail; Pi ignores it
    float battV = readBatteryV(BATT_ADC_PIN);

    // 4. Fill the payload
    SensorPayload pkt = {};
    snprintf(pkt.node_id, sizeof(pkt.node_id), "%s", cfg.node_id.c_str());
    snprintf(pkt.location, sizeof(pkt.location), "%s", cfg.node_name.c_str());
    snprintf(pkt.sensor_model, sizeof(pkt.sensor_model), "%s", reading.model);
    snprintf(pkt.fw_version, sizeof(pkt.fw_version), "%s", FW_VERSION);
    pkt.temp_c = reading.temp_c;
    pkt.humidity = reading.humidity;
    pkt.batt_v = battV;
    pkt.boot_count = bootCount;

    Serial.printf("Node %s: %.1fC %.1f%% batt %.2fV boot %lu\n",
                  pkt.node_id, pkt.temp_c, pkt.humidity, pkt.batt_v, pkt.boot_count);

    // 5. Send — unicast to gw_mac on the stored channel (0 = unknown:
    //    scan, issue #56 D1/D3). If the gateway has been silent for 3
    //    cycles (15 min, D2), force a scan. The result says whether the
    //    payload was delivered, whether an OTA command arrived, and which
    //    channel was used — the old bool return conflated "not delivered"
    //    with "delivered but no OTA command".
    uint8_t chToUse = cfg.esp_channel;
    if (failedCycles >= 3)
    {
        chToUse = 0;
        Serial.println("Gateway silent 3 cycles — forcing a channel scan");
    }
    char otaUrl[96] = {0};
    RenameCmd rename = {};
    SendResult res = sendPayload(pkt, cfg.gw_mac, chToUse, cfg.channel_confirmed, cfg.esp_channel, otaUrl, sizeof(otaUrl), &rename);
    if (res.delivered)
    {
        failedCycles = 0;
        // Save a newly learned/corrected channel, the beacon
        // confirmation, and a newly learned gateway MAC to NVS.
        bool changed = false;
        if (res.channel != 0 && res.channel != cfg.esp_channel)
        {
            cfg.esp_channel = res.channel;
            changed = true;
            Serial.printf("Channel learned: %d (saved to NVS)\n", res.channel);
        }
        if (res.confirmed && !cfg.channel_confirmed)
        {
            cfg.channel_confirmed = true;
            changed = true;
            Serial.println("Channel confirmed by beacon (saved to NVS)");
        }
        if (!res.gw_mac.isEmpty() && res.gw_mac != cfg.gw_mac)
        {
            cfg.gw_mac = res.gw_mac;
            changed = true;
            Serial.printf("Gateway MAC learned: %s (saved to NVS)\n", res.gw_mac.c_str());
        }
        if (changed)
            saveConfig(cfg);
    }
    else
    {
        // A scan that found nothing still counts as one failed cycle, but
        // reset the counter so we wait 3 more cycles before scanning again
        // — bounds the battery cost while the gateway is down (D5).
        if (chToUse == 0)
            failedCycles = 0;
        else
            failedCycles++;
    }
    bool otaRequested = res.ota;

    // 6. Rename (issue #21): a rename arrived in the listen window. Save
    //    the new identity and reboot — the next cycle reports under the
    //    new name. The gateway's queued copy expires harmlessly (it is
    //    keyed by the old id, which the node no longer uses).
    if (rename.present)
    {
        Serial.printf("Rename: %s -> %s (%s)\n", cfg.node_id.c_str(), rename.node_id, rename.node_name);
        cfg.node_id = rename.node_id;
        cfg.node_name = rename.node_name;
        saveConfig(cfg);
        delay(100); // let the serial line flush
        ESP.restart();
    }

    // 7. OTA mode instead of sleep if the gateway asked for it AND gave a
    //    URL — runOtaMode never returns (reboots after the download, or on
    //    Wi-Fi/download failure). A URL-less OTA command is ignored (the
    //    node just sleeps; the gateway re-forwards until the 15-min expiry).
    if (otaRequested && otaUrl[0] != '\0')
        runOtaMode(cfg, otaUrl);

    // 8. Deep sleep — the chip restarts from the top of setup() on wake
    digitalWrite(NODE_LED_PIN, LED_OFF); // off before sleep
    goToSleep(SLEEP_SECONDS);
}

void loop()
{
    // empty — deep sleep restarts the chip, so setup() runs the whole cycle
}
