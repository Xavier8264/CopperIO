import pytest
from test_checks import codes, part, two

from copperio import circuit, signals

V33, GND = ("+3V3", "power_in"), ("GND", "power_in")
C1 = two("100nF", "+3V3", "GND")


def transceiver(de="DE"):
    return part("MAX3485", RO=("RX", "output"), DE=(de, "input"), DI=("TX", "input"), VCC=V33, GND=GND,
                A=("A", "bidirectional"), B=("B", "bidirectional"))


def buck(top, bottom="100k", coil="2.2uH", bulk="22uF"):
    return {"U1": part("TLV62569", SW=("SW", "power_out"), FB=("FB", "input")), "L1": two(coil, "SW", "+3V3"),
            "R1": two(top, "+3V3", "FB"), "R2": two(bottom, "FB", "GND"), "C1": two(bulk, "+3V3", "GND")}


def thermistor(**parts):
    return {"TH1": two("10k", "NTC", "GND"), "U1": part("X", IN=("NTC", "input"))} | parts


@pytest.mark.parametrize("parts,found", [
    (buck("453k"), []),
    (buck("100k", "453k"), ["feedback_voltage"]),
    (buck("453k", coil="2.2mH"), ["inductor_value"]),
    (buck("453k", bulk="100nF"), ["regulator_output"]),
    ({"U1": transceiver(), "C1": C1, "R1": two("120", "A", "B")}, []),
    ({"U1": transceiver(), "C1": C1, "R1": two("120k", "A", "B")}, ["bus_termination"]),
    ({"U1": transceiver("GND"), "C1": C1}, ["switched_off"]),
    ({"U1": transceiver(), "C1": C1, "J1": two("", "A", "B")}, ["no_surge_protection"]),
    ({"U1": transceiver(), "C1": C1, "J1": two("", "A", "B"), "D1": two("SM712", "A", "GND")}, []),
    ({"U1": part("X", **{"+": ("OUT", "input"), "-": ("IN", "input"), "O": ("OUT", "output")})}, ["positive_feedback"]),
    ({"U1": part("X", **{"-": ("OUT", "input"), "+": ("IN", "input"), "O": ("OUT", "output")})}, []),
    ({"SW1": two("", "+3V3", "GND")}, ["switch_shorts_supply"]),
    ({"SW1": two("", "KEY", "GND")}, []),
    (thermistor(), ["thermistor_divider"]),
    (thermistor(R1=two("10k", "NTC", "+3V3")), []),
])
def test_wiring_mistakes(parts, found):
    assert codes(parts) == found


@pytest.mark.parametrize("net,pin,crystal,found", [
    ("SCK", "SPI1_SCK", "8MHz", []), ("SCK", "SPI1_MOSI", "8MHz", ["wrong_pin"]),
    ("UART_TX", "USART1_TX", "8MHz", []), ("UART_TX", "USART1_RX", "8MHz", ["uart_crossed"]),
    ("SCK", "SPI1_SCK", "32.768kHz", ["crystal_pins"])])
def test_pins_that_cannot_do_their_job(net, pin, crystal, found):
    chip = part("X", "MCU:X", P1=(net, "bidirectional"), P2=("other", "bidirectional"), P3=("XIN", "bidirectional"))
    listener = part("Y", DI=(net, "input"))
    c = circuit.Circuit({"U1": chip, "U2": listener, "Y1": two(crystal, "XIN", "XOUT")}, {})
    c.functions = {"MCU:X": {"1": {pin}, "2": {"SPI1_SCK"}, "3": {"RCC_OSC_IN"}}}
    assert [f["code"] for rule in signals.RULES for f in rule(c)] == found
