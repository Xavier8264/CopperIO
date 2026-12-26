# False alarms on published boards

The `circuit`, `layout` and `fab` checks were run on 2026-12-25 on KiCad boards published on Zenodo, against
JLCPCB's limits. KiCad's own ERC and DRC were left out. Every remaining error was read by hand against the board's
files; warnings were only sampled, so no false alarm rate is claimed for them. No outside expert or board author has
confirmed any of this.

| Boards | Read | With errors | Errors |
|---|---|---|---|
| First set, before the fixes | 36 of 47 | 28 | 845 |
| First set, after the fixes | 36 of 47 | 14 | 229 |
| New set, first run | 8 of 10 | 3 | 12, of which 2 false, both on one board |
| New set, after fixing those 2 | 8 of 10 | 2 | 10 |

The third line is the fairest: those boards had not been seen when the checks ran. It is a small sample.

What was wrong and is fixed: solder mask bridges reported against pours and unconnected copper; pads at the edge, webs
between pads and holes drawn within one part treated as errors when factories do make them (now warnings); pin names
that list several functions taken for swapped lines; an SPI line taken for I2C; a chip that runs below ground taken for
a reversed supply; and the margin drawing taken for the board edge.

The errors that remain are true of the files: 9 boards in the first set and 1 in the new set have no closed outline, so
layout and factory checks could not run; copper rings under the factory's 0.18 mm; one ESP32 enable pin left floating;
two holes drilled in the same spot; one track 0.18 mm from the edge; one board 870 mm long. The unread files are 11 from
KiCad 10, which KiCad 9 cannot open, 1 more in the new set, and 1 schematic that KiCad rejects as invalid.

Rules added on 2026-12-26 were run on the 41 of these boards that KiCad 9 reads. They gave no new errors and 10 warnings,
on 6 boards. Two more were false and are fixed: a filter coil after a linear regulator taken for a converter's, and a chip's
internal supply taken for a regulator's output. Whether the 10 matter on those boards was not checked, and the boards are no
longer an unseen sample.

First set, 26 projects: [10204134](https://zenodo.org/records/10204134), [1239445](https://zenodo.org/records/1239445), [13353428](https://zenodo.org/records/13353428), [15301738](https://zenodo.org/records/15301738), [17264291](https://zenodo.org/records/17264291), [17295188](https://zenodo.org/records/17295188), [18377393](https://zenodo.org/records/18377393), [18807942](https://zenodo.org/records/18807942), [19023586](https://zenodo.org/records/19023586), [20447994](https://zenodo.org/records/20447994), [22166786](https://zenodo.org/records/22166786), [22667552](https://zenodo.org/records/22667552), [22870262](https://zenodo.org/records/22870262), [22898773](https://zenodo.org/records/22898773), [23073946](https://zenodo.org/records/23073946), [23505172](https://zenodo.org/records/23505172), [23736410](https://zenodo.org/records/23736410), [24319171](https://zenodo.org/records/24319171), [24582407](https://zenodo.org/records/24582407), [25028673](https://zenodo.org/records/25028673), [25096358](https://zenodo.org/records/25096358), [25317162](https://zenodo.org/records/25317162), [25498316](https://zenodo.org/records/25498316), [25523487](https://zenodo.org/records/25523487), [3361756](https://zenodo.org/records/3361756), [5348218](https://zenodo.org/records/5348218).

New set, 9 projects: [14718591](https://zenodo.org/records/14718591), [18098794](https://zenodo.org/records/18098794), [19334593](https://zenodo.org/records/19334593), [23955162](https://zenodo.org/records/23955162), [24194973](https://zenodo.org/records/24194973), [24243978](https://zenodo.org/records/24243978), [24996517](https://zenodo.org/records/24996517), [5055486](https://zenodo.org/records/5055486), [7547739](https://zenodo.org/records/7547739).
