#include "mqtt.h"
#include <WiFi.h>
#include <PubSubClient.h>
#include <ArduinoJson.h>
#include "espnow.h" // espnowSend() - forward cmd messages to nodes
#include "leds.h"
#include "ota.h" // queueGatewayUpdate() - Pi-triggered update (#57)

#define BROKER_IP "192.168.0.104"
#define BROKER_PORT 1883
#define CLIENT_ID "climate-gateway"
#define CMD_TOPIC "homeclimate/cmd/#"
#define DISPLAY_TOPIC "homeclimate/gateway/display"
#define REC_TOPIC "homeclimate/recommendation"
#define GW_CMD_TOPIC "homeclimate/gateway/cmd"

static WiFiClient wifiClient;
static PubSubClient client(wifiClient);
static unsigned long lastReconnectAttempt = 0;

static void onMqttMessage(char *topic, byte *payload, unsigned int length)
{
    String t = String(topic);

    if (t == REC_TOPIC)
    {
        char buf[512];
        unsigned int n = length < sizeof(buf) - 1 ? length : sizeof(buf) - 1;
        memcpy(buf, payload, n);
        buf[n] = '\0';
        // The verdict value is "OPEN" or "CLOSED" (uppercase, quoted).
        // The reasons use lowercase "open", so the quoted match is unambiguous.
        ledsSetVerdict(strstr(buf, "\"OPEN\"") != nullptr);
        return;
    }

    if (t == GW_CMD_TOPIC)
    {
        char buf[192];
        unsigned int n = length < sizeof(buf) - 1 ? length : sizeof(buf) - 1;
        memcpy(buf, payload, n);
        buf[n] = '\0';
        JsonDocument doc;

        if (deserializeJson(doc, buf))
        {
            Serial.println("GWCMD: bad JSON, ignored");
            return;
        }

        if (doc["ota"] | false)
        {
            queueGatewayUpdate(doc["url"], doc["version"]);
            return;
        }

        const char *forgetId = doc["forget"];

        if (forgetId == nullptr || forgetId[0] == '\0')
        {
            Serial.println("GWCMD: no known key, ignored");
            return;
        }

        ledsForgetNode(forgetId);
        return;
    }

    if (t == DISPLAY_TOPIC)
    {
        char buf[1024];
        unsigned int n = length < sizeof(buf) - 1 ? length : sizeof(buf) - 1;
        memcpy(buf, payload, n);
        buf[n] = '\0';
        ledsSetDisplayMapping(buf);
        return;
    }

    // Topic: homeclimate/cmd/<node-id> — queue it; the node is asleep most
    // of the time, so the gateway forwards it on the node's next reading.
    const String prefix = "homeclimate/cmd/";

    if (!t.startsWith(prefix))
        return;
    String nodeId = t.substring(prefix.length());
    Serial.printf("CMD for %s: %u bytes\n", nodeId.c_str(), length);
    queueCommand(nodeId, payload, length);
}

static bool reconnect()
{
    if (client.connect(CLIENT_ID))
    {
        Serial.println("MQTT connected");
        client.subscribe(CMD_TOPIC);
        client.subscribe(REC_TOPIC);
        client.subscribe(GW_CMD_TOPIC);
        client.subscribe(DISPLAY_TOPIC);
        Serial.println("Subscribed: cmd/#, recommendation, gateway/cmd, gateway/display");
        return true;
    }
    Serial.printf("MQTT connect failed, rc=%d\n", client.state());
    return false;
}

void mqttSetup()
{
    client.setServer(BROKER_IP, BROKER_PORT);
    client.setCallback(onMqttMessage);
    client.setBufferSize(1024); // default 256 is too small for the display mapping
    reconnect();
}

void mqttLoop()
{
    if (!client.connected())
    {
        unsigned long now = millis();
        if (now - lastReconnectAttempt >= 5000)
        {
            lastReconnectAttempt = now;
            reconnect();
        }
        return;
    }
    client.loop();
}

bool mqttPublish(const String &topic, const String &payload)
{
    if (!client.connected())
        return false;
    return client.publish(topic.c_str(), payload.c_str());
}
