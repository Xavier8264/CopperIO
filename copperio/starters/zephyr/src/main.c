#include <zephyr/drivers/gpio.h>
#include <zephyr/kernel.h>
#include <zephyr/sys/printk.h>

struct line {
	const char *part;
	struct gpio_dt_spec pin;
};

#define LINE(node) {DT_PROP(node, label), GPIO_DT_SPEC_GET(node, gpios)},
#define LINES(path) COND_CODE_1(DT_NODE_EXISTS(path), (DT_FOREACH_CHILD(path, LINE)), ())

static const struct line leds[] = {LINES(DT_PATH(board_leds)) {0}};
static const struct line buttons[] = {LINES(DT_PATH(board_buttons)) {0}};
static bool pressed[ARRAY_SIZE(buttons)];

int main(void)
{
	printk("self-test\n");
	for (const struct line *led = leds; led->part; led++) {
		printk("LED %s\n", led->part);
		gpio_pin_configure_dt(&led->pin, GPIO_OUTPUT_ACTIVE);
		k_msleep(300);
		gpio_pin_set_dt(&led->pin, 0);
	}
	for (const struct line *button = buttons; button->part; button++) {
		gpio_pin_configure_dt(&button->pin, GPIO_INPUT);
	}
	printk("ready\n");
	for (;; k_msleep(20)) {
		for (int i = 0; buttons[i].part; i++) {
			if (gpio_pin_get_dt(&buttons[i].pin) != pressed[i]) {
				pressed[i] = !pressed[i];
				printk("%s %s\n", buttons[i].part, pressed[i] ? "pressed" : "released");
			}
		}
	}
}
