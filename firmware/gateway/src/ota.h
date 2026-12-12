#pragma once
#include <Arduino.h>

// Gateway firmware updates. ElegantOTA (issue #22) serves the manual
// upload page at http://<gateway-ip>/update and stays as the recovery
// path. Issue #57 adds Pi-triggered downloads: the dashboard sends a
// command, and the gateway downloads gateway.bin from the Pi itself.
void otaSetup();

// Handles web requests and any pending Pi-triggered update; call every
// loop iteration, after bufferLoop().
void otaLoop();

// Queues a Pi-triggered update. It starts on the next otaLoop() pass
// when the reading buffer is empty; if readings are waiting, it stays
// pending in RAM and starts automatically after they drain (#57).
void queueGatewayUpdate(const char *url, const char *version);
