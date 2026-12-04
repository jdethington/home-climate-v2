#pragma once
#include <Arduino.h>

// Indication LEDs (same breadboard + wiring as the v1 hub).
// RX (GPIO 2) lives in espnow.cpp — already there, untouched.
//
// Zone LEDs are bright when every known node in the zone is reporting,
// dim + blinking the missing node numbers (once per minute) when one
// is stale (>6 min — one 5-min cycle + 1 min of slack).
//
// Tracking is keyed by device MAC (issue #63, D10): a node that is
// renamed or replaced keeps its identity, so no phantom stale entry.
// The number blinked for a stale node is the Pi-assigned display
// number (homeclimate/gateway/display, retained) — the gateway's own
// sensor has no number and never blinks one.
void ledsSetup();
void ledsLoop();
// Call when a sensor reading arrives — marks that device fresh.
// sensorOk is false when the device's sensor is dead (NaN readings).
// nodeId is kept for the zone fallback (until the Pi's display mapping
// arrives) and for logging.
void ledsMarkNodeFresh(const uint8_t *mac, bool sensorOk, const char *nodeId);
// Call when a recommendation verdict arrives — green OPEN, red CLOSED.
void ledsSetVerdict(bool open);
// Remove a device from LED tracking (user removed it). If it reports
// again, ledsMarkNodeFresh re-adds it automatically.
void ledsForgetNode(const char *nodeId);
// Call when the Pi's display-number mapping arrives (retained MQTT):
// a JSON array of {"mac", "number", "type"} objects.
void ledsSetDisplayMapping(const char *json);