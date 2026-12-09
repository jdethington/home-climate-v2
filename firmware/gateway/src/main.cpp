#include <Arduino.h>
#include <WiFi.h>
#include <esp_now.h>
#include "payload.h"
#include "gwconfig.h" // loadGatewayConfig() - Wi-Fi creds from NVS
#include "mqtt.h"     // mqttSetup(), mqttLoop()
#include "espnow.h"   // espnowSetup() - ESP-NOW init + receive callback
#include "ota.h"      // otaSetup(), otaLoop() - ElegantOTA update server
#include "leds.h"     // ledsSetup(), ledsLoop() - status LEDs
#include "gwsensor.h" // gwsensorSetup(), gwsensorLoop() - gateway's own DHT11
#include "buffer.h"   // bufferLoop() - store-and-forward drain (#82)

// Wi-Fi reconnect state (issue #80, Module 1 — D1, D2, D4)
static GatewayConfig gwCfg;               // Wi-Fi creds from NVS, for reconnects in loop()
static unsigned long lastWifiAttempt = 0; // last millis() we called WiFi.begin()
static unsigned long wifiDownSince = 0;   // millis() Wi-Fi was first seen down, 0 = Wi-Fi up (D3)

void setup()
{
    Serial.begin(115200);
    ledsSetup(); // status LEDs
    delay(1000);

    gwCfg = loadGatewayConfig();

    // Wi-Fi first: the AP's channel becomes the ESP-NOW channel.
    // Non-blocking connect (D1): wait up to 30 s, then proceed to loop()
    // regardless — the gateway must never hang at boot if the AP is down.
    // loop() keeps retrying Wi-Fi (D2).
    WiFi.mode(WIFI_STA);
    WiFi.begin(gwCfg.wifi_ssid.c_str(), gwCfg.wifi_pass.c_str());
    Serial.print("Connecting to Wi-Fi");
    unsigned long wifiStart = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - wifiStart < 30000)
    {
        delay(500);
        Serial.print(".");
    }
    Serial.println();
    if (WiFi.status() == WL_CONNECTED)
    {
        Serial.printf("Wi-Fi connected: %s, channel %ld, IP %s\n",
                      WiFi.SSID().c_str(), WiFi.channel(),
                      WiFi.localIP().toString().c_str());
    }
    else
    {
        Serial.println("Wi-Fi not connected after 30 s — continuing to loop, will retry");
    }
    lastWifiAttempt = millis();

    espnowSetup();   // ESP-NOW init + receive callback (rides the Wi-Fi channel)
    mqttSetup();     // MQTT connect + subscribe homeclimate/cmd/#
    gwsensorSetup(); // gateway's own DHT11/22 (GPIO 4)
    otaSetup();      // ElegantOTA update page (serves once Wi-Fi is up)
}

void loop()
{
    // Wi-Fi reconnect check (D2) + reboot backstop (D3): if Wi-Fi is down,
    // retry every 10 s with the stored credentials (D4). ESP-NOW, LEDs, and
    // the gateway sensor keep running regardless — they do not need the AP.
    // If Wi-Fi stays down for 10 min straight, reboot for a clean slate.
    if (WiFi.status() != WL_CONNECTED)
    {
        unsigned long now = millis();
        if (wifiDownSince == 0)
        {
            wifiDownSince = now; // Wi-Fi just went down — start the clock
        }
        if (now - lastWifiAttempt >= 10000)
        {
            lastWifiAttempt = now;
            Serial.println("Wi-Fi down — reconnecting...");
            WiFi.begin(gwCfg.wifi_ssid.c_str(), gwCfg.wifi_pass.c_str());
        }
        // Reboot backstop (D3): if Wi-Fi stays down for 10 min, check whether
        // the AP is visible before rebooting. If the AP is in range but the
        // gateway still cannot connect, the Wi-Fi stack is stuck and a reboot
        // helps. If the AP is not visible at all, the network is down and
        // rebooting is pointless — just keep retrying (D2).
        if (now - wifiDownSince >= 600000)
        {
            Serial.println("Wi-Fi down for 10 min — scanning for the AP...");
            WiFi.disconnect(); // stop the connection attempt so the scan gets a clean radio
            delay(100);        // let the disconnect settle before scanning
            bool apVisible = false;
            int n = WiFi.scanNetworks();
            Serial.printf("Scan found %d networks\n", n);
            for (int i = 0; i < n; i++)
            {
                if (WiFi.SSID(i) == gwCfg.wifi_ssid)
                {
                    apVisible = true;
                    break;
                }
            }
            WiFi.scanDelete();
            if (apVisible)
            {
                Serial.println("AP is visible but gateway cannot connect — rebooting...");
                Serial.flush();
                ESP.restart();
            }
            else
            {
                Serial.println("AP not visible — network is down, will keep retrying (no reboot)");
                wifiDownSince = millis();                                     // wait another 10 min before scanning again
                WiFi.begin(gwCfg.wifi_ssid.c_str(), gwCfg.wifi_pass.c_str()); // resume connecting
                lastWifiAttempt = millis();
            }
        }
    }
    else
    {
        wifiDownSince = 0; // Wi-Fi is up — reset the downtime clock
    }

    // MQTT only when Wi-Fi is up (D2) — MQTT attempts with no Wi-Fi are
    // wasted work, and mqttLoop() already fails fast without a connection.
    if (WiFi.status() == WL_CONNECTED)
    {
        mqttLoop(); // keeps MQTT alive, reconnects if needed
    }
    bufferLoop();   // drains buffered readings when MQTT is up (#82)
    espnowLoop();   // turns off the RX LED after its blink
    otaLoop();      // serves the /update page
    ledsLoop();     // status LEDs: Wi-Fi, indoor/outdoor freshness, verdict
    gwsensorLoop(); // gateway's own DHT11/22 (GPIO 4)
    delay(10);
}
