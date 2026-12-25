import time

import hardware
from machine import I2C, Pin

print("self-test")
for part, pin, active_high in hardware.LEDS:
    print("LED", part)
    led = Pin(pin, Pin.OUT, value=active_high)
    time.sleep_ms(300)
    led.value(not active_high)
if hardware.I2C:
    sda, scl = hardware.I2C
    for address in I2C(hardware.I2C_BLOCK, sda=Pin(sda), scl=Pin(scl)).scan():
        print("I2C", hex(address))
buttons = [(part, Pin(pin, Pin.IN, None if active_high else Pin.PULL_UP), active_high)
           for part, pin, active_high in hardware.BUTTONS]
pressed = [False] * len(buttons)
print("ready")
while True:
    for i, (part, pin, active_high) in enumerate(buttons):
        if (pin.value() == active_high) != pressed[i]:
            pressed[i] = not pressed[i]
            print(part, "pressed" if pressed[i] else "released")
    time.sleep_ms(20)
