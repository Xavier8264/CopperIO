"""Faults the checks were not tuned on. They were written from published lists of common mistakes, for another board,
and first run against checks frozen at commit 4c054a6. Any new error or warning on a part or net at fault counts.
Lists: https://jlcpcb.com/blog/electrical-schematic-design-mistakes, https://makezine.com/?p=513595 and
https://applied-ee.github.io/ee-notebook/docs/design-development/schematic-design/early-design-reviews"""
import faults
from faults import ANY, add_track, copper, shift, without, wiring

from copperio.kicad import MM, pcbnew

start = len(faults.FAULTS)

GND = ["J1.GND", "J1.SHIELD", "R1.2", "R2.2", "U1.GND", "C1.2", "C2.2", "U2.GND", "C3.2", "C4.2", "C5.2", "C6.2",
       "C7.2", "Y1.2", "Y1.4", "J2.GND", "U3.GND", "U3.SDO", "C8.2", "D1.K"]
VBUS = ["J1.VBUS", "U1.VI", "C1.1"]
V33 = ["U1.VO", "C2.1", "U2.VCC", "U2.AVCC", "C3.1", "C4.1", "R3.1", "J2.VCC", "U3.VDD", "U3.VDDIO", "U3.CSB", "C8.1",
       "R4.1", "R5.1"]
MCU = ["U2.VCC", "U2.AVCC", "C3.1", "C4.1", "R3.1", "J2.VCC"]

wiring("LED resistor not wired to its LED", ANY, "R6 D1", {"LED_A": ["R6.2"], "LED_K": ["D1.A"]})
wiring("Sensor supplied from 5 V instead of 3.3 V", ANY, "U3",
       {"+3V3": without(V33, "U3.VDD", "U3.VDDIO", "U3.CSB"), "VBUS": [*VBUS, "U3.VDD", "U3.VDDIO", "U3.CSB"]})
wiring("One of the processor's decoupling capacitors left out", ANY, "U2", parts={"C3": None})
wiring("Regulator output capacitor left out", ANY, "U1", parts={"C2": None})
wiring("Reset pull-up left out", ANY, "U2 RESET", parts={"R3": None})
wiring("Sensor's mode-select input left floating", ANY, "U3", {"+3V3": without(V33, "U3.CSB")})
wiring("Sensor's address input left floating", ANY, "U3", {"GND": without(GND, "U3.SDO")})
wiring("LED resistor 22 ohm instead of 1k", ANY, "R6 D1", parts={"R6": {"value": "22"}})
wiring("MOSI and MISO swapped at the programming header", ANY, "MOSI MISO",
       {"MOSI": ["U2.15", "J2.MISO"], "MISO": ["U2.16", "J2.MOSI"]})
wiring("Clock on the wrong processor pin", ANY, "SCK", {"SCK": ["U2.14", "J2.SCK"]}, no_connect=["U2.17"])
wiring("5 V processor talking to a 3.3 V sensor", ANY, "SDA SCL",
       {"+3V3": without(V33, *MCU), "VBUS": [*VBUS, *MCU]})
wiring("Chip ground pin not connected", ANY, "U3", {"GND": without(GND, "U3.GND")})
wiring("Power and ground swapped at the programming header", ANY, "J2",
       {"+3V3": [*without(V33, "J2.VCC"), "J2.GND"], "GND": [*without(GND, "J2.GND"), "J2.VCC"]})
wiring("Crystal load capacitors 18 nF instead of 18 pF", ANY, "C6 C7 Y1",
       parts={"C6": {"value": "18nF"}, "C7": {"value": "18nF"}})
wiring("I2C pull-ups 470k instead of 4.7k", ANY, "SDA SCL R4 R5",
       parts={"R4": {"value": "470k"}, "R5": {"value": "470k"}})
wiring("Analog reference shorted to ground", ANY, "U2", {"GND": [*GND, "U2.AREF", "C5.1"], "AREF": None})
wiring("Regulator input fed from its own output", ANY, "U1",
       {"VBUS": without(VBUS, "U1.VI"), "+3V3": [*V33, "U1.VI"]})
wiring("Processor drawn on a footprint with too few pads", ANY, "U2",
       parts={"U2": {"footprint": "Package_DIP:DIP-28_W7.62mm"}})
wiring("No surge protection on the USB connector", "no_surge_protection", "J1 VBUS")
faults.FAULTS[-1]["standing"] = True  # the clean board lacks it as well


@copper("Hand-drawn footprint with pads 0.2 mm out of place", ANY, "U3")
def _(board):
    for pad in list(board.FindFootprintByReference("U3").Pads())[:4]:
        shift(pad, 0, 0.2)


@copper("Crystal placed 20 mm from its chip", ANY, "Y1")
def _(board):
    shift(board.FindFootprintByReference("Y1"), 20, 0)


@copper("Decoupling capacitor on the far side of the board", ANY, "U3 C8")
def _(board):
    shift(board.FindFootprintByReference("C8"), 0, 18)


@copper("Buried via the factory does not make as standard", ANY, "GND")
def _(board):
    via = faults.via(board)
    kinds = vars(pcbnew)
    via.SetViaType(kinds.get("VIATYPE_BURIED", kinds.get("VIATYPE_BLIND_BURIED")))
    via.SetLayerPair(pcbnew.In1_Cu, pcbnew.In2_Cu)


@copper("Clock track 60 mm longer than it needs to be", ANY, "XTAL1 Y1")
def _(board):
    first = faults.longest(board, "XTAL1").GetStart()
    far = pcbnew.VECTOR2I(first.x, first.y + int(0.1 * MM))
    for _ in range(300):
        add_track(board, "XTAL1", [first, far])


@copper("Sensor rotated half a turn after routing", ANY, "U3")
def _(board):
    sensor = board.FindFootprintByReference("U3")
    sensor.Rotate(sensor.GetPosition(), pcbnew.EDA_ANGLE(180, pcbnew.DEGREES_T))


HELD = faults.FAULTS[start:]
del faults.FAULTS[start:]
