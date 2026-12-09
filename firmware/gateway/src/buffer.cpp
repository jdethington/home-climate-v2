#include "buffer.h"
#include <ArduinoJson.h>
#include "mqtt.h" // mqttPublish()

// 1,024 entries x 24 bytes = ~24 KB of static RAM. At 5 nodes
// reporting every 5 min (60 readings/hour) that is ~17 hours of
// outage. Overflow drops the oldest entry (counted in the log).
// The payload strings (node_id, location, sensor model, firmware)
// live once per node in the table below, not in every entry —
// repeating them per entry overflowed the DRAM segment at link time.
#define BUFFER_CAPACITY 1024
#define MAX_BUFFER_NODES 8
#define DRAIN_PER_LOOP 4 // publish at most this many per loop() pass

struct NodeInfo
{
    uint8_t mac[6];
    char node_id[16];
    char location[16];
    char sensor_model[8];
    char fw_version[8];
    bool used;
};

struct BufferEntry
{
    uint8_t node_idx; // index into nodeInfo
    float temp_c;
    float humidity;
    float batt_v;
    uint32_t boot_count;
    unsigned long receipt_ms; // millis() when the reading arrived
};

static NodeInfo nodeInfo[MAX_BUFFER_NODES];
static BufferEntry ring[BUFFER_CAPACITY];
static int head = 0; // next slot to write
static int tail = 0; // oldest entry (next to drain)
static int count = 0;
static unsigned long dropped = 0;

int bufferCount()
{
    return count;
}

// Finds (or creates) the string table slot for a MAC and refreshes
// it from the latest payload, so renames and firmware updates are
// picked up. Returns -1 if the table is full.
static int nodeIndex(const SensorPayload &pkt, const uint8_t mac[6])
{
    int freeSlot = -1;
    for (int i = 0; i < MAX_BUFFER_NODES; i++)
    {
        if (nodeInfo[i].used && memcmp(nodeInfo[i].mac, mac, 6) == 0)
        {
            freeSlot = i;
            break;
        }
        if (!nodeInfo[i].used && freeSlot < 0)
            freeSlot = i;
    }
    if (freeSlot < 0)
        return -1;
    NodeInfo &n = nodeInfo[freeSlot];
    memcpy(n.mac, mac, 6);
    snprintf(n.node_id, sizeof(n.node_id), "%s", pkt.node_id);
    snprintf(n.location, sizeof(n.location), "%s", pkt.location);
    snprintf(n.sensor_model, sizeof(n.sensor_model), "%s", pkt.sensor_model);
    snprintf(n.fw_version, sizeof(n.fw_version), "%s", pkt.fw_version);
    n.used = true;
    return freeSlot;
}

// Builds the MQTT JSON for a reading. age_s < 0 means a live reading
// (no age_s field); a drained reading carries its age so the Pi can
// store it at its true time (issue #82, D1).
static String buildJson(const NodeInfo &n, const BufferEntry &e, long age_s)
{
    // D6 (#63): stamp every reading with the sender's MAC, in the
    // same "AA:BB:CC:DD:EE:FF" format WiFi.macAddress() uses — the
    // Pi keys devices by MAC.
    char macStr[18];
    snprintf(macStr, sizeof(macStr), "%02X:%02X:%02X:%02X:%02X:%02X",
             n.mac[0], n.mac[1], n.mac[2], n.mac[3], n.mac[4], n.mac[5]);

    JsonDocument doc;
    doc["node_id"] = n.node_id;
    doc["mac"] = macStr;
    doc["location"] = n.location;
    doc["sensor_model"] = n.sensor_model;
    doc["fw_version"] = n.fw_version;
    doc["temp_c"] = e.temp_c;
    doc["humidity"] = e.humidity;
    doc["batt_v"] = e.batt_v;
    doc["boot_count"] = e.boot_count;
    if (age_s >= 0)
        doc["age_s"] = age_s;

    String jsonStr;
    serializeJson(doc, jsonStr);
    return jsonStr;
}

static bool publishEntry(const BufferEntry &e, long age_s)
{
    const NodeInfo &n = nodeInfo[e.node_idx];
    String topic = "homeclimate/sensor/" + String(n.node_id);
    return mqttPublish(topic, buildJson(n, e, age_s));
}

void publishOrBuffer(const SensorPayload &pkt, const uint8_t mac[6])
{
    int idx = nodeIndex(pkt, mac);
    if (idx < 0)
    {
        Serial.printf("BUFFER node table full: %s reading dropped\n",
                      pkt.node_id);
        return;
    }

    BufferEntry e;
    e.node_idx = (uint8_t)idx;
    e.temp_c = pkt.temp_c;
    e.humidity = pkt.humidity;
    e.batt_v = pkt.batt_v;
    e.boot_count = pkt.boot_count;
    e.receipt_ms = millis();

    if (publishEntry(e, -1))
    {
        Serial.printf("RX %s: %.1fC %.1f%% -> homeclimate/sensor/%s\n",
                      pkt.node_id, pkt.temp_c, pkt.humidity, pkt.node_id);
        return;
    }

    if (count == BUFFER_CAPACITY)
    {
        // Full: overwrite the oldest entry.
        tail = (tail + 1) % BUFFER_CAPACITY;
        count--;
        dropped++;
        Serial.printf("BUFFER full: oldest reading dropped (%lu total)\n",
                      dropped);
    }
    ring[head] = e;
    head = (head + 1) % BUFFER_CAPACITY;
    count++;
    Serial.printf("RX %s: MQTT down, buffered (%d waiting)\n",
                  pkt.node_id, count);
}

void bufferLoop()
{
    if (count == 0)
        return;

    int drained = 0;
    while (count > 0 && drained < DRAIN_PER_LOOP)
    {
        BufferEntry &e = ring[tail];
        // Unsigned subtraction: correct across the millis() rollover.
        long age_s = (long)((millis() - e.receipt_ms) / 1000UL);
        if (!publishEntry(e, age_s))
            break; // MQTT down again — the rest wait for reconnect
        Serial.printf("BUFFER drain %s (age %lds, %d left)\n",
                      nodeInfo[e.node_idx].node_id, age_s, count - 1);
        tail = (tail + 1) % BUFFER_CAPACITY;
        count--;
        drained++;
    }
    if (count == 0 && drained > 0)
        Serial.println("BUFFER empty: all buffered readings sent");
}
