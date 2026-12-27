# Fault benchmark

| Set | Caught |
|---|---|
| Second held-back set, first run | **7 of 31** (KiCad alone 6) |
| First held-back set, first run | **13 of 25** (KiCad alone 8) |
| Second held-back set, now | **26 of 31** (KiCad alone 6) |
| First held-back set, now | **25 of 25** (KiCad alone 8) |
| Known faults | **48 of 49** (KiCad alone 19) |

Only the two first runs say anything about a new mistake, and they say that most get past these checks. Each set was written for a board the checks had not seen, from published lists of common mistakes, and run before the checks were changed for it: at commit 4c054a6 for the first set and 7d5d42b for the second. Nine rules written for the misses of the first set caught nothing more in the second. The other lines are regression tests, because the checks were then improved with those very faults. CopperIO's authors chose all three sets. What rules miss is why a design also needs its datasheet rules (`chips` in the spec), the simulations and an independent review; none of those is scored here.

Each fault is put alone into a copy of a clean board, and counts as caught only when a new finding names a part or net at fault. Known faults also need the right code. One surge protection fault is in the clean board too, so there the finding itself counts. The clean boards give: `board/` 0 errors, 41 warnings; `sensor/` 0 errors, 33 warnings; `charger/` 0 errors, 62 warnings. False alarms on published boards are in [REAL_BOARDS.md](REAL_BOARDS.md). Run this yourself with `python benchmark/run.py`.

## Second held-back set

| Fault | Stage | CopperIO | KiCad alone |
|---|---|---|---|
| Charge current set to 5 A instead of 0.5 A | schematic | caught: chip_rule | no |
| Battery connector wired backwards | schematic | **missed** | no |
| Converter's feedback resistors swapped | schematic | caught: feedback_voltage | no |
| Converter's output capacitor 100 nF instead of 22 uF | schematic | caught: regulator_output | no |
| Converter's enable pin tied to ground | schematic | caught: switched_off | no |
| Converter's inductor 2.2 mH instead of 2.2 uH | schematic | caught: inductor_value | no |
| Flash supplied straight from the battery | schematic | **missed** | no |
| Flash chip select has no pull-up | schematic | caught: chip_rule | no |
| Processor strapped to its bootloader | schematic | caught: chip_rule | no |
| Reset held low | schematic | caught: chip_rule, switched_off | no |
| Transmit wired to transmit on the RS-485 chip | schematic | caught: uart_crossed | no |
| RS-485 A and B swapped at the connector | schematic | **missed** | no |
| RS-485 termination 120k instead of 120 | schematic | caught: bus_termination | no |
| RS-485 driver enable tied low, so it never sends | schematic | caught: switched_off | no |
| No surge protection on the RS-485 lines | schematic | caught: no_surge_protection | no |
| Debug clock and data swapped | schematic | caught: wrong_pin | no |
| Op-amp inputs swapped | schematic | caught: positive_feedback | no |
| Temperature filter a million times too slow | schematic | **missed** | no |
| Thermistor has no resistor to divide against | schematic | caught: thermistor_divider | no |
| 8 MHz crystal on the 32 kHz oscillator pins | schematic | caught: crystal_pins | no |
| Processor's analog supply left open | schematic | caught: no_decoupling, power_pin_not_driven | yes |
| Button shorts the 3.3 V rail to ground | schematic | caught: switch_shorts_supply | no |
| P-channel transistor in a low-side switch | schematic | caught: transistor_backwards | no |
| Charger's status LED reversed | schematic | caught: led_reversed | no |
| Converter's inductor 20 mm from its chip | layout | caught: clearance, shorting_items, solder_mask_bridge, track_dangling, unconnected_items | yes |
| Feedback resistors far from the converter | layout | caught: track_dangling, unconnected_items | yes |
| Battery track 0.15 mm wide | layout | **missed** | no |
| Open via in a small solder pad | layout | caught: clearance, hole_clearance | yes |
| Battery connector opens into the board | layout | caught: connector_inside | no |
| Ground pour cut in two by a slot | layout | caught: unconnected_items, via_dangling | yes |
| Fast signal under the crystal | layout | caught: clearance, track_under_crystal, unconnected_items | yes |

## First held-back set

| Fault | Stage | CopperIO | KiCad alone |
|---|---|---|---|
| LED resistor not wired to its LED | schematic | caught: led_without_resistor | no |
| Sensor supplied from 5 V instead of 3.3 V | schematic | caught: logic_level | no |
| One of the processor's decoupling capacitors left out | schematic | caught: shared_decoupling | no |
| Regulator output capacitor left out | schematic | caught: regulator_output | no |
| Reset pull-up left out | schematic | caught: chip_rule | no |
| Sensor's mode-select input left floating | schematic | caught: pin_not_connected, pin_not_driven | yes |
| Sensor's address input left floating | schematic | caught: pin_not_connected | yes |
| LED resistor 22 ohm instead of 1k | schematic | caught: led_current | no |
| MOSI and MISO swapped at the programming header | schematic | caught: crossed_pair | no |
| Clock on the wrong processor pin | schematic | caught: wrong_pin | no |
| 5 V processor talking to a 3.3 V sensor | schematic | caught: logic_level | no |
| Chip ground pin not connected | schematic | caught: pin_not_connected, power_pin_not_driven | yes |
| Power and ground swapped at the programming header | schematic | caught: supply_reversed | no |
| Crystal load capacitors 18 nF instead of 18 pF | schematic | caught: crystal_load | no |
| I2C pull-ups 470k instead of 4.7k | schematic | caught: i2c_weak_pullup | no |
| Analog reference shorted to ground | schematic | caught: reference_grounded | no |
| Regulator input fed from its own output | schematic | caught: regulator_loop | no |
| Processor drawn on a footprint with too few pads | schematic | caught: pin_without_pad | no |
| No surge protection on the USB connector | schematic | caught: no_surge_protection | no |
| Hand-drawn footprint with pads 0.2 mm out of place | layout | caught: clearance, shorting_items, silk_over_copper, starved_thermal, unconnected_items | yes |
| Crystal placed 20 mm from its chip | layout | caught: crystal_far, unconnected_items | yes |
| Decoupling capacitor on the far side of the board | layout | caught: clearance, courtyards_overlap, decoupling_far, shorting_items, silk_over_copper, solder_mask_bridge, unconnected_items | yes |
| Buried via the factory does not make as standard | layout | caught: via_dangling | yes |
| Clock track 60 mm longer than it needs to be | layout | caught: track_detour | no |
| Sensor rotated half a turn after routing | layout | caught: clearance, shorting_items, silk_over_copper, silk_overlap, solder_mask_bridge, unconnected_items | yes |

## Known faults

| Fault | Stage | CopperIO | KiCad alone |
|---|---|---|---|
| USB-C CC pull-downs missing | schematic | caught: usb_c_cc_open | no |
| USB-C CC pins joined | schematic | caught: usb_c_cc_joined | no |
| USB-C CC resistor 56k instead of 5.1k | schematic | caught: usb_c_cc_value | no |
| LED across the supply with no resistor | schematic | caught: diode_short | no |
| LED reversed | schematic | caught: led_reversed | no |
| Transistor gate left undriven | schematic | caught: floating_gate | no |
| Transistor gate floats at reset | schematic | caught: gate_without_pull | no |
| I2C pull-ups missing | schematic | caught: i2c_without_pullup | no |
| I2C pulled up to 5 V on 3.3 V chips | schematic | caught: logic_level | no |
| Enable pin left floating | schematic | caught: chip_rule, pin_not_connected, pin_not_driven | yes |
| Enable pin has no reset delay | schematic | caught: chip_rule | no |
| Sensor has no decoupling at all | schematic | caught: no_decoupling | no |
| Regulator input has no capacitor | schematic | caught: no_decoupling | no |
| Electrolytic capacitor reversed | schematic | caught: capacitor_reversed | no |
| Capacitor rated below its rail | schematic | caught: capacitor_voltage | no |
| Flyback diode reversed | schematic | caught: diode_short | no |
| Sensor supply pin left open | schematic | caught: pin_not_connected, power_pin_not_driven | yes |
| Regulator output tied to its input | schematic | caught: pin_to_pin | yes |
| 5 V regulator fitted on the 3.3 V rail | schematic | caught: regulator_voltage | no |
| SDA and SCL swapped at the sensor | schematic | caught: crossed_pair | no |
| USB D+ and D- swapped | schematic | caught: crossed_pair | no |
| LED resistor 1 ohm instead of 1k | schematic | caught: led_current | no |
| Transistor drawn with drain and source swapped | schematic | caught: transistor_backwards | no |
| Connection never routed | layout | caught: unconnected_items | yes |
| Track below the factory's width | layout | caught: track_width | yes |
| Two nets shorted by a track | layout | caught: shorting_items | yes |
| Track 0.05 mm from a pad of another net | layout | caught: clearance | yes |
| Via hole too small to drill | layout | caught: drill_out_of_range | yes |
| Via with almost no copper ring | layout | caught: annular_width, via_diameter | yes |
| Track running off the board edge | layout | caught: copper_edge_clearance | yes |
| Two parts on top of each other | layout | caught: courtyards_overlap | yes |
| Ground pour never filled | layout | caught: stale_pour, unconnected_items | yes |
| Pour not refilled after an edit | layout | caught: stale_pour | no |
| Board outline left open | layout | caught: invalid_outline | yes |
| Part on the schematic missing from the board | layout | caught: missing_footprint | yes |
| Board wired differently from the schematic | layout | caught: net_conflict | yes |
| Decoupling capacitor far from its chip | layout | caught: decoupling_far | no |
| USB connector facing into the board | layout | caught: connector_inside | no |
| USB connector 1 mm too far from the board edge | layout | caught: connector_inside | no |
| Ground removed under the USB pair | layout | caught: pair_without_ground | no |
| USB pair 6 mm out of length | layout | caught: pair_skew | no |
| Silkscreen text over a pad | layout | caught: silk_over_copper | yes |
| Silkscreen text too small to print | layout | caught: text_height | yes |
| Mounting hole smaller than the factory drills | layout | caught: drill_out_of_range | no |
| Holes drilled into each other | layout | caught: hole_to_hole | no |
| No solder mask between fine-pitch pads | layout | caught: solder_mask_bridge | yes |
| Antenna over the ground pour | layout | caught: items_not_allowed | yes |
| Mains voltage 0.2 mm from logic | layout | caught: clearance | no |
| Power track too thin for its current | layout | **missed** | no |
