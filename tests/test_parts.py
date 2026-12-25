import pytest

from copperio import parts
from copperio.kicad import dump, number, parse


@pytest.mark.parametrize("text,value", [("4k7", 4700), ("100nF", 1e-7), ("2.2u", 2.2e-6), ("10 ohm", 10),
                                        ("0R1", 0.1), ("LED", None)])
def test_number(text, value):
    assert number(text) == (value if value is None else pytest.approx(value))


def test_sexpr_round_trip():
    text = '(a "b \\"c\\"" (d 1.5 e))'
    assert dump(parse(text)) == text


def test_derived_symbol_has_its_parents_pins():
    found = parts.pinout("Regulator_Linear:AMS1117-3.3")
    assert found["pins"] == ["3 VI (power_in)", "1 GND (power_in)", "2 VO (power_out)"]
    assert not found["pins_without_pad"]


def test_created_part_is_usable(tmp_path):
    pads = [{"number": n, "x": x, "y": 0, "w": 1, "h": 1} for n, x in ((1, -1), (2, 1))]
    pins = [{"number": 1, "name": "IN", "type": "input"}, {"number": 2, "name": "VDD", "type": "power_in"}]
    found = parts.create_part(str(tmp_path), "X1", pins, pads, [2, 2])
    assert found["pins"] == ["1 IN (input)", "2 VDD (power_in)"]
    assert not found["pins_without_pad"] and not found["pads_without_pin"]
