#pragma once
#include <Arduino.h>

struct SensorReading
{
    float temp_c;
    float humidity;
    char model[8]; // "DHT22" or "DHT11", "" if unknown
    bool ok;
};

// DHT sensor power control (GPIO power-switch, issue #75).
// The sensor's VCC is wired to this pin instead of 3V3, so the
// firmware can power-cycle a stuck sensor. A DHT22 draws ~1.5 mA,
// well within a GPIO's source capability. GPIO 16 is free on the
// node (not a strapping pin, not I2C, not the battery ADC).
#define DHT_POWER_PIN 16

// Powers the sensor on. Call before any read — the sensor needs
// ~1.5 s to settle after power-up before it answers.
void sensorPowerOn();

// Powers the sensor off and parks the DATA pin so it cannot
// back-power the sensor through its protection diodes.
void sensorPowerOff(uint8_t dataPin);

// Off for 1 s, then back on. Resets a sensor whose internal state
// machine is wedged (re-detection alone cannot fix that).
void sensorPowerCycle(uint8_t dataPin);

// Reads the DHT sensor on the given pin. Auto-detects DHT22 vs DHT11 on
// first use (and re-detects after 3 failed wakes, for hot-swaps). Returns
// ok=false with NaN values if the sensor doesn't answer.
SensorReading readSensor(uint8_t pin);