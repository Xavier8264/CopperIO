"""The plan: a block diagram in plain words that the user approves, and the checks that hold the design to it."""
import html
import re
from textwrap import wrap

from .kicad import MM, Project, finding, frame, is_ground
from .sim.circuit import Circuit
from .sim.electrical import last, rails
from .spec import record

USER = "the user"
TOPICS = {"power": "What powers it, and how long must it run away from a socket?",
          "connects": "What plugs into it, and which of those things do you already own?",
          "control": "How will you control it or read it, now and later: buttons, a computer, a phone, wireless?",
          "stops": "What should happen if the power, a cable or the controlling device drops out?",
          "effort": "How hard and for how long will it work at full power?",
          "place": "Where will it live, how much room is there, and does air reach it?",
          "budget": "How many do you want, for how much, and what are you willing to solder yourself?",
          "keep": "What that you already have must keep working with it?"}
LOOSE = {"H", "MH", "TP", "FID", "NT"}
PALETTE = "#1f2933", "#c2410c", "#1d4ed8"
STYLE = """:root{color-scheme:light}body{font:16px/1.5 system-ui,sans-serif;max-width:1300px;margin:32px auto;
padding:0 20px;color:#1f2933;background:#fff}h1{font-size:26px}h2{font-size:19px;margin-top:32px}div{overflow-x:auto}svg{width:100%;
min-width:900px}li{margin:10px 0}li li{margin:2px 0}small{color:#52606d;display:block}mark{background:#fde68a;padding:0 5px;
border-radius:4px}"""


def areas(boxes, name):
    return boxes[name].get("areas") or [name]


def gaps(plan):
    """What keeps a plan from being approved."""
    boxes, links = plan.get("boxes", {}), plan.get("links", [])
    fed = {link["to"] for link in links if "power" in link}
    joined = {link[end] for link in links for end in ("from", "to")}
    asked = plan.get("questions", {})
    return [f"Ask the user ({topic}): {ask}" for topic, ask in TOPICS.items() if topic not in asked] + [
        f"Not answered: {q['ask']}" for q in asked.values() if not q.get("answer")] + [
        f"{name} is not linked to anything" for name in boxes if name not in joined] + [
        f"\"{b['says']}\" turns {name} on or off, and no power link leads to it" for b in plan.get("behavior", [])
        for name in (*b.get("off", ()), *b.get("on", ())) if name not in fed] + [
        f"The plan has no {part} yet" for part in ("brief", "boxes", "behavior") if not plan.get(part)]


def guesses(plan):
    """Everything the user did not say."""
    return [f"{name}: {box['does']} ({box.get('by', 'guess')})" for name, box in plan.get("boxes", {}).items()
            if box.get("by") != USER] + [
        f"{b['says']} ({b.get('by', 'guess')})" for b in plan.get("behavior", []) if b.get("by") != USER] + [
        f"{q['ask']} {q['answer']} ({q.get('by', 'guess')})" for q in plan.get("questions", {}).values()
        if q.get("answer") and q.get("by") != USER]


def lines(plan):
    """The plan as plain sentences."""
    size = plan.get("size_mm")
    return [plan.get("brief", ""), *([f"At most {size[0]:g} x {size[1]:g} mm"] if size else []),
            *(f"{name}{times(box)}: {box['does']}" for name, box in plan.get("boxes", {}).items()),
            *(f"{link['from']} → {link['to']}: {carries(link)}" for link in plan.get("links", [])),
            *(b["says"] for b in plan.get("behavior", [])),
            *(f"{q['ask']} {q.get('answer') or '?'}" for q in plan.get("questions", {}).values())]


def times(box):
    return f" ×{len(box['areas'])}" if len(box.get("areas", ())) > 1 else ""


def carries(link):
    return link.get("power") or link["signal"]


def changed(home):
    """What differs from the plan the user approved."""
    before, now = home.spec.get("approved", {}).get("plan", {}).get("was"), lines(home.spec.get("plan", {}))
    return [] if before is None else [f"Added: {line}" for line in now if line not in before] + [
        f"Removed: {line}" for line in before if line not in now]


def validate(plan):
    boxes = plan.get("boxes", {})
    named = [link[end] for link in plan.get("links", []) for end in ("from", "to")]
    named += [name for b in plan.get("behavior", []) for key in ("without", "off", "on") for name in b.get(key, ())]
    named += [q["box"] for q in plan.get("questions", {}).values() if q.get("box")]
    if unknown := set(named) - boxes.keys():
        raise ValueError(f"The plan has no box {', '.join(sorted(unknown))}")
    for link in plan.get("links", []):
        if ("power" in link) == ("signal" in link):
            raise ValueError(f"The link from {link['from']} to {link['to']} needs either power or signal")
    every = [area for name in boxes for area in areas(boxes, name)]
    if twice := {area for area in every if every.count(area) > 1}:
        raise ValueError(f"Two boxes share the area {', '.join(sorted(twice))}")


def plan(project: str, brief: str = "", size_mm: list[float] | None = None, boxes: dict | None = None,
         links: list[dict] | None = None, behavior: list[dict] | None = None, questions: dict | None = None) -> dict:
    """Read or change the plan: a block diagram of what the board does, in words for someone who never designed one.
    The user approves it before anything is drawn, and check then holds the schematic and the board to it.
    boxes: {"Motor drivers": {"does": "Turn the four motors", "by", "areas": ["Motor 1", "Motor 2"] when the box stands
    for several}}. Every part's `block` in the schematic must be one of these areas, or the box's name without areas.
    links: [{"from", "to", "power": "12 V"} or {"from", "to", "signal": "move commands"}].
    behavior: [{"says": "If you hit the E-stop, the motors lose power but the controller stays on", "by",
    "without": ["E-stop"], "off": ["Motor drivers"], "on": ["Controller"]}]. without opens that box's switches and
    unplugs its connectors in a simulation, which then has to show off and on; leave them out of what it cannot test.
    questions: {topic: {"ask", "answer", "by", "box", "options": ["Smaller board, but costs more"]}}. The topics power,
    connects, control, stops, effort, place, budget and keep must be there; add any others the brief raises. Ask about
    use, not parts: "How long should it run between charges?", not "What capacity?"
    by: "the user" only for what the user said, otherwise why you guessed it; guesses are marked for the user to check.
    size_mm is the largest outline allowed. boxes and questions merge by name and null removes one; links and behavior
    replace the old list. Returns the page to show the user, what is still to ask, and changes since the approval."""
    home = Project(project)
    old = home.spec.get("plan", {})
    given = {"brief": brief, "size_mm": size_mm, "links": links, "behavior": behavior}
    new = old | {key: value for key, value in given.items() if value or value == []}
    for key, entries in {"boxes": boxes, "questions": questions}.items():
        if entries:
            new[key] = {k: v for k, v in (old.get(key, {}) | entries).items() if v}
    if new != old:
        validate(new)
        record(project, {"plan": new})
    if not new:
        return {"to_settle": gaps({})}
    home.out.mkdir(parents=True, exist_ok=True)
    page = home.out / "plan.html"
    page.write_text(draw(home, new), encoding="utf-8")
    return {"page": str(page), "plan": lines(new), "guesses": guesses(new), "to_settle": gaps(new),
            "changed_since_approval": changed(home)}


def arrange(plan):
    """Columns of boxes from left to right, and each link's way through them. A link that skips a column holds a
    place there, so that it never runs behind a box."""
    links = [(link["from"], link["to"]) for link in plan["links"]]
    column = dict.fromkeys(plan["boxes"], 0)

    def push(name, path):
        for a, b in links:
            if a == name and b not in path and column[b] <= column[a]:
                column[b] = column[a] + 1
                push(b, (*path, b))

    for name in plan["boxes"]:
        push(name, (name,))
    columns = [[n for n in column if column[n] == i] for i in range(max(column.values()) + 1)]
    ways = []
    for i, (a, b) in enumerate(links):
        step = 1 if column[b] > column[a] else -1
        between = [(i, c) for c in range(column[a] + step, column[b], step)]
        for stop in between:
            columns[stop[1]].append(stop)
        ways.append([a, *between, b])
    beside = {}
    for way in ways:
        for a, b in zip(way, way[1:]):
            beside.setdefault(a, []).append(b)
            beside.setdefault(b, []).append(a)
    for _ in range(8):
        spot = {n: (k + 0.5) / len(c) for c in columns for k, n in enumerate(c)}
        for c in columns:
            c.sort(key=lambda n: sum(spot[m] for m in beside.get(n, [n])) / len(beside.get(n, [n])))
            spot |= {n: (k + 0.5) / len(c) for k, n in enumerate(c)}
    return columns, ways


def diagram(plan):
    ink, power, signal = PALETTE
    wide, gap, line = 205, 125, 19
    columns, ways = arrange(plan)
    text = {name: wrap(name + times(box), 22) + wrap(box["does"], 25) for name, box in plan["boxes"].items()}
    high = {n: len(text[n]) * line + 22 if n in text else 24 for c in columns for n in c}
    full = max(sum(high[n] + 34 for n in c) for c in columns)
    middle = {}
    for i, c in enumerate(columns):
        y = (full - sum(high[n] + 34 for n in c)) / 2 + 17
        for n in c:
            middle[n] = i * (wide + gap) + wide / 2 + 10, y + high[n] / 2
            y += high[n] + 34
    drawn, labels = [], []
    ends = [(way[i], way[i + (1 if i == 0 else -1)], k) for k, way in enumerate(ways) for i in (0, -1)]

    def port(name, toward, k):
        """Where a link meets its box: spread over the side, in the order of what lies at the other ends."""
        side = middle[toward][0] > middle[name][0]
        mates = sorted((middle[t][1], j) for n, t, j in ends if n == name and (middle[t][0] > middle[n][0]) == side)
        place = mates.index((middle[toward][1], k)) - (len(mates) - 1) / 2
        return middle[name][1] + place * min(16, high[name] / len(mates))

    for number, (link, way) in enumerate(zip(plan["links"], ways)):
        color, dash = (power, "") if "power" in link else (signal, ' stroke-dasharray="6 4"')
        side = wide / 2 if middle[way[1]][0] > middle[way[0]][0] else -wide / 2
        spots = [middle[stop] for stop in way]
        spots[0] = spots[0][0], port(way[0], way[1], number)
        spots[-1] = spots[-1][0], port(way[-1], way[-2], number)
        path = f"M{spots[0][0] + side} {spots[0][1]:.0f}"
        for (x0, y0), (x1, y1) in zip(spots, spots[1:]):
            half = (x0 + x1) / 2
            path += f"C{half:.0f} {y0:.0f} {half:.0f} {y1:.0f} {x1 - side} {y1:.0f}"
            path += f"H{x1 + side}" if (x1, y1) != spots[-1] else ""
        drawn.append(f'<path d="{path}" fill="none" stroke="{color}" stroke-width="2"{dash} '
                     f'marker-end="url(#{color[1:]})"/>')
        (x0, y0), (x1, y1) = spots[-2:]
        for k, words in enumerate(rows := wrap(carries(link), 15)):
            y = 0.28 * y0 + 0.72 * y1 + 5 + (k - (len(rows) - 1) / 2) * 15
            labels.append(f'<text x="{0.4 * x0 + 0.6 * x1 - 0.2 * side:.0f}" y="{y:.0f}" fill="{color}" '
                          'font-size="14" text-anchor="middle" stroke="#fff" stroke-width="5" '
                          f'paint-order="stroke">{html.escape(words)}</text>')
    for name, box in plan["boxes"].items():
        x, y = middle[name]
        fill, dash = ("#f5f7fa", "1 0") if box.get("by") == USER else ("#fef3c7", "5 4")
        drawn.append(f'<rect x="{x - wide / 2}" y="{y - high[name] / 2:.0f}" width="{wide}" height="{high[name]}" rx="8" '
                     f'fill="{fill}" stroke="{ink}" stroke-dasharray="{dash}"/>')
        bold = len(wrap(name + times(box), 22))
        for k, words in enumerate(text[name]):
            look = 'font-size="16" font-weight="600"' if k < bold else 'font-size="14"'
            drawn.append(f'<text x="{x}" y="{y - high[name] / 2 + 26 + k * line:.0f}" text-anchor="middle" fill="{ink}" '
                         f"{look}>{html.escape(words)}</text>")
    heads = "".join(f'<marker id="{c[1:]}" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="5" markerHeight="5" '
                    f'orient="auto"><path d="M0 0 8 4 0 8z" fill="{c}"/></marker>' for c in (power, signal))
    return (f'<svg viewBox="0 0 {len(columns) * (wide + gap) - gap + 20} {full:.0f}" role="img" '
            f'aria-label="Block diagram"><defs>{heads}</defs>' + "".join(drawn + labels) + "</svg>")


def draw(home, plan):
    say = lambda text: html.escape(str(text))
    guess = lambda item: "" if item.get("by") == USER else f" <mark>our guess</mark><small>{say(item.get('by', ''))}</small>"
    asked = plan.get("questions", {}).values()

    def entry(q):
        about = f" <small>About: {say(q['box'])}</small>" if q.get("box") else ""
        options = "<ul>" + "".join(f"<li>{say(o)}</li>" for o in q["options"]) + "</ul>" if q.get("options") else ""
        answer = f"<div>{say(q['answer'])}{guess(q)}</div>" if q.get("answer") else ""
        return f"<b>{say(q['ask'])}</b>{about}{answer}{options}"

    parts = [("Changed since you approved it", map(say, changed(home))),
             ("Questions for you", [entry(q) for q in asked if not q.get("answer")]),
             ("How it behaves", [say(b["says"]) + guess(b) for b in plan.get("behavior", [])]),
             ("Guesses to check", [entry(q) for q in asked if q.get("answer") and q.get("by") != USER] + [
                 f"<b>{say(name)}</b><br>{say(box['does'])}{guess(box)}" for name, box in plan.get("boxes", {}).items()
                 if box.get("by") != USER]),
             ("What you told us", [entry(q) for q in asked if q.get("answer") and q.get("by") == USER])]
    size = plan.get("size_mm")
    picture = diagram(plan) if plan.get("boxes") else ""
    return (f'<!DOCTYPE html><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width"><title>{say(home.name)}: plan</title><style>{STYLE}</style>'
            f"<h1>{say(home.name)}: what it will do</h1><p>{say(plan.get('brief', ''))}"
            + (f" At most {size[0]:g} x {size[1]:g} mm." if size else "") +
            "</p>"
            "<p><small>Solid orange lines carry power and dashed blue lines carry signals. Dashed yellow boxes are our "
            f"guesses.</small></p><div>{picture}</div>"
            + "".join(f"<h2>{title}</h2><ul><li>" + "</li><li>".join(items) + "</li></ul>"
                      for title, found in parts if (items := list(found))))


def broken(code, message, refs=(), nets=()):
    return finding("error", code, message, refs, nets, fix="Change the design to match, or change the plan and have the "
                   "user approve it again")


def inspect(home, design, unsure):
    """Where the schematic departs from the plan."""
    plan = home.spec.get("plan")
    if not plan:
        return
    boxes, members = plan.get("boxes", {}), {}
    for ref, part in design.parts.items():
        members.setdefault(part["fields"].get("Block"), []).append(ref)
    planned = {area for name in boxes for area in areas(boxes, name)}
    for name in boxes:
        for area in areas(boxes, name):
            if area not in members:
                yield broken("plan_missing", f"The plan has {area}, and no part in the schematic belongs to it")
    for area in members.keys() - planned:
        refs = [ref for ref in members[area] if design.kind(ref) not in LOOSE]
        if refs:
            yield broken("plan_extra", f"The schematic has {area}, which is not in the plan" if area else
                         "These parts belong to no box of the plan; give each its block", refs)
    nets = {area: {pin["net"] for ref in refs for pin in design.parts[ref]["pins"].values()
                   if not is_ground(pin["net"]) and not pin["net"].startswith("unconnected-")}
            for area, refs in members.items()}
    feeds, reported = {}, []
    for link in plan.get("links", []):
        power, ends = "power" in link, [areas(boxes, link[end]) for end in ("from", "to")]
        shared = {(a, b): {n for n in nets.get(a, set()) & nets.get(b, set()) if powers(design, n) == power
                           and (power or used(design, n, members[a]) and used(design, n, members[b]))}
                  for a in ends[0] for b in ends[1]}
        for area in (*ends[0], *ends[1]):
            if area in members and not any(found for pair, found in shared.items() if area in pair):
                other = link["to"] if area in ends[0] else link["from"]
                if (pair := {area, other, str(power)}) in reported:
                    continue
                reported.append(pair)
                yield broken("plan_link", f"The plan links {area} with {other} ({carries(link)}), and they share no "
                             f"{'supply' if power else 'signal'} net")
        joint = set().union(*shared.values())
        if power:
            feeds.setdefault(link["to"], set()).update(joint)
            stated, known = re.search(r"(\d+(?:\.\d+)?) ?V\b", link["power"]), {design.volts(n) for n in joint} - {None}
            if stated and known and not any(abs(v - float(stated[1])) <= 0.1 * float(stated[1]) for v in known):
                yield broken("plan_link", f"The plan feeds {link['to']} with {link['power']}, and the design with "
                             f"{', '.join(f'{v:g} V' for v in sorted(known))}", nets=sorted(joint))
    yield from behaves(home, design, plan, members, feeds, unsure)


def powers(design, net):
    return design.is_supply(net) or any(design.pin(node)["type"].startswith("power") for node in design.nets[net])


def used(design, net, refs):
    """Whether a chip, plug or the like of these parts is on a signal, directly or behind a resistor."""
    near = {net, *(n for n in design.reach(net) if not (is_ground(n) or powers(design, n)))}
    return any(ref in refs and design.kind(ref) not in ("R", "C", "L") for n in near for ref, _ in design.nets.get(n, ()))


def behaves(home, design, plan, members, feeds, unsure):
    """Simulates each behavior that says what stays on and what goes off."""
    normal = None
    for item in plan.get("behavior", []):
        off, on = item.get("off", []), item.get("on", [])
        if not (item.get("without") and off + on):
            unsure.append(f"In the plan, but no check can test it: {item['says']}")
            continue
        refs = {ref for name in item["without"] for area in areas(plan["boxes"], name) for ref in members.get(area, ())
                if design.kind(ref) in ("J", "SW", "BT")}
        if not refs:
            yield broken("plan_behavior", f"{item['says']} But {', '.join(item['without'])} has no switch or connector")
            continue
        try:
            if not normal:
                whole = Circuit(home.pro)
                normal = powered(whole)
            pins = {f"{ref}.{next(p for r, p in whole.nets[net] if r == ref)}": None if ref in refs else supply
                    for (ref, net), supply in whole.sources.items()}
            closed = [ref for ref in home.spec.get("closed", []) if ref not in refs]
            cut = powered(Circuit(home.pro, changes={"closed": closed, "sources": pins}))
        except (ValueError, RuntimeError) as problem:
            yield broken("plan_behavior", f"{item['says']} This was not tested: {problem}")
            continue
        for name in off + on:
            for net in sorted(feeds.get(name, ())):
                before, after = normal[net], cut[net]
                if not before[1]:
                    yield broken("plan_behavior", f"{item['says']} But {net}, which feeds {name}, is at "
                                 f"{before[0]:.1f} V even before that", nets=[net])
                elif name in off and after[0] > 0.1 * before[0] or name in on and not after[1]:
                    yield broken("plan_behavior", f"{item['says']} But in the simulation {net}, which feeds "
                                 f"{name}, is then at {after[0]:.1f} V", nets=[net])


def powered(circuit):
    """Each net's voltage and whether that is within its plan."""
    (op,), planned = circuit.run("op"), rails(circuit)
    return {net: (volts := abs(last(op, net)), planned[net][0] <= last(op, net) <= planned[net][1] if net in planned
                  else volts > 0.5) for net in circuit.nets}


def too_big(home, board):
    limit, box = home.spec.get("plan", {}).get("size_mm"), frame(board)
    size = [box.GetWidth() / MM, box.GetHeight() / MM]
    if limit and any(a > b + 0.1 for a, b in zip(sorted(size), sorted(limit))):
        yield broken("plan_size", f"The board is {size[0]:.1f} x {size[1]:.1f} mm; the plan allows {limit[0]:g} x "
                     f"{limit[1]:g} mm")


TOOLS = [plan]
