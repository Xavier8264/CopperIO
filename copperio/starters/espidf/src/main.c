#include <stdio.h>
#include "hardware.h"
#include "driver/i2c_master.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

static void scan_i2c(void) {
#if defined(BOARD_SDA) && !defined(EMULATED)
  i2c_master_bus_handle_t bus;
  i2c_master_bus_config_t config = {.i2c_port = -1, .sda_io_num = BOARD_SDA, .scl_io_num = BOARD_SCL,
                                    .clk_source = I2C_CLK_SRC_DEFAULT, .glitch_ignore_cnt = 7};
  ESP_ERROR_CHECK(i2c_new_master_bus(&config, &bus));
  for (int address = 8; address < 120; address++) {
    esp_err_t answer = i2c_master_probe(bus, address, 50);
    if (answer == ESP_OK) printf("I2C 0x%02X\n", address);
    if (answer == ESP_ERR_TIMEOUT) {
      printf("I2C is stuck low, or has no pull-ups\n");
      break;
    }
  }
#endif
}

void app_main(void) {
  printf("self-test\n");
  for (const board_line_t *led = BOARD_LEDS; led->part; led++) {
    printf("LED %s\n", led->part);
    gpio_reset_pin(led->pin);
    gpio_set_direction(led->pin, GPIO_MODE_OUTPUT);
    gpio_set_level(led->pin, led->active_high);
    vTaskDelay(pdMS_TO_TICKS(300));
    gpio_set_level(led->pin, !led->active_high);
  }
  scan_i2c();
  bool pressed[sizeof(BOARD_BUTTONS) / sizeof(board_line_t)] = {0};
  for (const board_line_t *button = BOARD_BUTTONS; button->part; button++) {
    gpio_reset_pin(button->pin);
    gpio_set_direction(button->pin, GPIO_MODE_INPUT);
    gpio_set_pull_mode(button->pin, button->active_high ? GPIO_PULLDOWN_ONLY : GPIO_PULLUP_ONLY);
  }
  printf("ready\n");
  for (;; vTaskDelay(pdMS_TO_TICKS(20))) {
    for (int i = 0; BOARD_BUTTONS[i].part; i++) {
      if ((gpio_get_level(BOARD_BUTTONS[i].pin) == BOARD_BUTTONS[i].active_high) != pressed[i]) {
        pressed[i] = !pressed[i];
        printf("%s %s\n", BOARD_BUTTONS[i].part, pressed[i] ? "pressed" : "released");
      }
    }
  }
}
