import time

import busio
import digitalio
import hardware

print("self-test")
for part, pin, active_high in hardware.LEDS:
    print("LED", part)
    led = digitalio.DigitalInOut(pin)
    led.switch_to_output(value=active_high)
    time.sleep(0.3)
    led.value = not active_high
if hardware.I2C:
    sda, scl = hardware.I2C
    bus = busio.I2C(scl, sda)
    while not bus.try_lock():
        pass
    for address in bus.scan():
        print("I2C", hex(address))
    bus.unlock()
buttons = []
for part, pin, active_high in hardware.BUTTONS:
    button = digitalio.DigitalInOut(pin)
    button.switch_to_input(pull=digitalio.Pull.DOWN if active_high else digitalio.Pull.UP)
    buttons.append((part, button, active_high))
pressed = [False] * len(buttons)
print("ready")
while True:
    for i, (part, button, active_high) in enumerate(buttons):
        if (button.value == active_high) != pressed[i]:
            pressed[i] = not pressed[i]
            print(part, "pressed" if pressed[i] else "released")
    time.sleep(0.02)
