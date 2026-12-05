#pragma once
#include <Arduino.h>
#include "payload.h"

// A rename command received in the downlink window (issue #21):
// {"rename": {"node_id": "...", "node_name": "..."}}. Filled by
// sendPayload; main.cpp applies it (saveConfig + reboot).
struct RenameCmd
{
    char node_id[16];   // new node_id, e.g. "indoor1"
    char node_name[32]; // new node_name, e.g. "Back porch"
    bool present;       // true if a valid rename arrived
};

// Result of a sendPayload call (issue #56, Module 1).
struct SendResult
{
    bool delivered;  // true if the gateway MAC-ACKed the packet
    bool ota;        // true if the gateway sent us an OTA command
    uint8_t channel; // the channel the packet went out on (0 if not delivered)
    bool confirmed;  // true if the channel was confirmed by a beacon this cycle
    String gw_mac;   // gateway MAC learned from a beacon this cycle
                     // (issue #56, Module 2); empty string if unchanged
};

// Sends the payload to the gateway by ESP-NOW unicast (MAC from NVS).
// channel: the channel to send on. 0 = unknown — scan channels 1-13
//   (send once per channel) until a MAC-ACK arrives; the working channel
//   is returned in result.channel (save it to NVS).
// channelConfirmed: true if the stored channel was already confirmed by
//   a beacon. If false, the send waits up to 5 s for a beacon after a
//   successful delivery and adopts the beacon's channel (issue #56 fix).
// storedChannel: the channel in NVS (0 if none). If the scan finds no
//   gateway, the send listens for a beacon on this channel (issue #56,
//   Module 2) to learn a replacement gateway's MAC + channel.
// On a known channel, retries up to 3 times on no MAC-ACK, then gives up
// — the node sleeps regardless. After a delivery, listens 2 s for a
// downlink command. result.ota is true if an OTA command arrived; a
// rename command is reported via renameOut (present = true).
// If a new gateway MAC was learned from a beacon, it is returned in
// result.gw_mac (save it to NVS).
SendResult sendPayload(const SensorPayload &pkt, const String &gwMacStr, uint8_t channel, bool channelConfirmed, uint8_t storedChannel, char *urlOut, size_t urlOutLen, RenameCmd *renameOut);

// Sends a JSON status message (e.g. ota_ready) to the gateway by ESP-NOW.
// channel: the channel to send on (must be known — the caller learns it
// first). Same 3-attempt MAC-ACK retry. Returns true if delivered.
bool sendStatus(const String &gwMacStr, uint8_t channel, const String &json);
