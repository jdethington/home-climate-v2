#include "ota.h"
#include <WebServer.h>
#include <WiFi.h>
#include <ElegantOTA.h>
#include <HTTPUpdate.h>
#include "payload.h" // GW_FW_VERSION
#include "buffer.h"  // bufferCount() - never reboot over waiting readings
#include "mqtt.h"    // mqttPublish(), mqttLoop()
#include "espnow.h"  // pendingCommandCount() - never reboot over node commands

static WebServer server(80);

// Pi-triggered update state (issue #57). RAM only: a reboot or power
// loss forgets a pending request, and the user presses Update again.
static bool updatePending = false;
static bool updateInstalled = false; // downloaded; restart once readings/commands clear
static char pendingUrl[96];
static char pendingVersion[16];

static void publishStatus(const char *status)
{
    char buf[128];
    snprintf(buf, sizeof(buf),
             "{\"node_id\":\"indoor0\",\"status\":\"%s\",\"ip\":\"%s\"}",
             status, WiFi.localIP().toString().c_str());
    mqttPublish("homeclimate/status/indoor0", String(buf));
}

void queueGatewayUpdate(const char *url, const char *version)
{
    // MQTT is anonymous until #69, so only ever download firmware from
    // the Pi's firmware directory.
    const char *allowed = "http://192.168.0.104:5000/firmware/";
    if (url == nullptr || strncmp(url, allowed, strlen(allowed)) != 0)
    {
        Serial.println("GWOTA: URL is not on the Pi, ignored");
        publishStatus("ota_failed");
        return;
    }
    if (updateInstalled)
    {
        Serial.println("GWOTA: update already installed, waiting to restart");
        return;
    }
    snprintf(pendingUrl, sizeof(pendingUrl), "%s", url);
    snprintf(pendingVersion, sizeof(pendingVersion), "%s",
             version == nullptr ? "" : version);
    updatePending = true;
    if (bufferCount() > 0 || pendingCommandCount() > 0)
    {
        Serial.printf("GWOTA: %d readings buffered, %d node commands pending; update pending\n",
                      bufferCount(), pendingCommandCount());
        publishStatus("ota_waiting");
    }
}

static void runGatewayUpdate()
{
    updatePending = false; // a failure must not retry in a loop
    Serial.printf("GWOTA: downloading %s (version %s)\n",
                  pendingUrl, pendingVersion);
    publishStatus("ota_started");

    // Do not let HTTPUpdate reboot by itself: readings may arrive and
    // buffer during the download, and they get drained first (#57).
    httpUpdate.rebootOnUpdate(false);
    WiFiClient client;
    t_httpUpdate_return ret = httpUpdate.update(client, pendingUrl);
    mqttLoop(); // the blocking download may have dropped MQTT
    if (ret == HTTP_UPDATE_OK)
    {
        updateInstalled = true;
        Serial.println("GWOTA: installed, restart when readings and commands clear");
    }
    else
    {
        Serial.printf("GWOTA: update failed (%d): %s\n", (int)ret,
                      httpUpdate.getLastErrorString().c_str());
        publishStatus("ota_failed");
    }
}

void otaSetup()
{
    // A bare-IP landing page so a browser to the gateway's address
    // doesn't 404 (ElegantOTA serves only /update).
    server.on("/", []()
              { server.send(200, "text/plain",
                            String("Climate gateway — firmware ") +
                                GW_FW_VERSION +
                                " — firmware update at /update"); });
    ElegantOTA.begin(&server);
    server.begin();
    Serial.printf("OTA update page at http://%s/update\n", WiFi.localIP().toString().c_str());
}

void otaLoop()
{
    server.handleClient();
    // main.cpp calls bufferLoop() first, so empty counts here mean
    // every waiting reading has reached the Pi and every node command
    // has been acknowledged or expired.
    if (updateInstalled && bufferCount() == 0 &&
        pendingCommandCount() == 0)
    {
        Serial.println("GWOTA: readings and commands clear, restarting into new firmware");
        Serial.flush();
        ESP.restart();
    }

    if (updatePending && bufferCount() == 0 &&
        pendingCommandCount() == 0 && WiFi.status() == WL_CONNECTED)
        runGatewayUpdate();
}