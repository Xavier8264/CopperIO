"""The circuit and power benches: does every rail reach its voltage, and where does the power go."""
import re

import numpy as np

from ..kicad import finding, kind_of, number
from .circuit import Circuit, clean, rail_volts

RESISTOR_WATTS = {"0201": 0.05, "0402": 0.0625, "0603": 0.1, "0805": 0.125, "1206": 0.25, "1210": 0.5, "2010": 0.75,
                  "2512": 1.0, "DIN0207": 0.25, "DIN0204": 0.125}
SETTLE = 0.05


def rails(circuit):
    """Each rail's planned [low, high]: stated, else 5% around a regulator's output or the voltage in the net's name."""
    volts = {net: v for net in circuit.nets if (v := rail_volts(net))}
    for regulator in circuit.regulators:
        if regulator["volts"]:
            volts.setdefault(regulator["output"], regulator["volts"])
    return {net: sorted((v * (1 - SETTLE), v * (1 + SETTLE))) for net, v in volts.items()} | circuit.spec.get("rails", {})


def fault(try_=None, **kwargs):
    return finding(**kwargs) | ({"try": try_} if try_ else {})


def last(solution, net):
    return float(solution.volts[net][-1].real)


def flow(solution, ref, net):
    return float(solution.amps.get((ref, net), [0])[-1].real)


def spot(circuit, ref, net):
    return f"{ref}.{next(pin for part, pin in circuit.nets[net] if part == ref)}"


def rivals(circuit, ref, net):
    """The other sources wired straight to this one's net."""
    return [other for other, place in circuit.sources if place == net and other != ref]


def rail_faults(circuit, op):
    for net, (low, high) in rails(circuit).items():
        volts = last(op, net)
        maker = next((r for r in circuit.regulators if r["output"] == net), None)
        if low <= volts <= high or not circuit.sources:
            continue
        near = [(net, "power_out"), *((far, "") for _, far in circuit.attached(net, "L"))]
        unknown = next((ref for place, kind in near for ref, pin in circuit.nets.get(place, []) if ref not in circuit.done
                        and re.match(r"(U|IC)\d", ref) and kind in circuit.parts[ref]["pins"][pin]["type"]), None)
        if maker and "dropout" not in maker:
            continue
        if unknown and not maker:
            circuit.ask(f"regulators.{unknown}", f"{unknown} makes {net}: what are its input pin, output pin and volts?")
            continue
        message, fix, attempt, refs = f"{net} settles at {volts:.3g} V, planned {low:.3g} to {high:.3g} V", "", None, []
        if maker:
            ref = maker["ref"]
            refs, sign = [ref], -1 if high < 0 else 1
            made, supply, least = volts * sign, last(op, maker["input"]) * sign, min(abs(low), abs(high))
            need = least / (1 - SETTLE) + (maker.get("dropout") or 0)
            if made < least and not maker.get("switching") and supply < need:
                message += f"; {ref} needs {sign * need:.3g} V in and gets {sign * supply:.3g} V"
                fix = (f"{'Raise' if sign > 0 else 'Lower'} {maker['input']} {'above' if sign > 0 else 'below'} "
                       f"{sign * need:.3g} V, or use a regulator with less dropout.")
                attempt = {"sources": {spot(circuit, r, n): round(sign * (need + 0.1), 2)
                                       for (r, n) in circuit.sources if n == maker["input"]}}
            elif made > 0.2 * least:
                fix = f"Check the feedback divider of {ref}."
            else:
                fix = f"Check that {ref} is enabled and supplied."
        elif net not in circuit.driven:
            message, fix = f"Nothing supplies {net}", "Connect it to a source or a regulator's output."
        yield fault(attempt, severity="error", code="rail_off_plan", message=message, refs=refs, nets=[net], fix=fix)


def regulator_faults(circuit, op):
    for regulator in circuit.regulators:
        ref = regulator["ref"]
        amps = -flow(op, ref, regulator["output"]) * np.sign(regulator["volts"] or 1)
        if regulator["max"] and amps > regulator["max"]:
            yield finding("error", "regulator_overload", f"{ref} delivers {amps:.3g} A and is rated {regulator['max']} A",
                          [ref], [regulator["output"]], fix="Use a regulator with a higher rating or move load off it.")
        if amps < -1e-3:
            yield finding("error", "sources_fight", f"Another source pushes {-amps:.3g} A into the output of {ref}",
                          [ref], [regulator["output"]], fix="Separate the two sources with a diode or a power switch.")
    for ref, net in circuit.floating_enables:
        yield finding("warning", "enable_floating", f"The enable pin of {ref} is not driven; simulated as on", [ref], [net],
                      fix="Tie it to its input unless the datasheet names an internal pull-up.")
    for (ref, net), source in circuit.sources.items():
        amps = -flow(op, ref, net) * np.sign(source["volts"])
        limit = source.get("amps") or (0.5 if "USB" in circuit.parts[ref]["value"].upper() else None)
        if limit and amps > limit:
            yield finding("error", "source_overload", f"The board draws {amps:.3g} A from {ref}, which supplies {limit} A",
                          [ref], [net], fix="Use a stronger supply or lower the load.")
        if amps < -1e-3 and ("empty" not in source or rivals(circuit, ref, net)):  # a battery may have a charger
            yield finding("error", "sources_fight", f"Another source pushes {-amps:.3g} A into {ref}", [ref], [net],
                          fix="Separate the two sources with a diode or a power switch.")


def part_faults(circuit, op):
    for ref, anode, cathode, vector in circuit.leds:
        amps, limit = float(op.vectors[vector][-1].real), circuit.stat(ref, "max_amps", 0.02)
        if amps <= limit * 1.02:
            continue
        series = next((r for net in (anode, cathode) for r, _ in circuit.attached(net, "R")), None)
        ohms = series and circuit.value(series, circuit.parts[series])
        better = series and round((ohms + 40) * amps / (limit / 2))
        yield fault({"values": {series: str(better)}} if series else None, severity="error", code="led_overcurrent",
                    message=f"LED {ref} carries {amps * 1e3:.3g} mA, limit {limit * 1e3:.3g} mA", refs=[ref],
                    fix=f"Raise {series} to about {better} ohms." if series else "Add a series resistor.")
    for ref, part in circuit.parts.items():
        kind = kind_of(ref, part)
        size = next((s for s in RESISTOR_WATTS if s in part["footprint"]), None)
        watts = float(op.watts.get(ref, [0])[-1].real)
        limit = circuit.stat(ref, "watts", RESISTOR_WATTS.get(size)) if kind == "R" else None
        if limit and watts > limit:
            yield finding("error", "resistor_overload", f"{ref} dissipates {watts:.3g} W and is rated {limit} W", [ref],
                          fix="Use a larger package or a higher value.")
        rating = re.search(r"(?<![\d.])(\d+(?:\.\d+)?) ?V\b", f"{part['value']} {part['fields'].get('Voltage', '')}")
        ends = circuit.two(part)
        if kind == "C" and rating and ends:
            across = abs(last(op, ends[0]) - last(op, ends[1]))
            if across > float(rating[1]):
                yield finding("error", "capacitor_overvoltage", f"{ref} sees {across:.3g} V and is rated {rating[1]} V",
                              [ref], ends, fix="Use a capacitor with a higher voltage rating.")
        if kind == "F" and ends and (rated := number(part["value"])) and (amps := abs(flow(op, ref, ends[0]))) > rated:
            yield finding("error", "fuse_opens", f"{ref} is a {part['value']} fuse and carries {amps:.3g} A", [ref], ends,
                          fix="Use a larger fuse, if the wiring behind it can take that.")
        supplies = circuit.power_nets(part)
        if re.match(r"(U|IC)\d", ref) and ref not in circuit.done and supplies:
            top = max(last(op, net) for net in supplies)
            for info in part["pins"].values():
                if info["type"] in ("input", "bidirectional") and info["net"] in circuit.nets \
                        and top > 0.5 and last(op, info["net"]) > top + 0.3:
                    yield finding("warning", "pin_overvoltage", f"{ref} {clean(info['name'])} is at "
                                  f"{last(op, info['net']):.3g} V, above its {top:.3g} V supply", [ref], [info["net"]],
                                  fix="Add a divider or level shifter, unless the pin tolerates it.")


def start_faults(circuit, op, start):
    """Settling time of every rail and faults seen only while the board turns on."""
    settled, faults = {}, []
    for net, (low, high) in rails(circuit).items():
        volts, final = start.volts[net], last(op, net)
        if abs(final) < 0.1:
            continue
        outside = np.flatnonzero(abs(volts - final) > SETTLE * abs(final))
        after = outside[-1] + 1 if len(outside) else 0
        settled[net] = round(float(start.x[min(after, len(volts) - 1)]) * 1e3, 3)
        peak = float(volts[abs(volts).argmax()])
        if after >= len(volts):
            faults.append(finding("error", "rail_never_settles", f"{net} is still moving when start-up ends", nets=[net],
                                  fix="Check its load and capacitance."))
        elif abs(peak) > max(abs(low), abs(high)) and low <= final <= high:
            faults.append(finding("warning", "start_overshoot", f"{net} peaks at {peak:.3g} V while starting", nets=[net],
                                  fix="Slow the supply's rise or add damping."))
    return settled, faults


def round3(value):
    return float(f"{value:.4g}")


def simulate_circuit(project: str, load: str = "typical", test: str = "start-up", nets: list[str] | None = None,
                     sweep: list[float] | None = None, milliseconds: float = 20, changes: dict | None = None) -> dict:
    """Run the circuit in SPICE: every rail against its plan, a cold start, and each fault with a fix.
    Answer the numbers under missing (their keys are spec keys) and run again; until then the value under used stands in.
    load: typical, or full, which also turns on the transistors and LEDs that chips drive.
    test: start-up (supplies rise in 1 ms; a rail still moving gets ten times as long), sweep (the first source from
    sweep[0] to sweep[1] volts) or response (gain from the first source, 1 Hz to 10 MHz). nets are the nets to trace,
    saved whole to output/scope.csv.
    changes are spec keys to try without saving; a finding's try can be passed back as is. Chip outputs stay idle
    unless pins states them. The netlist is saved to output/circuit.cir."""
    circuit = Circuit(project, load, changes)
    source = next(iter(circuit.sources.values()), None)
    analyses = {"start-up": f"tran {milliseconds / 2000}m {milliseconds}m"}
    if source:
        low, high = sweep or (0, source["volts"])
        analyses |= {"sweep": f"dc {source['name']} {low} {high} {(high - low) / 100}", "response": "ac dec 20 1 10meg"}
    op, start, *extra = circuit.run("op", analyses["start-up"], *([analyses[test]] if test != "start-up" else []))
    settled, faults = start_faults(circuit, op, start)
    scope = extra[0] if extra else start
    slow = {f["nets"][0] for f in faults if f["code"] == "rail_never_settles"}
    if slow:
        longer, = circuit.run(f"tran {milliseconds / 200}m {milliseconds * 10}m")
        scope = extra[0] if extra else longer
        times, late = start_faults(circuit, op, longer)
        settled |= {net: times[net] for net in slow}
        faults = [f for f in faults if f["nets"][0] not in slow] + [f for f in late if f["nets"][0] in slow]
    faults = [*rail_faults(circuit, op), *regulator_faults(circuit, op), *part_faults(circuit, op), *faults]
    circuit.project.out.mkdir(parents=True, exist_ok=True)
    (circuit.project.out / "circuit.cir").write_text(circuit.deck(), encoding="utf-8")
    result = {"rails": {net: {"volts": round3(last(op, net)), "plan": [round3(v) for v in plan],
                              "settles_ms": settled.get(net)} for net, plan in rails(circuit).items()},
              "sources": {f"{ref} {net}": {"volts": s["volts"], "amps": round3(-flow(op, ref, net)),
                                           "start_peak_amps": round3(-start.amps[ref, net].min())}
                          for (ref, net), s in circuit.sources.items()}} | circuit.verdict(faults)
    traced = [*(nets or []), *(n for n in rails(circuit) if n not in (nets or []))]
    columns = np.column_stack([scope.x.real, *(abs(scope.volts[n]) if test == "response" else scope.volts[n]
                                               for n in traced)])
    np.savetxt(circuit.project.out / "scope.csv", columns, "%.6g", ",", comments="",
               header=",".join([{"start-up": "seconds", "sweep": "volts_in", "response": "hertz"}[test], *traced]))
    if nets or extra:
        rows = columns[np.unique(np.linspace(0, len(columns) - 1, 25).astype(int))]
        result["trace"] = {"x": [round3(v) for v in rows[:, 0]]} | {
            net: [round3(v) for v in rows[:, i + 1]] for i, net in enumerate(traced) if net in (nets or traced)}
    if nets:
        result["nets"] = {net: round3(last(op, net)) for net in nets}
    return result


def simulate_power(project: str, load: str = "typical", changes: dict | None = None) -> dict:
    """Where the power goes, from each source through its regulators to every load, and how long the battery lasts.
    A battery is a source with full and empty volts, such as {"BT1.1": {"volts": 3.7, "full": 4.2, "empty": 3.0}},
    and battery_mah; its figures are left out while another source feeds its rail or charges it.
    missing lists numbers the board does not state; load and changes work as in simulate_circuit."""
    circuit = Circuit(project, load, changes)
    battery = next((s for s in circuit.sources.values() if "empty" in s), None)
    analyses = ["op"]
    if battery:
        full, empty = battery.get("full", battery["volts"]), battery["empty"]
        analyses.append(f"dc {battery['name']} {empty} {full} {(full - empty) / 50}")
    op, *drain = circuit.run(*analyses)
    makers = {r["output"]: r["ref"] for r in circuit.regulators}

    def branch(net, seen=()):
        users = [{"part": ref, "amps": round3(amps), "watts": round3(op.watts[ref][-1])} |
                 ({"makes": made} if net not in seen and (made := {
                     r["output"]: branch(r["output"], (*seen, net)) for r in circuit.regulators if r["ref"] == ref}) else {})
                 for ref in circuit.parts if (amps := flow(op, ref, net)) > 1e-6]
        return sorted(users, key=lambda u: -u["amps"])

    sources = {f"{ref} {net}": {"volts": round3(last(op, net)), "amps": round3(-flow(op, ref, net)),
                                "watts": round3(-flow(op, ref, net) * last(op, net)), "feeds": branch(net)}
               for (ref, net) in circuit.sources}
    faults = [*rail_faults(circuit, op), *regulator_faults(circuit, op)]
    supplied = {ref for ref, _ in circuit.sources}
    result = {"sources": sources,
              "lost_in_regulators_watts": round3(sum(op.watts[ref][-1] for ref in set(makers.values()) if ref in op.watts)),
              "hottest": {ref: round3(w[-1]) for ref, w in sorted(op.watts.items(), key=lambda p: -p[1][-1])[:8]
                          if w[-1] > 1e-4 and ref not in supplied}}
    if battery:
        (ref, net), run = next(k for k, s in circuit.sources.items() if s is battery), drain[0]
        amps, cutoff = -run.amps[ref, net], empty
        others = rivals(circuit, ref, net)
        if others or amps.min() <= 0:
            reason = f"{' and '.join(others)} also feeds {net}" if others else f"other sources push current into {ref}"
            unplug = {spot(circuit, r, n): None for r, n in circuit.sources if r in others or not others and r != ref}
            faults.append(fault({"sources": unplug}, severity="warning", code="battery_life_unknown",
                                message=f"Battery life is left out: {reason}", refs=[ref, *others], nets=[net],
                                fix="Run again with the other sources unplugged (null)."))
            return result | circuit.verdict(faults)
        for rail, (low, high) in rails(circuit).items():
            bad = np.flatnonzero((run.volts[rail] < low) | (run.volts[rail] > high))
            if rail != net and low <= run.volts[rail][-1] <= high and len(bad) and run.x[bad[-1]] >= cutoff:
                cutoff = float(run.x[bad[-1]])
                faults.append(finding("warning", "rail_drops_early", f"{rail} leaves its plan when the battery falls to "
                                      f"{cutoff:.3g} V, before it is empty at {empty} V", [makers.get(rail, ref)], [rail],
                                      fix="Use a regulator with less dropout, or a buck-boost converter."))
        capacity = circuit.spec.get("battery_mah") or circuit.ask("battery_mah", "What is the battery's capacity, in mAh?")
        drawn = float(amps.mean())
        result["battery"] = {"average_amps": round3(drawn), "lowest_working_volts": round3(cutoff)} | (
            {"hours": round3(capacity / 1000 / drawn)} if capacity else {})
    elif any(re.match(r"BT\d", ref) for ref, _ in circuit.sources):
        circuit.ask("sources", "At what voltages is the battery full and empty? Give the source volts, full and empty.")
    return result | circuit.verdict(faults)
