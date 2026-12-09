#include "gwsensor.h"
#include <math.h>
#include <DHT.h>
#include <WiFi.h>
#include "payload.h" // SensorPayload, GW_FW_VERSION
#include "buffer.h"  // publishOrBuffer() - store-and-forward (#82)
#include "leds.h"    // ledsMarkNodeFresh()

#define DHT_PIN 4
#define DHT_TYPE DHT11
#define SENSOR_NODE_ID "indoor0"
#define SENSOR_LOCATION "backdoor"
#define SENSOR_MODEL "DHT11"
#define READ_INTERVAL_MS 300000UL // 5 min, matching the nodes

static DHT dht(DHT_PIN, DHT_TYPE);
static unsigned long lastReadMs = 0;

void gwsensorSetup()
{
    dht.begin();
    // The sensor needs ~1.5 s after power-up before it answers
    // reliably. The gateway boots fast, so without this the first
    // read can be garbage (0.2C / 0% seen 2026-11-16).
    delay(1500);
}
void gwsensorLoop()
{
    unsigned long now = millis();
    if (lastReadMs != 0 && now - lastReadMs < READ_INTERVAL_MS)
        return;
    lastReadMs = now;

    uint8_t gwMac[6];
    WiFi.macAddress(gwMac);

    float t = dht.readTemperature();
    float h = dht.readHumidity();
    if (isnan(t) || isnan(h))
    {
        Serial.println("GWSENSOR: DHT read failed");
        ledsMarkNodeFresh(gwMac, false, SENSOR_NODE_ID);
        return;
    }
    ledsMarkNodeFresh(gwMac, true, SENSOR_NODE_ID); // sensor is alive — mark fresh on read, like the ESP-NOW nodes

    SensorPayload pkt = {};
    snprintf(pkt.node_id, sizeof(pkt.node_id), "%s", SENSOR_NODE_ID);
    snprintf(pkt.location, sizeof(pkt.location), "%s", SENSOR_LOCATION);
    snprintf(pkt.sensor_model, sizeof(pkt.sensor_model), "%s", SENSOR_MODEL);
    snprintf(pkt.fw_version, sizeof(pkt.fw_version), "%s", GW_FW_VERSION);
    pkt.temp_c = t;
    pkt.humidity = h;
    pkt.batt_v = NAN; // mains-powered, no battery (JSON null)
    pkt.boot_count = 0;

    // Publish now, or buffer for drain if MQTT is down (#82).
    publishOrBuffer(pkt, gwMac);
}