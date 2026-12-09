#pragma once
#include <Arduino.h>
#include "payload.h" // SensorPayload

// Store-and-forward buffer (issue #82). Readings that cannot publish
// because MQTT is down wait in a RAM ring buffer and drain
// oldest-first when MQTT returns. Each entry keeps its receipt
// millis(); at drain the gateway sends age_s (seconds between
// receipt and drain) and the Pi computes the true timestamp from
// its own clock — the gateway needs no wall-clock time.

// Publishes a reading now if MQTT is up; buffers it for drain if not.
// Used by both the ESP-NOW receive path and the gateway's own sensor.
void publishOrBuffer(const SensorPayload &pkt, const uint8_t mac[6]);

// Call from loop(): drains a few buffered readings when MQTT is up,
// paced so the loop (beacon, LEDs, sensor) never stalls.
void bufferLoop();

// Readings currently waiting in the buffer.
int bufferCount();