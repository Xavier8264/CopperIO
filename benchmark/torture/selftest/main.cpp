// Self-test of the torture-test board. SW3 steps through: heaters off, heater 1, heater 2, both.
// Every 10 seconds it prints what the board measures beside what CopperIO predicted for that state.
#include <initializer_list>
#include "hardware.h"
#include "predicted.h"

// The RP2040's own float routines turn a missing reading (NAN) into infinity, so tests use isfinite.
static const float WARM_LIMIT = 90;
static const uint8_t MONITORS[] = {0x40, 0x41, 0x45};
static const float SHUNTS[] = {0.020f, 0.020f, 0.100f};
static int state = 0;
static uint32_t since = 0, printed = 0;

static bool command(uint8_t address, std::initializer_list<uint8_t> bytes) {
#ifdef EMULATED
  return false;
#else
  BOARD_I2C.beginTransmission(address);
  for (uint8_t byte : bytes) BOARD_I2C.write(byte);
  return BOARD_I2C.endTransmission() == 0;
#endif
}

static bool receive(uint8_t address, uint8_t *bytes, size_t count) {
  if (BOARD_I2C.requestFrom(address, count) != count) return false;
  for (size_t i = 0; i < count; i++) bytes[i] = BOARD_I2C.read();
  return true;
}

static float word_at(uint8_t address, uint8_t where, float unit) {
  uint8_t b[2];
  if (!command(address, {where}) || !receive(address, b, 2)) return NAN;
  return int16_t(b[0] << 8 | b[1]) * unit;
}

static float converter(int channel) {
  uint16_t setup = 0x8383 | (4 + channel) << 12;  // one reading, 4.096 V range, 128 per second
  if (!command(0x4B, {1, uint8_t(setup >> 8), uint8_t(setup)})) return NAN;
  delay(12);
  return word_at(0x4B, 0, 125e-6f);
}

static float thermistor(float volts, float reference) {
  float ohms = 10e3f * volts / (reference - volts);
  return 1 / (1 / 298.15f + log(ohms / 10e3f) / 3380) - 273.15f;
}

static float room() {
  uint8_t b[6];
  if (!command(0x44, {0xFD})) return NAN;
  delay(10);
  return receive(0x44, b, 6) ? -45 + 175 * (b[0] << 8 | b[1]) / 65535.0f : NAN;
}

static String wide(float value) {
  String text = isfinite(value) ? String(value, 3) : String("-");
  while (text.length() < 10) text = " " + text;
  return text;
}

static void show(String name, float measured, float predicted, float allowed, const char *unit, bool judge = true) {
  while (name.length() < 24) name += " ";
  const char *verdict = !judge ? "" : !isfinite(measured) ? "NO ANSWER" : fabsf(measured - predicted) <= allowed ? "ok" : "OFF";
  CONSOLE.println(name + wide(measured) + wide(predicted) + " +-" + String(allowed, 3) + " " + unit + "  " + verdict);
}

static void heat(int next) {
  state = next;
  since = millis();
  digitalWrite(board::HEAT1_PIN, state & 1);
  digitalWrite(board::HEAT2_PIN, state >> 1 & 1);
  digitalWrite(board::LED0_PIN, state & 1);
  digitalWrite(board::LED1_PIN, state >> 1 & 1);
}

static bool loops() {
  for (bool level : {true, false, true}) {
    digitalWrite(board::LOOP_OUT_PIN, level);
    delayMicroseconds(50);
    if (digitalRead(board::LOOP_IN_PIN) != level) return false;
  }
  return true;
}

static void report() {
  const Predicted &want = PREDICTED[state];
  float air = room(), minutes = (millis() - since) / 60e3f, warmest = 0;
  bool settled = minutes >= 20;
  CONSOLE.println(String("\n") + want.state + ", " + String(minutes, 1) + " min" +
                  (settled ? "" : " (temperatures are judged after 20)"));
  CONSOLE.println("                          measured predicted");
  static const char *RAILS[] = {"12 V", "5 V", "3.3 V"};
  float supply = NAN;
  for (int i = 0; i < 3; i++) {
    float volts = word_at(MONITORS[i], 2, 1.25e-3f), amps = word_at(MONITORS[i], 1, 2.5e-6f) / SHUNTS[i];
    show(String(RAILS[i]) + " rail", volts, want.volts[i], want.volts[i] * 0.02f, "V");
    show(String(RAILS[i]) + " current", amps, want.amps[i], 0.02f + want.amps[i] * 0.1f, "A", i < 2);
    if (i == 2) supply = volts;
  }
  float reference = converter(0), warm1 = thermistor(converter(1), reference), warm2 = thermistor(converter(2), reference);
  show("reference", reference, want.reference, 0.02f, "V");
  show("amplifier", converter(3), want.amplifier, 0.05f, "V");
  float scale = (isfinite(supply) ? supply : 3.3f) / 4096;
  show("reference by U1", analogRead(board::ADC0_PIN) * scale, want.reference, 0.05f, "V");
  show("filtered PWM by U1", analogRead(board::ADC1_PIN) * scale, want.filter, 0.05f, "V");
  show("5 V by U1", analogRead(board::ADC2_PIN) * scale * 2, want.volts[1], 0.2f, "V");
  show("12 V by U1", analogRead(board::ADC3_PIN) * scale * 122 / 22, want.volts[0], 0.6f, "V");
  float rise[] = {word_at(0x48, 0, 7.8125e-3f), warm1, warm2, word_at(0x49, 0, 7.8125e-3f)};
  static const char *PLACES[] = {"U9 by heater 1", "TH1 by heater 2", "TH2 by converter", "U10 far corner"};
  for (int i = 0; i < 4; i++) {
    if (isfinite(rise[i])) warmest = max(warmest, rise[i]);
    show(String(PLACES[i]) + ", rise", rise[i] - air, want.rise[i], 2 + fabsf(want.rise[i]) * 0.3f, "C", settled);
  }
  CONSOLE.println(String("air by U11 ") + wide(air) + " C, loop LOOP_OUT to LOOP_IN " + (loops() ? "ok" : "BROKEN"));
  if (warmest > WARM_LIMIT) {
    heat(0);
    CONSOLE.println("Too warm: heaters off");
  }
}

void setup() {
  for (int pin : {board::HEAT1_PIN, board::HEAT2_PIN, board::LOOP_OUT_PIN}) {
    pinMode(pin, OUTPUT);
    digitalWrite(pin, LOW);
  }
  board::begin();
  analogReadResolution(12);
  analogWriteFreq(20000);
  analogWriteRange(1000);
  analogWrite(board::DAC_PIN, 500);
  for (uint8_t monitor : MONITORS) command(monitor, {0, 0x47, 0x27});  // averages 64 readings
  heat(0);
}

void loop() {
  static bool held = false;
  bool now = digitalRead(board::USER_PIN) == LOW;
  if (now && !held) {
    heat((state + 1) % 4);
    printed = 0;
  }
  held = now;
  if (!printed || millis() - printed > 10000) {
    printed = millis();
    report();
  }
  delay(20);
}
