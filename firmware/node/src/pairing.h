#pragma once
#include "config.h"

// Pairing mode (issue #21): scan channels 1-13 for the gateway beacon,
// store the gateway MAC + channel in NVS, announce to the gateway.
// Updates cfg.gw_mac, cfg.esp_channel, and cfg.channel_confirmed on
// success (the channel comes from the beacon's channel field, so it is
// confirmed by definition — issue #56, Module 3). Returns true if paired,
// false on timeout (the caller keeps the old MAC and proceeds normally).
bool runPairingMode(NodeConfig &cfg);
