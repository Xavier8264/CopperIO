# Fault benchmark

CopperIO catches **46 of 48** known faults. KiCad's ERC and DRC with the same project settings catch 19. The clean board gives 0 errors and 39 warnings.

Each fault is put alone into a copy of `board/`. It counts as caught only when a new finding has the right code and names a part or net at fault. The faults were chosen by CopperIO's authors, so read this as a regression test with its gaps shown, not as an independent rating. Run it yourself with `python benchmark/run.py`.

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
| USB D+ and D- swapped | schematic | **missed** | no |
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
