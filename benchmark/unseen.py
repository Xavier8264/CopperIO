"""A second set of faults the checks were not tuned on, written for a third board and first run at commit 7d5d42b. They
follow the sections of https://github.com/azonenberg/pcb-checklist, for each one the board has parts for."""
import faults
from faults import ANY, add_track, copper, shift, without, wiring

from copperio.kicad import MM, pcbnew

start = len(faults.FAULTS)

GND = ["J1.GND", "J1.SHIELD", "R1.2", "R2.2", "U1.2", "C1.2", "C2.2", "R3.2", "J2.2", "U2.GND", "C3.2", "C4.2", "R6.2",
       "U3.VSS", "U3.VSSA", *(f"C{i}.2" for i in range(5, 18)), "R7.2", "Y1.2", "Y1.4", "J5.4", "U4.4", "U5.5", "R10.2",
       "D2.3", "J3.3", "U6.2", "TH1.2", "Q1.S", "R14.2", "SW1.2"]
VBAT = ["U1.3", "C2.1", "J2.1", "U2.VIN", "U2.EN", "C3.1", "J4.1"]
V33 = ["L1.2", "C4.1", "R5.1", "U3.VDD", "U3.VDDA", "U3.VBAT", *(f"C{i}.1" for i in (5, 6, 7, 8, 9, 13, 14, 15)),
       "J5.1", "U4.8", "U4.3", "U4.7", "R8.1", "U5.8", "U6.5", "R11.1", "R15.1"]

wiring("Charge current set to 5 A instead of 0.5 A", ANY, "R3 U1", parts={"R3": {"value": "200"}})
wiring("Battery connector wired backwards", ANY, "J2",
       {"VBAT": [*without(VBAT, "J2.1"), "J2.2"], "GND": [*without(GND, "J2.2"), "J2.1"]})
wiring("Converter's feedback resistors swapped", ANY, "R5 R6 U2 FB",
       parts={"R5": {"value": "100k"}, "R6": {"value": "453k"}})
wiring("Converter's output capacitor 100 nF instead of 22 uF", ANY, "C4 U2 L1", parts={"C4": {"value": "100nF"}})
wiring("Converter's enable pin tied to ground", ANY, "U2",
       {"VBAT": without(VBAT, "U2.EN"), "GND": [*GND, "U2.EN"]})
wiring("Converter's inductor 2.2 mH instead of 2.2 uH", ANY, "L1 U2", parts={"L1": {"value": "2.2mH"}})
wiring("Flash supplied straight from the battery", ANY, "U4",
       {"+3V3": without(V33, "U4.8", "C13.1"), "VBAT": [*VBAT, "U4.8", "C13.1"]})
wiring("Flash chip select has no pull-up", ANY, "U4 R8 FLASH_CS", parts={"R8": None})
wiring("Processor strapped to its bootloader", ANY, "U3 R7 BOOT0",
       {"GND": without(GND, "R7.2"), "+3V3": [*V33, "R7.2"]})
wiring("Reset held low", ANY, "U3 NRST", {"NRST": None, "GND": [*GND, "U3.7", "J5.5", "C10.1"]})
wiring("Transmit wired to transmit on the RS-485 chip", ANY, "UART_TX UART_RX U5 U3",
       {"UART_TX": ["U3.30", "U5.1"], "UART_RX": ["U3.31", "U5.4"]})
wiring("RS-485 A and B swapped at the connector", ANY, "J3 RS485_A RS485_B",
       {"RS485_A": ["U5.6", "R9.1", "D2.1", "J3.2"], "RS485_B": ["U5.7", "R9.2", "D2.2", "J3.1"]})
wiring("RS-485 termination 120k instead of 120", ANY, "R9", parts={"R9": {"value": "120k"}})
wiring("RS-485 driver enable tied low, so it never sends", ANY, "U5",
       {"GND": [*GND, "U5.3"], "RS485_DE": ["U3.29", "U5.2", "R10.1"]})
wiring("No surge protection on the RS-485 lines", ANY, "J3 U5 RS485_A RS485_B", parts={"D2": None})
wiring("Debug clock and data swapped", ANY, "J5 U3 SWDIO SWCLK",
       {"SWDIO": ["U3.37", "J5.2"], "SWCLK": ["U3.34", "J5.3"]})
wiring("Op-amp inputs swapped", ANY, "U6", {"NTC": ["R11.2", "TH1.1", "U6.4"], "TEMP_BUF": ["U6.1", "U6.3", "R12.1"]})
wiring("Temperature filter a million times too slow", ANY, "R12 C16 TEMP", parts={"R12": {"value": "1G"}})
wiring("Thermistor has no resistor to divide against", ANY, "TH1 U6 NTC", parts={"R11": None})
wiring("8 MHz crystal on the 32 kHz oscillator pins", ANY, "Y1 U3 OSC_IN OSC_OUT",
       {"OSC_IN": ["U3.3", "Y1.1", "C11.1"], "OSC_OUT": ["U3.4", "Y1.3", "C12.1"]}, no_connect=["U3.5", "U3.6"])
wiring("Processor's analog supply left open", ANY, "U3", {"+3V3": without(V33, "U3.VDDA", "C8.1"), "VDDA": ["U3.VDDA"]})
wiring("Button shorts the 3.3 V rail to ground", ANY, "SW1", {"+3V3": [*V33, "SW1.1"], "BUTTON": ["R15.2", "C17.1",
                                                                                             "U3.19"]})
wiring("P-channel transistor in a low-side switch", ANY, "Q1",
       parts={"Q1": {"symbol": "Transistor_FET:BSS84", "value": "BSS84"}})
wiring("Charger's status LED reversed", ANY, "D1", {"CHG_LED": ["R4.2", "D1.K"], "STAT": ["D1.A", "U1.1"]})


def part(board, ref):
    return board.FindFootprintByReference(ref)


@copper("Converter's inductor 20 mm from its chip", ANY, "L1 SW U2")
def _(board):
    part(board, "L1").SetPosition(pcbnew.VECTOR2I(part(board, "U2").GetPosition().x + int(20 * MM),
                                                  part(board, "U2").GetPosition().y))


@copper("Feedback resistors far from the converter", ANY, "R5 R6 FB U2")
def _(board):
    for ref in ("R5", "R6"):
        shift(part(board, ref), 0, 15 if part(board, ref).GetPosition().y < 90 * MM else -15)


@copper("Battery track 0.15 mm wide", ANY, "VBAT")
def _(board):
    for track in board.GetTracks():
        if track.GetNetname() == "VBAT" and not isinstance(track, pcbnew.PCB_VIA):
            track.SetWidth(int(0.15 * MM))


@copper("Open via in a small solder pad", ANY, "C13 +3V3 GND")
def _(board):
    via = pcbnew.PCB_VIA(board)
    pad = next(iter(part(board, "C13").Pads()))
    via.SetPosition(pad.GetPosition())
    via.SetWidth(int(0.6 * MM))
    via.SetDrill(int(0.3 * MM))
    via.SetNetCode(pad.GetNetCode())
    board.Add(via)


@copper("Battery connector opens into the board", ANY, "J2")
def _(board):
    part(board, "J2").Rotate(part(board, "J2").GetPosition(), pcbnew.EDA_ANGLE(180, pcbnew.DEGREES_T))


@copper("Ground pour cut in two by a slot", ANY, "GND")
def _(board):
    box = board.GetBoardEdgesBoundingBox()
    middle = box.GetCenter().x
    for layer in (pcbnew.F_Cu, pcbnew.B_Cu):
        zone = pcbnew.ZONE(board)
        zone.SetIsRuleArea(True)
        zone.SetDoNotAllowCopperPour(True)
        for allow in (zone.SetDoNotAllowTracks, zone.SetDoNotAllowVias, zone.SetDoNotAllowPads,
                      zone.SetDoNotAllowFootprints):
            allow(False)
        zone.SetLayer(layer)
        chain = pcbnew.SHAPE_LINE_CHAIN()
        for x, y in ((middle, box.GetTop()), (middle + MM, box.GetTop()), (middle + MM, box.GetBottom()),
                     (middle, box.GetBottom())):
            chain.Append(pcbnew.VECTOR2I(int(x), int(y)))
        chain.SetClosed(True)
        zone.Outline().AddOutline(chain)
        board.Add(zone)
    faults.fill_zones(board)


@copper("Fast signal under the crystal", ANY, "Y1 FLASH_CLK")
def _(board):
    pads = [p.GetPosition() for p in part(board, "Y1").Pads()]
    left, right = min(p.x for p in pads), max(p.x for p in pads)
    y = part(board, "Y1").GetPosition().y - int(0.5 * MM)
    add_track(board, "FLASH_CLK", [pcbnew.VECTOR2I(left, y), pcbnew.VECTOR2I(right, y)], layer=pcbnew.B_Cu)


UNSEEN = faults.FAULTS[start:]
del faults.FAULTS[start:]
