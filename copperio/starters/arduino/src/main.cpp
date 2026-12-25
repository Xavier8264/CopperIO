#include "hardware.h"

static bool pressed[sizeof(board::BUTTONS) / sizeof(board::Line)];

static bool is_pressed(const board::Line &button) { return digitalRead(button.pin) == button.active_high; }

void setup() {
  board::begin();
  delay(1000);
  CONSOLE.println("self-test");
  for (const board::Line *led = board::LEDS; led->part; led++) {
    CONSOLE.print("LED ");
    CONSOLE.println(led->part);
    digitalWrite(led->pin, led->active_high);
    delay(300);
    digitalWrite(led->pin, !led->active_high);
  }
#if defined(BOARD_I2C) && !defined(EMULATED)
  for (uint8_t address = 8; address < 120; address++) {
    BOARD_I2C.beginTransmission(address);
    if (BOARD_I2C.endTransmission() == 0) {
      CONSOLE.print("I2C 0x");
      CONSOLE.println(address, HEX);
    }
  }
#endif
  CONSOLE.println("ready");
}

void loop() {
  for (size_t i = 0; board::BUTTONS[i].part; i++) {
    if (is_pressed(board::BUTTONS[i]) != pressed[i]) {
      pressed[i] = !pressed[i];
      CONSOLE.print(board::BUTTONS[i].part);
      CONSOLE.println(pressed[i] ? " pressed" : " released");
    }
  }
  delay(20);
}
