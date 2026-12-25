# Fault benchmark

| Set | Caught |
|---|---|
| Held-back faults, first run | **13 of 25** (KiCad alone 8) |
| Held-back faults, now | **16 of 25** (KiCad alone 8) |
| Known faults | **47 of 48** (KiCad alone 19) |

The first line is the fairest guide to a new mistake. Those faults were written from published lists of common mistakes, for another board, and first run with the checks frozen at commit 4c054a6. Some were then used to improve the checks, so the second line is no longer independent. The checks were developed against the known faults: read that line as a regression test, not a rating. CopperIO's authors chose both sets.

Each fault is put alone into a copy of a clean board, and counts as caught only when a new finding names a part or net at fault. Known faults also need the right code. The clean boards give: `board/` 0 errors, 39 warnings; `sensor/` 0 errors, 31 warnings. False alarms on published boards are in [REAL_BOARDS.md](REAL_BOARDS.md). Run this yourself with `python benchmark/run.py`.

## Held-back faults

| Fault | Stage | CopperIO | KiCad alone |
|---|---|---|---|
| LED resistor not wired to its LED | schematic | caught: led_without_resistor | no |
| Sensor supplied from 5 V instead of 3.3 V | schematic | caught: logic_level | no |
| One of the processor's decoupling capacitors left out | schematic | **missed** | no |
| Regulator output capacitor left out | schematic | **missed** | no |
| Reset pull-up left out | schematic | **missed** | no |
| Sensor's mode-select input left floating | schematic | caught: pin_not_connected, pin_not_driven | yes |
| Sensor's address input left floating | schematic | caught: pin_not_connected | yes |
| LED resistor 22 ohm instead of 1k | schematic | caught: led_current | no |
| MOSI and MISO swapped at the programming header | schematic | caught: crossed_pair | no |
| Clock on the wrong processor pin | schematic | **missed** | no |
| 5 V processor talking to a 3.3 V sensor | schematic | caught: logic_level | no |
| Chip ground pin not connected | schematic | caught: pin_not_connected, power_pin_not_driven | yes |
| Power and ground swapped at the programming header | schematic | caught: supply_reversed | no |
| Crystal load capacitors 18 nF instead of 18 pF | schematic | caught: crystal_load | no |
| I2C pull-ups 470k instead of 4.7k | schematic | **missed** | no |
| Analog reference shorted to ground | schematic | **missed** | no |
| Regulator input fed from its own output | schematic | caught: regulator_loop | no |
| Processor drawn on a footprint with too few pads | schematic | **missed** | no |
| No surge protection on the USB connector | schematic | **missed** | no |
| Hand-drawn footprint with pads 0.2 mm out of place | layout | caught: clearance, shorting_items, silk_over_copper, starved_thermal, unconnected_items | yes |
| Crystal placed 20 mm from its chip | layout | caught: crystal_far, unconnected_items | yes |
| Decoupling capacitor on the far side of the board | layout | caught: clearance, courtyards_overlap, decoupling_far, shorting_items, silk_over_copper, solder_mask_bridge, unconnected_items | yes |
| Buried via the factory does not make as standard | layout | caught: via_dangling | yes |
| Clock track 60 mm longer than it needs to be | layout | **missed** | no |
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
