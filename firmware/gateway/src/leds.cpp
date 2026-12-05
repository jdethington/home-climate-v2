#include "leds.h"
#include <WiFi.h>
#include <cstring>
#include <ArduinoJson.h>
#include <Preferences.h>
#include "parse.h" // validNodeId()

#define LED_WIFI 16
#define LED_RGB_R 13
#define LED_RGB_G 14
#define LED_RGB_B 18
#define LED_INDOOR 19
#define LED_OUTDOOR 25 // v1 moved it off 21: keep 21/22 free for I2C

#define LED_FREQ 5000
#define LED_RES 8

// Stale threshold — nodes report every 5 min, so 6 min gives 1 min slack.
#define STALE_MS 360000UL
// Blink cadence + timing.
#define BLINK_INTERVAL_MS 60000UL // blink the missing node numbers once per minute
#define BLINK_ON_MS 200           // each blink: 200 ms bright
#define BLINK_OFF_MS 200          // 200 ms dim between blinks
#define BLINK_GAP_MS 600          // 600 ms dim between node numbers

// Sensor-dead double-blink: two quick flashes, then a long pause, repeating.
#define DBL_ON_MS 150
#define DBL_OFF_MS 150
#define DBL_PAUSE_MS 1000

#define DUTY_FULL 255
#define DUTY_DIM 64 // quarter brightness — a node in the zone is stale

#define MAX_TRACKED_NODES 8 // matches the gateway's ESP-NOW peer table

// NVS keys for the tracked-node list (namespace "climate", shared with
// the Wi-Fi config). The list is saved when a node is added, loaded on boot.
// MACs live under "led_mac0".."led_mac7" (new in #63 — the old
// "led_node*" keys held node IDs only, which cannot be mapped back to
// a MAC, so a list saved before this change is ignored and rebuilt
// as nodes report, within 5 min).
#define NVS_NAMESPACE "climate"
#define NVS_COUNT_KEY "led_count"
// Node IDs live under "led_node0".."led_node7".

// A tracked device, keyed by MAC (issue #63, D10). The nodeId is kept
// for the forget lookup and for logging; the display number and zone
// come from the Pi's display mapping.
struct TrackedNode
{
    uint8_t mac[6];
    char nodeId[16];
    unsigned long lastMs;  // last report (millis)
    bool sensorOk;         // false if the last payload had NaN readings
    uint8_t displayNumber; // Pi-assigned (0 = none — gateway sensor, or mapping not yet received)
    bool indoor;           // zone, from the mapping or the nodeId prefix fallback
};

static TrackedNode nodes[MAX_TRACKED_NODES];
static uint8_t nodeCount = 0;

// The Pi-assigned display mapping (issue #63, D10): MAC -> number + zone.
// Received as retained MQTT on homeclimate/gateway/display.
struct DisplayEntry
{
    uint8_t mac[6];
    uint8_t number;
    bool indoor;
    bool used;
};

static DisplayEntry displayMap[MAX_TRACKED_NODES];

enum class BlinkPhase
{
    IDLE,
    ON,
    OFF,
    GAP,
    DBL // sensor-dead double-blink (continuous)
};

struct ZoneBlink
{
    BlinkPhase phase;
    unsigned long phaseStartMs;
    unsigned long lastSeqMs; // start of the last blink sequence
    uint8_t missing[MAX_TRACKED_NODES];
    uint8_t missingCount;
    uint8_t nodeIdx;  // which missing node we're blinking
    uint8_t blinkIdx; // which blink within that node's number
};

static ZoneBlink indoorBlink;
static ZoneBlink outdoorBlink;

static void setRgb(uint8_t r, uint8_t g, uint8_t b)
{
    ledcWrite(LED_RGB_R, r);
    ledcWrite(LED_RGB_G, g);
    ledcWrite(LED_RGB_B, b);
}

// Zone of a node ID: true = indoor, false = outdoor. Only called for
// IDs that passed validNodeId(), so the prefix is always one of the two.
// Used as the zone fallback until the Pi's display mapping arrives.
static bool isIndoor(const char *nodeId)
{
    return strncmp(nodeId, "indoor", 6) == 0;
}

// Parse "AA:BB:CC:DD:EE:FF" into 6 bytes. Returns false on bad input.
static bool parseMac(const char *str, uint8_t *mac)
{
    if (str == nullptr || strlen(str) != 17)
        return false;
    for (uint8_t i = 0; i < 6; i++)
    {
        char byteStr[3] = {str[i * 3], str[i * 3 + 1], '\0'};
        char *end = nullptr;
        long v = strtol(byteStr, &end, 16);
        if (end == nullptr || *end != '\0' || v < 0 || v > 255)
            return false;
        if (i < 5 && str[i * 3 + 2] != ':')
            return false;
        mac[i] = (uint8_t)v;
    }
    return true;
}

// Format a MAC as "AA:BB:CC:DD:EE:FF" (for logging / NVS).
static void formatMac(const uint8_t *mac, char *out, size_t outSize)
{
    snprintf(out, outSize, "%02X:%02X:%02X:%02X:%02X:%02X",
             mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
}

// Look up a MAC in the Pi's display mapping. Returns false if unknown.
static bool lookupDisplay(const uint8_t *mac, uint8_t &number, bool &indoor)
{
    for (uint8_t i = 0; i < MAX_TRACKED_NODES; i++)
    {
        if (!displayMap[i].used)
            continue;
        if (memcmp(displayMap[i].mac, mac, 6) != 0)
            continue;
        number = displayMap[i].number;
        indoor = displayMap[i].indoor;
        return true;
    }
    return false;
}

// Apply the display mapping to every tracked node (after the mapping
// arrives, or when a node is first seen).
static void applyDisplayMapping()
{
    for (uint8_t i = 0; i < nodeCount; i++)
    {
        uint8_t number = 0;
        bool indoor = isIndoor(nodes[i].nodeId);
        if (lookupDisplay(nodes[i].mac, number, indoor))
        {
            nodes[i].displayNumber = number;
            nodes[i].indoor = indoor;
        }
        // Not in the mapping yet: keep the nodeId-prefix zone and no
        // number (dim, no blink) until the mapping arrives.
    }
}

void ledsSetDisplayMapping(const char *json)
{
    JsonDocument doc;
    if (deserializeJson(doc, json))
    {
        Serial.println("LEDS: display mapping bad JSON, ignored");
        return;
    }
    // Clear the old mapping, then rebuild it from the array.
    for (uint8_t i = 0; i < MAX_TRACKED_NODES; i++)
        displayMap[i].used = false;
    uint8_t count = 0;
    for (JsonObject entry : doc.as<JsonArray>())
    {
        const char *macStr = entry["mac"];
        uint8_t mac[6];
        if (macStr == nullptr || !parseMac(macStr, mac))
            continue;
        if (count >= MAX_TRACKED_NODES)
            break;
        uint8_t number = entry["number"] | 0;
        const char *type = entry["type"];
        displayMap[count].used = true;
        memcpy(displayMap[count].mac, mac, 6);
        displayMap[count].number = number;
        displayMap[count].indoor = (type != nullptr && strcmp(type, "indoor") == 0);
        count++;
    }
    Serial.printf("LEDS: display mapping loaded (%u devices)\n", count);
    applyDisplayMapping();
}

static void saveTrackedNodes()
{
    Preferences prefs;
    prefs.begin(NVS_NAMESPACE, false); // read-write
    prefs.putUChar(NVS_COUNT_KEY, nodeCount);
    for (uint8_t i = 0; i < nodeCount; i++)
    {
        char macKey[12];
        snprintf(macKey, sizeof(macKey), "led_mac%u", i);
        char macStr[18];
        formatMac(nodes[i].mac, macStr, sizeof(macStr));
        prefs.putString(macKey, macStr);
        char nodeKey[12];
        snprintf(nodeKey, sizeof(nodeKey), "led_node%u", i);
        prefs.putString(nodeKey, nodes[i].nodeId);
    }
    // Clear any stale keys beyond the current list (a node was removed).
    for (uint8_t i = nodeCount; i < MAX_TRACKED_NODES; i++)
    {
        char macKey[12];
        snprintf(macKey, sizeof(macKey), "led_mac%u", i);
        prefs.remove(macKey);
        char nodeKey[12];
        snprintf(nodeKey, sizeof(nodeKey), "led_node%u", i);
        prefs.remove(nodeKey);
    }
    prefs.end();
}

static void loadTrackedNodes()
{
    Preferences prefs;
    prefs.begin(NVS_NAMESPACE, true); // read-only
    uint8_t count = prefs.getUChar(NVS_COUNT_KEY, 0);
    if (count > MAX_TRACKED_NODES)
        count = MAX_TRACKED_NODES;
    unsigned long now = millis();
    for (uint8_t i = 0; i < count; i++)
    {
        char macKey[12];
        snprintf(macKey, sizeof(macKey), "led_mac%u", i);
        String macStr = prefs.getString(macKey, "");
        uint8_t mac[6];
        // No MAC key (a list saved before #63) — that entry cannot be
        // mapped back to a device, so it is skipped and rebuilt when
        // the node next reports.
        if (macStr.length() == 0 || !parseMac(macStr.c_str(), mac))
            continue;
        char nodeKey[12];
        snprintf(nodeKey, sizeof(nodeKey), "led_node%u", i);
        String id = prefs.getString(nodeKey, "");
        if (id.length() == 0 || !validNodeId(id.c_str()))
            continue;
        memcpy(nodes[nodeCount].mac, mac, 6);
        snprintf(nodes[nodeCount].nodeId, sizeof(nodes[nodeCount].nodeId), "%s", id.c_str());
        // Freshness is unknown after a reboot — give every loaded node
        // the full grace window (it will report within 5 min if alive).
        nodes[nodeCount].lastMs = now;
        nodes[nodeCount].sensorOk = true;   // assume OK until it reports otherwise
        nodes[nodeCount].displayNumber = 0; // filled in by applyDisplayMapping
        nodes[nodeCount].indoor = isIndoor(id.c_str());
        nodeCount++;
    }
    prefs.end();
    applyDisplayMapping();
    if (nodeCount > 0)
        Serial.printf("LEDS: loaded %u nodes from NVS\n", nodeCount);
}

void ledsMarkNodeFresh(const uint8_t *mac, bool sensorOk, const char *nodeId)
{
    // Only named indoor/outdoor nodes are tracked — provisional IDs
    // (node-XXXX) are excluded until the node is named.
    if (!validNodeId(nodeId))
        return;
    for (uint8_t i = 0; i < nodeCount; i++)
    {
        if (memcmp(nodes[i].mac, mac, 6) != 0)
            continue;
        // Same device, possibly renamed — update the name in place so
        // no phantom stale entry is left behind (issue #63, D10).
        snprintf(nodes[i].nodeId, sizeof(nodes[i].nodeId), "%s", nodeId);
        nodes[i].lastMs = millis();
        nodes[i].sensorOk = sensorOk;
        uint8_t number = 0;
        bool indoor = isIndoor(nodeId);
        if (lookupDisplay(mac, number, indoor))
        {
            nodes[i].displayNumber = number;
            nodes[i].indoor = indoor;
        }
        return;
    }
    if (nodeCount >= MAX_TRACKED_NODES)
    {
        Serial.printf("LEDS: node table full, ignoring %s\n", nodeId);
        return;
    }
    memcpy(nodes[nodeCount].mac, mac, 6);
    snprintf(nodes[nodeCount].nodeId, sizeof(nodes[nodeCount].nodeId), "%s", nodeId);
    nodes[nodeCount].lastMs = millis();
    nodes[nodeCount].sensorOk = sensorOk;
    nodes[nodeCount].displayNumber = 0;
    nodes[nodeCount].indoor = isIndoor(nodeId);
    uint8_t number = 0;
    bool indoor = isIndoor(nodeId);
    if (lookupDisplay(mac, number, indoor))
    {
        nodes[nodeCount].displayNumber = number;
        nodes[nodeCount].indoor = indoor;
    }
    nodeCount++;
    saveTrackedNodes();
    Serial.printf("LEDS: tracking %s (%u nodes)\n", nodeId, nodeCount);
}

void ledsForgetNode(const char *nodeId)
{
    for (uint8_t i = 0; i < nodeCount; i++)
    {
        if (strcmp(nodes[i].nodeId, nodeId) != 0)
            continue;
        // Shift the rest of the table down over the removed entry.
        for (uint8_t j = i; j + 1 < nodeCount; j++)
            nodes[j] = nodes[j + 1];
        nodeCount--;
        saveTrackedNodes();
        Serial.printf("LEDS: forgot %s (%u nodes)\n", nodeId, nodeCount);
        return;
    }
    Serial.printf("LEDS: forget %s — not tracked, ignored\n", nodeId);
}

// Sensor-dead pattern: two quick flashes, a long pause, repeating —
// continuous while any node in the zone reports a dead sensor.
// Steps: 0 = blink 1 on, 1 = off, 2 = blink 2 on, 3 = pause. Repeats.
static void updateDoubleBlink(int pin, ZoneBlink &b, unsigned long now)
{
    static const unsigned long stepMs[4] = {DBL_ON_MS, DBL_OFF_MS, DBL_ON_MS, DBL_PAUSE_MS};
    if (b.phase != BlinkPhase::DBL)
    {
        b.phase = BlinkPhase::DBL;
        b.blinkIdx = 0; // reused as the step counter
        b.phaseStartMs = now;
        ledcWrite(pin, DUTY_FULL);
        return;
    }
    if (now - b.phaseStartMs < stepMs[b.blinkIdx])
        return; // still in this step
    b.blinkIdx = (b.blinkIdx + 1) % 4;
    b.phaseStartMs = now;
    ledcWrite(pin, (b.blinkIdx == 0 || b.blinkIdx == 2) ? DUTY_FULL : DUTY_DIM);
}

// Drive one zone LED: off (no known nodes), full (all fresh), or dim
// with a once-per-minute blink of the missing node numbers.
static void updateZoneLed(int pin, bool indoor, ZoneBlink &b, unsigned long now)
{
    uint8_t known = 0;
    uint8_t stale = 0;
    uint8_t sensorDead = 0;
    for (uint8_t i = 0; i < nodeCount; i++)
    {
        if (nodes[i].indoor != indoor)
            continue;
        known++;
        // A silent node is stale whatever its last sensor state was;
        // sensor-dead only applies while the node is still reporting.
        if (now - nodes[i].lastMs > STALE_MS)
            stale++;
        else if (!nodes[i].sensorOk)
            sensorDead++;
    }
    if (known == 0)
    {
        ledcWrite(pin, 0);
        b.phase = BlinkPhase::IDLE;
        return;
    }
    if (sensorDead > 0)
    {
        updateDoubleBlink(pin, b, now);
        return;
    }
    if (stale == 0)
    {
        ledcWrite(pin, DUTY_FULL);
        b.phase = BlinkPhase::IDLE;
        return;
    }

    // At least one node in the zone is stale: dim base, blink the missing
    // node numbers once per minute.
    switch (b.phase)
    {
    case BlinkPhase::IDLE:
        ledcWrite(pin, DUTY_DIM);
        if (now - b.lastSeqMs >= BLINK_INTERVAL_MS)
        {
            // Build the missing-node list from the Pi-assigned display
            // numbers (issue #63, D10). A device with no number — the
            // gateway's own sensor, or one whose mapping has not
            // arrived yet — is skipped: dim, no blink.
            b.missingCount = 0;
            for (uint8_t i = 0; i < nodeCount; i++)
            {
                if (nodes[i].indoor != indoor)
                    continue;
                if (now - nodes[i].lastMs <= STALE_MS)
                    continue;
                uint8_t num = nodes[i].displayNumber;
                if (num == 0)
                    continue;
                b.missing[b.missingCount++] = num;
            }
            if (b.missingCount == 0)
                return; // only unnumbered nodes stale — dim, no blink
            b.nodeIdx = 0;
            b.blinkIdx = 0;
            b.phase = BlinkPhase::ON;
            b.phaseStartMs = now;
            b.lastSeqMs = now;
            ledcWrite(pin, DUTY_FULL);
        }
        break;
    case BlinkPhase::ON:
        if (now - b.phaseStartMs >= BLINK_ON_MS)
        {
            b.phase = BlinkPhase::OFF;
            b.phaseStartMs = now;
            ledcWrite(pin, DUTY_DIM);
        }
        break;
    case BlinkPhase::OFF:
        if (now - b.phaseStartMs >= BLINK_OFF_MS)
        {
            b.blinkIdx++;
            if (b.blinkIdx < b.missing[b.nodeIdx])
            {
                b.phase = BlinkPhase::ON;
                b.phaseStartMs = now;
                ledcWrite(pin, DUTY_FULL);
            }
            else
            {
                b.nodeIdx++;
                b.blinkIdx = 0;
                if (b.nodeIdx < b.missingCount)
                {
                    b.phase = BlinkPhase::GAP;
                    b.phaseStartMs = now;
                    // LED stays dim through the gap.
                }
                else
                {
                    b.phase = BlinkPhase::IDLE;
                    ledcWrite(pin, DUTY_DIM);
                }
            }
        }
        break;
    case BlinkPhase::GAP:
        if (now - b.phaseStartMs >= BLINK_GAP_MS)
        {
            b.phase = BlinkPhase::ON;
            b.phaseStartMs = now;
            ledcWrite(pin, DUTY_FULL);
        }
        break;
    default: // leaving double-blink mode — reset to IDLE
        b.phase = BlinkPhase::IDLE;
        ledcWrite(pin, DUTY_DIM);
        break;
    }
}

void ledsSetup()
{
    pinMode(LED_WIFI, OUTPUT);
    ledcAttach(LED_RGB_R, LED_FREQ, LED_RES);
    ledcAttach(LED_RGB_G, LED_FREQ, LED_RES);
    ledcAttach(LED_RGB_B, LED_FREQ, LED_RES);
    ledcAttach(LED_INDOOR, LED_FREQ, LED_RES);
    ledcAttach(LED_OUTDOOR, LED_FREQ, LED_RES);
    digitalWrite(LED_WIFI, LOW);
    ledcWrite(LED_INDOOR, 0);
    ledcWrite(LED_OUTDOOR, 0);
    setRgb(0, 0, 0); // off until the first verdict arrives
    indoorBlink.phase = BlinkPhase::IDLE;
    indoorBlink.lastSeqMs = 0;
    outdoorBlink.phase = BlinkPhase::IDLE;
    outdoorBlink.lastSeqMs = 0;
    loadTrackedNodes();
}

void ledsLoop()
{
    digitalWrite(LED_WIFI, WiFi.status() == WL_CONNECTED ? HIGH : LOW);
    unsigned long now = millis();
    updateZoneLed(LED_INDOOR, true, indoorBlink, now);
    updateZoneLed(LED_OUTDOOR, false, outdoorBlink, now);
}

void ledsSetVerdict(bool open)
{
    if (open)
        setRgb(0, 180, 0); // green
    else
        setRgb(200, 0, 0); // red
}
