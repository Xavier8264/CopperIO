"""Known faults, each put alone into a copy of a clean board. A fault counts as caught only when a new finding has one
of its codes and names one of its parts or nets. Faults with no code are ones no check claims to find."""

from copperio.kicad import MM, fill_zones, pcbnew
from copperio.schematic import schematic
from copperio.spec import spec

FAULTS = []
ANY = "any"


def fault(name, codes, touches, stage="layout"):
    def register(make):
        FAULTS.append({"name": name, "codes": set(codes.split()), "touches": set(touches.split()), "stage": stage,
                       "make": make})
        return make
    return register


def wiring(name, codes, touches, nets=None, parts=None, no_connect=None):
    """A mistake in the schematic. nets given replace those nets; None removes a part."""
    @fault(name, codes, touches, "schematic")
    def make(project):
        project.pcb.unlink()
        gone = {ref for ref, part in (parts or {}).items() if part is None}
        kept = {net: [n for n in nodes or [] if n.split(".")[0] not in gone] for net, nodes in (nets or {}).items()}
        schematic(str(project.dir), parts or {}, kept, no_connect, merge=True)


GND = ["J1.GND", "J1.SHIELD", "R1.2", "R2.2", "U1.GND", "C1.2", "C2.2", "C3.2", "U2.GND", "C4.2", "C5.2", "U3.GND",
       "U3.SDO", "C6.2", "Q1.S", "R10.2", "D2.K"]
VBUS = ["J1.VBUS", "U1.VI", "C1.1", "C3.1", "D1.K", "J2.1"]
V33 = ["U1.VO", "C2.1", "U2.3V3", "C4.1", "R3.1", "R4.1", "R5.1", "R6.1", "U3.VDD", "U3.VDDIO", "U3.CSB", "C6.1",
       "R7.1", "R8.1"]


def without(nodes, *gone):
    return [n for n in nodes if n not in gone]


wiring("USB-C CC pull-downs missing", "usb_c_cc_open", "J1", parts={"R1": None, "R2": None})
wiring("USB-C CC pins joined", "usb_c_cc_joined", "J1", {"CC1": ["J1.CC1", "J1.CC2", "R1.1"], "CC2": None},
       {"R2": None})
wiring("USB-C CC resistor 56k instead of 5.1k", "usb_c_cc_value", "R1", parts={"R1": {"value": "56k"}})
wiring("LED across the supply with no resistor", "diode_short led_without_resistor", "D2",
       {"+3V3": [*V33, "D2.A"], "LED_A": None}, {"R11": None}, ["U2.IO7"])
wiring("LED reversed", "led_reversed", "D2", {"GND": [*without(GND, "D2.K"), "D2.A"], "LED_A": ["R11.2", "D2.K"],
                                              "LED": None, "+3V3": [*V33, "R11.1"]}, no_connect=["U2.IO7"])
wiring("Transistor gate left undriven", "floating_gate", "Q1", {"GATE": ["Q1.G", "C7.1"], "GND": [*GND, "C7.2"]},
       {"R9": None, "R10": None, "C7": {"symbol": "Device:C", "value": "1nF 16V", "footprint": "0402"}}, ["U2.IO6"])
wiring("Transistor gate floats at reset", "gate_without_pull", "Q1", parts={"R10": None})
wiring("I2C pull-ups missing", "i2c_without_pullup", "SDA SCL", parts={"R7": None, "R8": None})
wiring("I2C pulled up to 5 V on 3.3 V chips", "logic_level", "SDA SCL",
       {"+3V3": without(V33, "R7.1", "R8.1"), "VBUS": [*VBUS, "R7.1", "R8.1"]})
wiring("Enable pin left floating", "chip_rule pin_not_connected pin_not_driven", "U2", {"EN": None},
       {"R3": None, "C5": None})
wiring("Enable pin has no reset delay", "chip_rule", "U2", parts={"C5": None})
wiring("Sensor has no decoupling at all", "no_decoupling", "U3",
       {"+3V3": without(V33, "U3.VDD", "U3.VDDIO", "U3.CSB", "C6.1"),
        "SENSOR": ["U3.VDD", "U3.VDDIO", "U3.CSB", "J3.1"]},
       {"C6": None, "J3": {"symbol": "Connector_Generic:Conn_01x01", "value": "SENSOR",
                           "footprint": "Connector_PinHeader_2.54mm:PinHeader_1x01_P2.54mm_Vertical"}})
wiring("Regulator input has no capacitor", "no_decoupling", "U1", parts={"C1": None, "C3": None})
wiring("Electrolytic capacitor reversed", "capacitor_reversed", "C3",
       {"VBUS": [*without(VBUS, "C3.1"), "C3.2"], "GND": [*without(GND, "C3.2"), "C3.1"]})
wiring("Capacitor rated below its rail", "capacitor_voltage", "C1", parts={"C1": {"value": "10uF 4V"}})
wiring("Flyback diode reversed", "diode_short", "D1",
       {"VBUS": [*without(VBUS, "D1.K"), "D1.A"], "RELAY_LOW": ["Q1.D", "D1.K", "J2.2"]})
wiring("Sensor supply pin left open", "pin_not_connected power_pin_not_driven", "U3",
       {"+3V3": without(V33, "U3.VDD")})
wiring("Regulator output tied to its input", "pin_to_pin", "U1", {"VBUS": [*VBUS, *V33], "+3V3": None})
wiring("5 V regulator fitted on the 3.3 V rail", "regulator_voltage", "U1",
       parts={"U1": {"symbol": "Regulator_Linear:AMS1117-5.0", "value": "AMS1117-5.0"}})
wiring("SDA and SCL swapped at the sensor", "crossed_pair", "SDA SCL", {"SDA": ["U2.IO4", "U3.SCK", "R8.2"],
                                                           "SCL": ["U2.IO5", "U3.SDI", "R7.2"]})
wiring("USB D+ and D- swapped", "crossed_pair", "USB_D+ USB_D-",
       {"USB_D+": ["J1.D+", "U2.IO18"], "USB_D-": ["J1.D-", "U2.IO19"]})
wiring("LED resistor 1 ohm instead of 1k", "led_current", "R11 D2", parts={"R11": {"value": "1"}})
wiring("Transistor drawn with drain and source swapped", "transistor_backwards", "Q1",
       {"GND": [*without(GND, "Q1.S"), "Q1.D"], "RELAY_LOW": ["Q1.S", "D1.A", "J2.2"]})


def longest(board, net, layer=None):
    return max((t for t in board.GetTracks() if t.GetNetname() == net and not isinstance(t, pcbnew.PCB_VIA)
                and layer in (None, t.GetLayer())), key=lambda t: t.GetLength())


def via(board, net="GND"):
    return next(t for t in board.GetTracks() if isinstance(t, pcbnew.PCB_VIA) and t.GetNetname() == net)


def copper(name, codes, touches):
    """A mistake in the layout: the function gets the board, and the file is saved afterwards."""
    def register(change):
        @fault(name, codes, touches)
        def make(project):
            board = project.load()
            change(board)
            project.save(board)
        return change
    return register


def shift(item, x, y):
    item.Move(pcbnew.VECTOR2I(int(x * MM), int(y * MM)))


def add_track(board, net, points, width=0.2, layer=pcbnew.F_Cu):
    for start, end in zip(points, points[1:]):
        track = pcbnew.PCB_TRACK(board)
        track.SetStart(start)
        track.SetEnd(end)
        track.SetWidth(int(width * MM))
        track.SetLayer(layer)
        track.SetNetCode(board.FindNet(net).GetNetCode())
        board.Add(track)


@copper("Connection never routed", "unconnected_items", "SDA")
def _(board):
    board.Delete(longest(board, "SDA"))


@copper("Track below the factory's width", "track_width", "RELAY")
def _(board):
    longest(board, "RELAY").SetWidth(int(0.07 * MM))


@copper("Two nets shorted by a track", "shorting_items tracks_crossing clearance", "LED LED_A")
def _(board):
    pads = {p.GetNumber(): p.GetPosition() for p in board.FindFootprintByReference("R11").Pads()}
    add_track(board, "LED", [pads["1"], pads["2"]])


@copper("Track 0.05 mm from a pad of another net", "clearance", "R11")
def _(board):
    pad = next(p for p in board.FindFootprintByReference("R11").Pads() if p.GetNumber() == "1")
    box = pad.GetBoundingBox()
    y = box.GetTop() - int(0.15 * MM)
    add_track(board, "GND", [pcbnew.VECTOR2I(box.GetLeft(), y), pcbnew.VECTOR2I(box.GetRight(), y)])


@copper("Via hole too small to drill", "drill_out_of_range", "GND")
def _(board):
    via(board).SetDrill(int(0.1 * MM))


@copper("Via with almost no copper ring", "annular_width via_diameter", "GND")
def _(board):
    via(board).SetWidth(via(board).GetDrill() + int(0.06 * MM))


@copper("Track running off the board edge", "copper_edge_clearance", "RELAY")
def _(board):
    box = board.GetBoardEdgesBoundingBox()
    y = box.GetTop() + int(0.05 * MM)
    add_track(board, "RELAY", [pcbnew.VECTOR2I(box.GetCenter().x, y), pcbnew.VECTOR2I(box.GetCenter().x + MM, y)])


@copper("Two parts on top of each other", "courtyards_overlap", "C6 U3")
def _(board):
    board.FindFootprintByReference("C6").SetPosition(board.FindFootprintByReference("U3").GetPosition())


@copper("Ground pour never filled", "stale_pour unconnected_items", "GND")
def _(board):
    for zone in board.Zones():
        zone.UnFill()


@copper("Pour not refilled after an edit", "stale_pour", "GND")
def _(board):
    zone = next(z for z in board.Zones() if z.IsOnLayer(pcbnew.B_Cu))
    zone.SetLocalClearance(int(1.2 * MM))


@copper("Board outline left open", "invalid_outline", "")
def _(board):
    board.Delete(next(d for d in board.GetDrawings() if d.GetLayer() == pcbnew.Edge_Cuts))


@copper("Part on the schematic missing from the board", "missing_footprint", "R10")
def _(board):
    board.Delete(board.FindFootprintByReference("R10"))


@copper("Board wired differently from the schematic", "net_conflict", "R3")
def _(board):
    first, second = board.FindFootprintByReference("R3").Pads()
    a, b = first.GetNetCode(), second.GetNetCode()
    first.SetNetCode(b)
    second.SetNetCode(a)


@copper("Decoupling capacitor far from its chip", "decoupling_far", "U3")
def _(board):
    shift(board.FindFootprintByReference("C6"), -20, 0)


@copper("USB connector facing into the board", "connector_inside", "J1")
def _(board):
    shift(board.FindFootprintByReference("J1"), 12, 0)


@copper("USB connector 1 mm too far from the board edge", "connector_inside", "J1")
def _(board):
    shift(board.FindFootprintByReference("J1"), 1, 0)


@copper("Ground removed under the USB pair", "pair_without_ground", "USB_D+ USB_D-")
def _(board):
    for zone in list(board.Zones()):
        if zone.IsOnLayer(pcbnew.In1_Cu):
            board.Delete(zone)


@copper("USB pair 6 mm out of length", "pair_skew", "USB_D+ USB_D-")
def _(board):
    start = longest(board, "USB_D+").GetStart()
    out = pcbnew.VECTOR2I(start.x, start.y + 3 * MM)
    add_track(board, "USB_D+", [start, out, start])


@copper("Silkscreen text over a pad", "silk_over_copper", "U3")
def _(board):
    text = board.FindFootprintByReference("U3").Reference()
    text.SetVisible(True)
    text.SetPosition(next(iter(board.FindFootprintByReference("U3").Pads())).GetPosition())


@copper("Silkscreen text too small to print", "text_height", "U1")
def _(board):
    board.FindFootprintByReference("U1").Reference().SetTextSize(pcbnew.VECTOR2I(int(0.5 * MM), int(0.5 * MM)))


@copper("Mounting hole smaller than the factory drills", "drill_out_of_range", "H1")
def _(board):
    hole = pcbnew.FOOTPRINT(board)
    hole.SetReference("H1")
    pad = pcbnew.PAD(hole)
    pad.SetAttribute(pcbnew.PAD_ATTRIB_NPTH)
    pad.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
    pad.SetSize(pcbnew.VECTOR2I(int(0.35 * MM), int(0.35 * MM)))
    pad.SetDrillSize(pcbnew.VECTOR2I(int(0.35 * MM), int(0.35 * MM)))
    pad.SetLayerSet(pcbnew.PAD.UnplatedHoleMask())
    hole.Add(pad)
    board.Add(hole)
    hole.SetPosition(board.GetBoardEdgesBoundingBox().GetCenter())


@copper("Holes drilled into each other", "hole_to_hole holes_co_located", "GND")
def _(board):
    twin = via(board).Duplicate()
    shift(twin, 0.35, 0)
    board.Add(twin)


@copper("No solder mask between fine-pitch pads", "solder_mask_bridge", "J1")
def _(board):
    for pad in board.FindFootprintByReference("J1").Pads():
        pad.SetLocalSolderMaskMargin(int(0.12 * MM))


@copper("Antenna over the ground pour", "items_not_allowed", "GND")
def _(board):
    module = board.FindFootprintByReference("U2")
    shift(module, 0, 15)
    fill_zones(board)


@fault("Mains voltage 0.2 mm from logic", "clearance", "RELAY_LOW")
def _(project):
    spec(str(project.dir), {"sources": {"J2.2": 230}})


@copper("Power track too thin for its current", "", "VBUS")
def _(board):
    for track in board.GetTracks():
        if track.GetNetname() == "VBUS" and not isinstance(track, pcbnew.PCB_VIA):
            track.SetWidth(int(0.15 * MM))
