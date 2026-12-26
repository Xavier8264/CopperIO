# Routing benchmark

KiCad's demo boards with every track and via removed, then routed by `route` with a limit of 180 seconds a board, then
worked on by `improve` for up to 5 minutes. `improve` may move resistors, capacitors, diodes and transistors that are
not locked. "Fixed parts" is the same with nothing allowed to move. Errors are counted by KiCad's own DRC under each
board's own rules. Copper is track length in mm plus 3 mm for each via.

| Board | Layers | Pads | Open: route | Open: improve, fixed parts | Open: improve | Errors: author | Errors: improve | Copper: route | Copper: improve | Parts moved |
|---|---|---|---|---|---|---|---|---|---|---|
| ecc83-pp | 2 | 33 | 0 | 0 | 0 | 0 | 0 | 144 | 127 | 5 |
| pic_programmer | 2 | 247 | 0 | 0 | 0 | 0 | 0 | 1396 | 1373 | 4 |
| complex_hierarchy | 2 | 165 | 0 | 0 | 0 | 0 | 0 | 822 | 798 | 17 |
| flat_hierarchy | 2 | 247 | 0 | 0 | 0 | 0 | 0 | 1348 | 1342 | 0 |
| interf_u | 2 | 379 | 15 | 0 | 0 | 2 | 0 | 4858 | 5174 | 0 |
| sonde xilinx | 2 | 108 | 0 | 0 | 0 | 0 | 0 | 473 | 462 | 13 |
| carte_test | 2 | 282 | 0 | 0 | 0 | 0 | 0 | 2230 | 2179 | 2 |
| multichannel_mixer | 2 | 327 | 2 | 0 | 0 | 12 | 0 | 1972 | 1921 | 14 |
| StickHub | 2 | 278 | 6 | 1 | 1 | 0 | 0 | 777 | 872 | 1 |
