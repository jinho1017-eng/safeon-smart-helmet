#include <Wire.h>
#include <Adafruit_VL53L0X.h>
#include <Adafruit_ADXL345_U.h>
#include <BluetoothSerial.h>
#include <esp_system.h>
#include <freertos/FreeRTOS.h>
#include <freertos/queue.h>
#include <freertos/task.h>
#include <math.h>

#if !defined(CONFIG_BT_ENABLED) || !defined(CONFIG_BLUEDROID_ENABLED) || !defined(CONFIG_BT_SPP_ENABLED)
#error This sketch requires the original ESP32 with Bluetooth Classic SPP (ESP32 Dev Module).
#endif

// ---- Unit identity: the ONLY line that differs between Helmet_Node and Helmet_Node_002 ----
// 1 -> helmet_id "H-001", Bluetooth name "HELMET-001"; 2 -> "H-002" / "HELMET-002".
#ifndef HELMET_UNIT
#define HELMET_UNIT 2
#endif
static_assert(HELMET_UNIT >= 1 && HELMET_UNIT <= 9, "HELMET_UNIT must be a single digit 1..9");
#define HELMET_STR_(x) #x
#define HELMET_STR(x) HELMET_STR_(x)
constexpr char HELMET_ID[] = "H-00" HELMET_STR(HELMET_UNIT);
constexpr char BLUETOOTH_NAME[] = "HELMET-00" HELMET_STR(HELMET_UNIT);

// Same expansion-board wiring as ESP32_확장보드_연결위치.png.
// Header order: outer S -> middle V -> inner G (nearest the ESP32).
// Set V to 3.3V. ADXL345 CS=3.3V, SDO=GND. Power the ESP32 USB from a 5V power bank.
constexpr int SDA_PIN = 21;
constexpr int SCL_PIN = 22;
constexpr uint32_t I2C_FREQUENCY_HZ = 100000;
constexpr uint16_t I2C_TIMEOUT_MS = 30;
constexpr int PAIR_RESET_PIN = 0;  // BOOT button on this ESP32 Dev Module.
constexpr uint8_t TOF_ADDRESS = 0x29;
constexpr uint8_t ACCEL_ADDRESS = 0x53;
constexpr uint32_t TELEMETRY_MS = 100;
constexpr uint32_t FIFO_POLL_MS = 5;
constexpr uint32_t RANGE_POLL_MS = 10;

Adafruit_VL53L0X tof;
BluetoothSerial SerialBT;
struct BluetoothFrame {
  char text[640];
  uint16_t length;
  uint32_t createdAt;
};
QueueHandle_t bluetoothQueue = nullptr;
bool bluetoothReady = false;
bool pairResetHeld = false;
bool pairResetPending = false;
uint32_t pairResetStartedAt = 0;
bool tofReady = false;
bool accelReady = false;
bool distanceValid = false;
uint16_t distanceMm = 0;
uint8_t distanceStatus = 255;
uint32_t lastDistanceAt = 0;
uint32_t lastRangePoll = 0;
uint32_t lastFifoPoll = 0;
uint32_t lastTransmit = 0;
uint32_t lastRetry = 0;
uint32_t sequenceNumber = 0;
char bootId[9];

float ax = 0, ay = 0, az = 0;
float previousX = 0, previousY = 0, previousZ = 0;
float firstX = 0, firstY = 0, firstZ = 0;
bool havePrevious = false;
uint16_t windowSamples = 0;
float windowPeak = 0;
float windowMotion = 0;
bool windowGap = true;
bool windowSaturated = false;

void handlePairReset() {
  const bool pressed = digitalRead(PAIR_RESET_PIN) == LOW;
  if (pressed) {
    if (!pairResetHeld) {
      pairResetHeld = true;
      pairResetStartedAt = millis();
    }
    if (!pairResetPending && static_cast<uint32_t>(millis() - pairResetStartedAt) >= 3000) {
      pairResetPending = true;
      Serial.println("[BT] Release BOOT to clear this ESP32's pairing records and restart.");
    }
    return;
  }
  if (pairResetPending) {
    Serial.println("[BT] Clearing pairing records...");
    if (bluetoothReady) {
      SerialBT.disconnect();
      SerialBT.deleteAllBondedDevices();
      delay(500);  // Bond removal is asynchronous.
    }
    Serial.printf("[BT] Restarting. Remove %s in Windows and pair again.\n", BLUETOOTH_NAME);
    delay(250);
    // GPIO0 must be HIGH when restarting, otherwise the chip enters download mode.
    if (digitalRead(PAIR_RESET_PIN) == HIGH) ESP.restart();
    return;
  }
  pairResetHeld = false;
}

void bluetoothSender(void *) {
  BluetoothFrame frame;
  for (;;) {
    if (xQueueReceive(bluetoothQueue, &frame, portMAX_DELAY) != pdTRUE) continue;
    if (!SerialBT.hasClient() || static_cast<uint32_t>(millis() - frame.createdAt) > 250) continue;
    SerialBT.write(reinterpret_cast<const uint8_t *>(frame.text), frame.length);
    // Waiting for transport capacity happens here, never in the sensor loop.
    // Together with the one-slot queue this bounds the application backlog.
    SerialBT.flush();
    while (SerialBT.available()) SerialBT.read();
  }
}

bool readDeviceRegisters(uint8_t address, uint8_t reg, uint8_t *bytes, size_t count) {
  for (uint8_t attempt = 0; attempt < 3; ++attempt) {
    Wire.beginTransmission(address);
    Wire.write(reg);
    if (Wire.endTransmission(true) == 0 &&
        Wire.requestFrom(address, count, true) == count &&
        static_cast<size_t>(Wire.available()) == count) {
      for (size_t i = 0; i < count; ++i) bytes[i] = static_cast<uint8_t>(Wire.read());
      return true;
    }
    while (Wire.available() > 0) Wire.read();
    windowGap = true;  // An uncertain FIFO read must break stillness timing.
    if (attempt < 2) delay(2);
  }
  return false;
}

bool readRegisters(uint8_t reg, uint8_t *bytes, size_t count) {
  return readDeviceRegisters(ACCEL_ADDRESS, reg, bytes, count);
}

bool writeRegister(uint8_t reg, uint8_t value) {
  for (uint8_t attempt = 0; attempt < 3; ++attempt) {
    Wire.beginTransmission(ACCEL_ADDRESS);
    Wire.write(reg);
    Wire.write(value);
    if (Wire.endTransmission() == 0) return true;
    windowGap = true;
    if (attempt < 2) delay(2);
  }
  return false;
}

void initializeMissingSensors() {
  if (!tofReady) {
    uint8_t model = 0;
    if (readDeviceRegisters(TOF_ADDRESS, 0xC0, &model, 1) && model == 0xEE) {
      tofReady = tof.begin(TOF_ADDRESS, false, &Wire) && tof.startRangeContinuous(100);
    }
    distanceValid = false;
    lastDistanceAt = millis();
    Serial.printf("[INIT] VL53L0X: %s\n", tofReady ? "READY" : "NOT_READY");
  }
  if (!accelReady) {
    uint8_t id = 0;
    if (readRegisters(ADXL345_REG_DEVID, &id, 1) && id == 0xE5) {
      // Standby -> full resolution +/-16g -> 200Hz -> stream FIFO -> measurement.
      bool configured = writeRegister(ADXL345_REG_POWER_CTL, 0x00) &&
                        writeRegister(ADXL345_REG_DATA_FORMAT, 0x0B) &&
                        writeRegister(ADXL345_REG_BW_RATE, 0x0B) &&
                        writeRegister(ADXL345_REG_FIFO_CTL, 0x00) &&
                        writeRegister(ADXL345_REG_FIFO_CTL, 0x90) &&
                        writeRegister(ADXL345_REG_POWER_CTL, 0x08);
      uint8_t format = 0, rate = 0, power = 0, fifo = 0;
      configured = configured && readRegisters(ADXL345_REG_DATA_FORMAT, &format, 1) &&
                   readRegisters(ADXL345_REG_BW_RATE, &rate, 1) &&
                   readRegisters(ADXL345_REG_POWER_CTL, &power, 1) &&
                   readRegisters(ADXL345_REG_FIFO_CTL, &fifo, 1);
      accelReady = configured && (format & 0xEF) == 0x0B &&
                   rate == 0x0B && power == 0x08 && fifo == 0x90;
      havePrevious = false;
      windowGap = true;
    }
    Serial.printf("[INIT] ADXL345: %s ID=0x%02X\n", accelReady ? "READY" : "NOT_READY", id);
  }
  Wire.setClock(I2C_FREQUENCY_HZ);
  Wire.setTimeOut(I2C_TIMEOUT_MS);
}

void pollDistance(uint32_t now) {
  if (!tofReady || now - lastRangePoll < RANGE_POLL_MS) return;
  lastRangePoll = now;
  if (tof.isRangeComplete()) {
    if (tof.Status != VL53L0X_ERROR_NONE) {
      tofReady = false;
      distanceValid = false;
      return;
    }
    uint16_t value = tof.readRangeResult();
    bool apiOK = tof.Status == VL53L0X_ERROR_NONE;
    distanceStatus = apiOK ? tof.readRangeStatus() : 255;
    distanceValid = apiOK && distanceStatus == 0 && value != 0xFFFF;
    distanceMm = value;
    lastDistanceAt = millis();
    if (!apiOK) tofReady = false;
  }
  if (static_cast<uint32_t>(millis() - lastDistanceAt) > 500) {
    distanceValid = false;
    tofReady = false;  // Restart ranging if a powered sensor stops reporting.
  }
}

void drainAcceleration(uint32_t now) {
  if (!accelReady || now - lastFifoPoll < FIFO_POLL_MS) return;
  lastFifoPoll = now;
  uint8_t status = 0;
  if (!readRegisters(ADXL345_REG_FIFO_STATUS, &status, 1)) {
    accelReady = false;
    windowGap = true;
    havePrevious = false;
    return;
  }
  uint8_t entries = status & 0x3F;
  if (entries >= 32) windowGap = true;  // Buffer full: continuity is uncertain.
  if (entries > 32) entries = 32;
  for (uint8_t i = 0; i < entries; ++i) {
    uint8_t b[6];
    if (!readRegisters(ADXL345_REG_DATAX0, b, 6)) {
      accelReady = false;
      windowGap = true;
      havePrevious = false;
      break;
    }
    int16_t rawX = static_cast<int16_t>(static_cast<uint16_t>(b[0]) | (static_cast<uint16_t>(b[1]) << 8));
    int16_t rawY = static_cast<int16_t>(static_cast<uint16_t>(b[2]) | (static_cast<uint16_t>(b[3]) << 8));
    int16_t rawZ = static_cast<int16_t>(static_cast<uint16_t>(b[4]) | (static_cast<uint16_t>(b[5]) << 8));
    ax = rawX * ADXL345_MG2G_MULTIPLIER;
    ay = rawY * ADXL345_MG2G_MULTIPLIER;
    az = rawZ * ADXL345_MG2G_MULTIPLIER;
    if (windowSamples == 0) { firstX = ax; firstY = ay; firstZ = az; }
    float total = sqrtf(ax * ax + ay * ay + az * az);
    windowPeak = fmaxf(windowPeak, total);
    if (havePrevious) {
      float dx = ax - previousX, dy = ay - previousY, dz = az - previousZ;
      windowMotion = fmaxf(windowMotion, sqrtf(dx * dx + dy * dy + dz * dz));
    }
    float dx = ax - firstX, dy = ay - firstY, dz = az - firstZ;
    windowMotion = fmaxf(windowMotion, sqrtf(dx * dx + dy * dy + dz * dz));
    previousX = ax; previousY = ay; previousZ = az;
    havePrevious = true;
    if (abs(rawX) >= 4000 || abs(rawY) >= 4000 || abs(rawZ) >= 4000) windowSaturated = true;
    ++windowSamples;
  }
}

void transmit(uint32_t now) {
  if (now - lastTransmit < TELEMETRY_MS) return;
  bool accelValid = windowSamples > 0;
  if (now - lastTransmit > 250) windowGap = true;
  char distanceText[16], axesText[100], peakText[20], motionText[20];
  if (distanceValid && now - lastDistanceAt <= 500) snprintf(distanceText, sizeof(distanceText), "%u", distanceMm);
  else snprintf(distanceText, sizeof(distanceText), "null");
  if (accelValid) {
    snprintf(axesText, sizeof(axesText), "\"ax_g\":%.4f,\"ay_g\":%.4f,\"az_g\":%.4f", ax, ay, az);
    snprintf(peakText, sizeof(peakText), "%.4f", windowPeak);
    snprintf(motionText, sizeof(motionText), "%.4f", windowMotion);
  } else {
    snprintf(axesText, sizeof(axesText), "\"ax_g\":null,\"ay_g\":null,\"az_g\":null");
    snprintf(peakText, sizeof(peakText), "null");
    snprintf(motionText, sizeof(motionText), "null");
  }
  BluetoothFrame frame;
  const int length = snprintf(frame.text, sizeof(frame.text), "{\"type\":\"telemetry\",\"v\":1,\"helmet_id\":\"%s\",\"boot_id\":\"%s\","
                "\"seq\":%lu,\"uptime_ms\":%lu,\"distance_mm\":%s,\"distance_valid\":%s,"
                "\"distance_status\":%u,\"accel_valid\":%s,%s,\"peak_g\":%s,\"motion_g\":%s,"
                "\"accel_samples\":%u,\"accel_gap\":%s,\"saturated\":%s}\n",
                HELMET_ID, bootId, static_cast<unsigned long>(sequenceNumber++), static_cast<unsigned long>(now),
                distanceText, (distanceValid && now - lastDistanceAt <= 500) ? "true" : "false", distanceStatus,
                accelValid ? "true" : "false", axesText, peakText, motionText, windowSamples,
                windowGap ? "true" : "false", windowSaturated ? "true" : "false");
  if (length <= 0 || static_cast<size_t>(length) >= sizeof(frame.text)) {
    windowGap = true;
    lastTransmit = millis();
    return;
  }
  frame.length = static_cast<uint16_t>(length);
  frame.createdAt = millis();
  Serial.write(reinterpret_cast<const uint8_t *>(frame.text), frame.length);
  if (bluetoothReady && SerialBT.hasClient()) xQueueOverwrite(bluetoothQueue, &frame);
  lastTransmit = millis();
  windowSamples = 0;
  windowPeak = 0;
  windowMotion = 0;
  windowGap = false;
  windowSaturated = false;
}

void setup() {
  Serial.begin(115200);
  pinMode(PAIR_RESET_PIN, INPUT_PULLUP);
  delay(1500);
  snprintf(bootId, sizeof(bootId), "%08lx", static_cast<unsigned long>(esp_random()));
  if (!Wire.begin(SDA_PIN, SCL_PIN, I2C_FREQUENCY_HZ)) {
    Serial.println("I2C initialization failed");
    while (true) delay(1000);
  }
  Wire.setTimeOut(I2C_TIMEOUT_MS);
  initializeMissingSensors();
  bluetoothQueue = xQueueCreate(1, sizeof(BluetoothFrame));
  if (bluetoothQueue) {
    SerialBT.enableSSP(false, false);  // Headless device: Windows performs pairing.
    // Core 3.3.12 rejects a CFM_REQ event when no confirmation callback exists.
    // This device has no display/keyboard, so explicitly accept its SSP request.
    SerialBT.onConfirmRequest([](uint32_t number) {
      Serial.printf("[BT] Pairing confirmation %06lu accepted on ESP32.\n", static_cast<unsigned long>(number));
      SerialBT.confirmReply(true);
    });
    SerialBT.onAuthComplete([](boolean success) {
      Serial.printf("[BT] PAIRING_%s\n", success ? "SUCCESS" : "FAILED");
    });
    SerialBT.register_callback([](esp_spp_cb_event_t event, esp_spp_cb_param_t *) {
      if (event == ESP_SPP_SRV_OPEN_EVT) Serial.println("[BT] DATA_LINK_CONNECTED");
      else if (event == ESP_SPP_CLOSE_EVT) Serial.println("[BT] DATA_LINK_DISCONNECTED");
    });
    bluetoothReady = SerialBT.begin(BLUETOOTH_NAME, false, true);
    if (bluetoothReady && xTaskCreate(bluetoothSender, "helmet_bt", 4096, nullptr, 1, nullptr) != pdPASS) {
      bluetoothReady = false;
      SerialBT.end();
    }
    if (!bluetoothReady) {
      vQueueDelete(bluetoothQueue);
      bluetoothQueue = nullptr;
    }
  }
  Serial.printf("[BT] %s name=%s helmet_id=%s (Bluetooth Classic SPP, PAIR_FIX_V2)\n",
                bluetoothReady ? "READY" : "FAILED", BLUETOOTH_NAME, HELMET_ID);
  Serial.println("[BT] To reset pairing: while RUNNING, hold BOOT for 3s, then RELEASE. Do not hold during power-on.");
  lastTransmit = millis();
  lastRetry = millis();
}

void loop() {
  handlePairReset();
  uint32_t now = millis();
  drainAcceleration(now);
  pollDistance(now);
  if ((!tofReady || !accelReady) && now - lastRetry >= 5000) {
    lastRetry = now;
    initializeMissingSensors();
  }
  drainAcceleration(millis());
  transmit(millis());
  delay(1);
}
