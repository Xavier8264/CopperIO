# Routing benchmark

KiCad's demo boards with every track and via removed, then routed by CopperIO with a limit of 180 seconds a board.
Errors are counted by KiCad's own DRC under each board's own rules. "Before" is the board as its author drew it.

| Board | Layers | Pads | Open after | Errors before | Errors after | Seconds |
|---|---|---|---|---|---|---|
| ecc83-pp | 2 | 33 | 0 | 0 | 0 | 2 |
| pic_programmer | 2 | 247 | 0 | 0 | 0 | 11 |
| complex_hierarchy | 2 | 165 | 0 | 0 | 0 | 8 |
| flat_hierarchy | 2 | 247 | 0 | 0 | 0 | 16 |
| interf_u | 2 | 379 | 9 | 2 | 0 | 214 |
| sonde xilinx | 2 | 108 | 0 | 0 | 0 | 3 |
| carte_test | 2 | 282 | 0 | 0 | 88 | 82 |
| multichannel_mixer | 2 | 327 | 1 | 12 | 454 | 116 |
| StickHub | 2 | 278 | 5 | 0 | 0 | 188 |
