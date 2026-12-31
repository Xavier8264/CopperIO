"""Faults for the torture-test board, written from its netlist before the checks or the simulations had seen the board or
any of these faults. Any new error or warning on a part or net at fault counts."""
import faults
from faults import ANY, copper, fault, shift

from copperio.kicad import MM, pcbnew
from copperio.schematic import current_design, schematic

start = len(faults.FAULTS)


def rewire(name, touches, moves=None, parts=None, left_open=()):
    """moves: {net: pins that join it, leaving any other net}. A part given as None is removed."""
    @fault(name, ANY, touches, "schematic")
    def make(project):
        nets = current_design(project)[1]
        project.pcb.unlink()
        gone = {ref for ref, part in (parts or {}).items() if part is None}
        to = {pin: net for net, pins in (moves or {}).items() for pin in pins}
        joined = {net: [p for p in dict.fromkeys(nets.get(net, []) + pins)
                        if p.split(".")[0] not in gone and to.get(p, net) == net]
                  for net, pins in (moves or {}).items()}
        for net in {n for n, pins in nets.items() if set(pins) & set(left_open)}:
            joined[net] = [p for p in joined.get(net, nets[net]) if p not in left_open]
        schematic(str(project.dir), parts or {}, joined, merge=True)


value = lambda **values: {ref: {"value": v} for ref, v in values.items()}

rewire("Two current monitors on one address", "U4 U6 SDA SCL", {"GND": ["U6.2"]})
rewire("Temperature sensor and converter on one address", "U9 U13 SDA SCL", {"GND": ["U13.1"]})
rewire("Current monitor's sense inputs swapped", "U4 RS1", {"RS1_N": ["U4.10"], "RS1_P": ["U4.9"]})
rewire("Both sense inputs on the same end of the shunt", "U6 RS2", {"RS2_P": ["U6.9"]})
rewire("Current monitor's voltage input left open", "U4", left_open=["U4.8"])
rewire("5 V shunt 20 ohm instead of 20 milliohm", "RS2 5V_M +5V", parts=value(RS2="20"))
rewire("Shunt too large for the monitor's range", "RS2 U6 5V_M +5V", parts=value(RS2="200m"))
rewire("Heater resistors 3.3 ohm instead of 33", "RH1 RH2 HEAT1_D +5V U5", parts=value(RH1="3.3", RH2="3.3"))
rewire("Heater resistors in a 0402 package", "RH1 RH2",
       parts={r: {"footprint": "Resistor_SMD:R_0402_1005Metric"} for r in ("RH1", "RH2")})
rewire("Heater on from power-up: gate pulled up instead of down", "Q2 R17 HEAT1_G", {"+3V3": ["R17.2"]})
rewire("Heater transistor's gate driven through 100 megohm", "Q2 R16 HEAT1_G HEAT1_D", parts=value(R16="100M"))
rewire("Amplifier's feedback resistor missing", "U14 AMP_FB AMP_OUT R27", parts={"R26": None})
rewire("Amplifier gain ten times too high, so its output is stuck at the supply", "U14 R27 AMP_OUT", parts=value(R27="1k"))
rewire("Amplifier supplied from 12 V", "U14 AMP_OUT", {"+12V": ["U14.8"]})
rewire("12 V divider upside down, 9.8 V into the processor", "R33 R34 ADC3 U1", parts=value(R33="22k", R34="100k"))
rewire("5 V divider's lower resistor missing", "R31 R32 ADC2 U1", parts={"R32": None})
rewire("16-bit converter's input on 5 V with a 3.3 V supply", "U13", {"+5V": ["U13.7"]})
rewire("Analog voltage on a pin without a converter", "ADC3 U1", {"ADC3": ["U1.18"]}, left_open=["U1.41"])
rewire("Thermistor's divider resistor 10 ohm instead of 10k", "R22 TH1 NTC1 VREF U12", parts=value(R22="10"))
rewire("Voltage reference's input and output swapped", "U12 VREF", {"+3V3": ["U12.2"], "VREF": ["U12.1"]})
rewire("4 V reference on a 3.3 V supply", "U12 VREF",
       parts={"U12": {"symbol": "Reference_Voltage:REF3040", "value": "REF3040"}})
rewire("Converter's feedback on its switching pin", "U5 5V_RAW SW", {"SW": ["U5.1"]})
rewire("Converter's bootstrap capacitor missing", "U5 BST", parts={"C16": None})
rewire("Converter's inductor 47 nH instead of 4.7 uH", "L1 U5", parts=value(L1="47nH"))
rewire("Reverse-polarity transistor drawn backwards", "Q1 12V_RAW 12V_FUSED",
       {"12V_RAW": ["Q1.5", "Q1.6", "Q1.7", "Q1.8"], "12V_FUSED": ["Q1.1", "Q1.2", "Q1.3"]})
rewire("Surge clamp reversed", "D4 12V_RAW", {"GND": ["D4.1"], "12V_RAW": ["D4.2"]})
rewire("5 V surge clamp on the 12 V input", "D4 12V_RAW", parts=value(D4="SMBJ5.0A"))
rewire("Fuse smaller than the board's current", "F1 12V_FUSED 12V_IN", parts=value(F1="100mA"))
rewire("Diode from the 5 V rail reversed", "D6 VSYS +5V", {"VSYS": ["D6.2"], "+5V": ["D6.1"]})
rewire("3.3 V regulator fed from 12 V", "U7 VSYS D6 +12V", {"+12V": ["D6.2"]})
rewire("Humidity sensor supplied from 5 V", "U11", {"+5V": ["U11.3", "C28.1"]})
rewire("Flash data lines swapped", "U1 U2 QSPI_D0 QSPI_D1", {"QSPI_D0": ["U2.2"], "QSPI_D1": ["U2.5"]})
rewire("Data and clock swapped at the processor", "SDA SCL U1", {"SDA": ["U1.7"], "SCL": ["U1.6"]})


def part(board, ref):
    return board.FindFootprintByReference(ref)


def move_to(board, ref, other, x, y):
    at = part(board, other).GetPosition()
    part(board, ref).SetPosition(pcbnew.VECTOR2I(at.x + int(x * MM), at.y + int(y * MM)))


@copper("Temperature sensor far from the heater it should measure", ANY, "U9")
def _(board):
    move_to(board, "U9", "U10", 5, 0)


@copper("Measured track narrowed to 0.1 mm", ANY, "TRACE")
def _(board):
    for track in board.GetTracks():
        if track.GetNetname() == "TRACE" and not isinstance(track, pcbnew.PCB_VIA):
            track.SetWidth(int(0.1 * MM))


@copper("Heater 1's current through one 0.1 mm neck", ANY, "HEAT1_D +5V")
def _(board):
    for track in board.GetTracks():
        if track.GetNetname() == "HEAT1_D" and not isinstance(track, pcbnew.PCB_VIA):
            track.SetWidth(int(0.1 * MM))
    for zone in list(board.Zones()):
        if zone.GetNetname() == "HEAT1_D":
            board.Delete(zone)


@copper("Converter's input capacitors 15 mm away", ANY, "C17 C18 U5 +12V")
def _(board):
    for ref in ("C17", "C18"):
        shift(part(board, ref), -15, 0)


@copper("Test pad under the processor", ANY, "TP20 U1")
def _(board):
    move_to(board, "TP20", "U1", 0, 4.4)


@copper("Test pad covered by solder mask", ANY, "TP13")
def _(board):
    pad = next(iter(part(board, "TP13").Pads()))
    layers = pad.GetLayerSet()
    layers.RemoveLayer(pcbnew.F_Mask)
    pad.SetLayerSet(layers)


@copper("Supply terminal's wire entry faces the board", ANY, "J2")
def _(board):
    part(board, "J2").Rotate(part(board, "J2").GetPosition(), pcbnew.EDA_ANGLE(180, pcbnew.DEGREES_T))


@copper("Inner ground plane left out", ANY, "GND")
def _(board):
    for zone in list(board.Zones()):
        if zone.GetNetname() == "GND" and zone.IsOnLayer(pcbnew.In1_Cu):
            board.Delete(zone)
    faults.fill_zones(board)


@copper("Both heaters moved onto the voltage reference", ANY, "RH1 RH3 U12 VREF")
def _(board):
    move_to(board, "RH1", "U12", 6, 0)
    move_to(board, "RH3", "U12", -6, 0)


TORTURE = faults.FAULTS[start:]
del faults.FAULTS[start:]
