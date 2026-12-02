#pragma once
#include "config.h"

// Onboard LED (NodeMCU ESP-32S, GPIO 2) — visual status indicator.
// The NodeMCU-32S onboard LED is active-LOW: LOW = on, HIGH = off.
// (If your board's LED doesn't light, swap these two.)
// GPIO 2 is a strapping pin, but it's only sampled at reset; we only
// drive it after boot, and on reboot the pin resets to input (LED off),
// so it can't affect booting.
#define NODE_LED_PIN 2
#define LED_ON LOW
#define LED_OFF HIGH

// OTA mode (issue #19): join home Wi-Fi, announce ota_ready to the
// gateway (the gateway clears the queued command on it, so it won't
// re-fire after we reboot), then download the firmware from url with
// HTTPUpdate and reboot into it. Never returns — reboots on Wi-Fi
// failure, on download failure, or after a successful update
// (HTTPUpdate auto-reboots). Called from setup() instead of sleeping.
void runOtaMode(const NodeConfig &cfg, const char *url);