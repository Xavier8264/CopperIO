# CopperIO

Design and verify circuit boards with your own AI assistant. CopperIO is a free, open source, headless tool on top of
KiCad: it gives an assistant the tools to go from a brief to factory files, and it checks the work with code instead of
taking the assistant's word for it.

![RP2040 board placed and routed by CopperIO](docs/rp2040.jpg)

*The board in [examples/rp2040.json](examples/rp2040.json): 40 parts on two layers, placed and routed by CopperIO, with
no errors in KiCad's design rule check. `check` still warns about its USB pair (uneven lengths, gaps in the ground
below) and about silkscreen close to pads. The board predates the check of sockets against the board edge: its USB
socket sits 1 mm too far in, which `check` now reports as an error. It has not been built.*

## What it does

| Step | Tools |
|---|---|
| A plan in plain words, as a block diagram you approve | `plan` |
| Facts for the checks, with looked-up sources | `spec` |
| Real parts, live stock and prices, new parts from a datasheet | `search_parts` `search_library` `pinout` `create_part` `bom` |
| Schematic, placement, routing, silkscreen | `schematic` `place` `route` `improve` `silkscreen` `view` |
| Checks: KiCad ERC and DRC, factory limits, circuit and layout mistakes, parts | `check` `dismiss` `review` |
| Simulation: circuit, power, copper, heat | `simulate_circuit` `simulate_power` `simulate_copper` `simulate_heat` |
| Case round the board, with fit checks: STEP, STL, DXF | `make_case` `view_case` |
| Firmware from the board's wiring: build, run on an emulated chip, flash | `make_firmware` `build_firmware` `run_firmware` `flash_firmware` |
| Factory files for JLCPCB and PCBWay, panels | `export_factory` `panelize` |
| Existing designs: KiCad, Altium, EAGLE, Fusion, EasyEDA, PADS, P-CAD | `import_design` |
| Approval and history | `status` `approve` `versions` `diff_versions` `restore_version` `undo` `redo` |

Everything is an ordinary KiCad project. Open it in KiCad at any time, change it, and carry on.

## Plan first

You do not need to know circuits. Before anything is drawn, CopperIO shows you a page with a block diagram of what the
board will do, the questions only you can answer, and every guess it made, marked as one. Then code holds the design to
what you approved:

- Every box must be in the schematic, and nothing that is not in the plan. Linked boxes must really be connected, at the
  planned voltage, and the board must fit the planned size.
- "If you hit the E-stop, the motors lose power but the controller stays on" is simulated on the finished circuit.
  Behavior that depends on firmware is listed as untested.
- A departure cannot be dismissed. The design changes, or you are shown what is different and asked again.

It checks that two boxes share a signal, not that every wire between them is there: of 11 wiring mistakes put into a
170-part motor controller it caught 9, and missed two about one unconnected servo signal among several.

## How it keeps the assistant honest

No tool can promise that an AI never makes things up. CopperIO is built so that made-up facts do not pass as checked ones:

- KiCad and CopperIO's own rules decide whether a check passes. The assistant cannot mark one as passed.
- A number from a datasheet needs the document, the page and the exact words. CopperIO opens the document, looks them up and
  checks that they hold that number.
- Pin names of a new part are refused when they are not in its datasheet. Part numbers are compared with the live catalogue.
- `check` tests each chip against rules from its datasheet, CopperIO's own and those the assistant adds with quotes. Chips
  without any are listed.
- What could not be confirmed is listed as `unverified`, and a check that could not run as `not_run`. Neither counts as a pass.
- Each step waits until you approve the one before. Where the client supports it, the question goes to you directly.
- Factory files are marked `DRAFT` until the board has passed every check and simulation, had an independent review, and
  you have signed it off.

A clean report means those checks passed. It does not mean the board works: look it over and build a prototype.

## Measured

- [Fault benchmark](benchmark/RESULTS.md): mistakes put into working boards. Of 31 the checks had not seen, on a board they
  had not seen, CopperIO caught 7 and KiCad alone 6; of 25 on an earlier board, 13 and 8. The checks were then improved
  and now catch 51 of those 56, but a new kind of mistake will often get past them. Have every design reviewed.
- [Torture-test board](benchmark/torture): 150 parts with voltage, current and temperature sensing, designed with CopperIO
  so a real one can be measured against [predictions](benchmark/torture/predictions.json) made beforehand. It has not been
  built yet. Of 42 new mistakes put into it, the checks caught 14 at first, the simulations 6 more and KiCad alone 11.
- [False alarms](benchmark/REAL_BOARDS.md): what the checks said about boards other people published.
- [Routing benchmark](benchmark/ROUTING.md): KiCad's demo boards with their tracks removed, routed again and improved.

These also show where CopperIO falls short.

## Install

You need KiCad 9, 10 or 11 (11 is tested with its first release candidate) and an assistant that speaks MCP, such as
Claude Code, Claude Desktop, Cursor or VS Code.

**Linux**, using the system's Python so that it finds KiCad:

```sh
pipx install --system-site-packages "copperio[case,firmware] @ git+https://github.com/Xavier8264/CopperIO"
claude mcp add copperio -- copperio
```

**Windows**, using the Python that comes with KiCad:

```powershell
$py = "C:\Program Files\KiCad\10.0\bin\python.exe"
& $py -m pip install --user "copperio[case,firmware] @ git+https://github.com/Xavier8264/CopperIO"
claude mcp add copperio -- $py -m copperio
```

**macOS** with KiCad 11 and Python 3.11 or newer:

```sh
pipx install "copperio[case,firmware] @ git+https://github.com/Xavier8264/CopperIO"
claude mcp add copperio -- copperio
```

**Anything else**, including KiCad 9 and 10 on macOS, whose Python is too old, with Docker:

```sh
docker build -t copperio "https://github.com/Xavier8264/CopperIO.git"
claude mcp add copperio -- docker run -i --rm -v "$PWD:/work" copperio
```

`case` and `firmware` are optional extras for the tools of those names. Cases also need KiCad's 3D models
(`kicad-packages3d` on Debian and Ubuntu).

For other clients, add the same command to their MCP settings:

```json
{"mcpServers": {"copperio": {"command": "copperio"}}}
```

Then ask, for example: *Design a USB-C temperature logger with an RP2040, 50 x 32 mm, for JLCPCB.* Or: *Check the board in
this folder.*

Every tool is also a command: `copperio check my-board`, `copperio route my-board`, `copperio --help`.

## Check boards on GitHub

```yaml
- uses: actions/checkout@v4
- uses: Xavier8264/CopperIO@main
  with: {projects: hardware/my-board, fab: jlcpcb}
```

It runs the KiCad version the boards were last saved with: 9, 10 or 11.

## Limits

- Schematics connect parts by net labels, not drawn wires.
- The router suits boards of a few hundred pads. Dense ones can end with open connections, which it names with the reason;
  `improve` keeps working on them and closes most.
- Differential pairs run side by side but are not length matched; `check` reports the difference.
- `search_parts` covers JLCPCB/LCSC, and Mouser with a `MOUSER_API_KEY`.
- EAGLE and PADS imports need KiCad 10 or 11. On KiCad 11 an imported board can lose teardrops; the import says so.
- The tests run on Linux with KiCad 9, 10 and 11, on Windows with KiCad 10 and on a Mac with KiCad 11. The Docker image and
  the chip emulators have not been tried on a Mac.
- The rules in `check` miss new kinds of mistake: 24 of 31 on the last hidden set. Datasheet rules in `chips` and a review
  by a person cover what they miss.
- Nobody has built a board, printed a case or flashed a chip made with CopperIO yet.

CopperIO was inspired by [Cuprio](https://cuprio.dev), a hosted product. It is not connected with it and shares no code.

## License

GPL-3.0-or-later, because it links KiCad's `pcbnew` on KiCad 9 and 10.
