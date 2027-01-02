"""Printed words, labels and logos."""
from svgelements import SVG, Arc, Close, CubicBezier, Line, Path as SvgPath, QuadraticBezier, Shape

from .kicad import MM, Project, frame, outline, pcbnew, point
from .layout import tidy_labels

GROUP = "copperio silkscreen"


def along(piece):
    """Spots on one piece of a path: both ends of a straight one, so that corners stay sharp, and many on a curve."""
    if isinstance(piece, (Line, Close)):
        return [piece.start, piece.end] if piece.start and piece.end else []
    if not isinstance(piece, (QuadraticBezier, CubicBezier, Arc)):
        return []
    n = max(8, min(400, int(piece.length(error=1e-2) * 2)))
    return [piece.point(i / n) for i in range(n + 1)]


def logo_shape(path, width, corner, mirror):
    """The filled areas of an SVG as one polygon set, width mm across, with its top-left at corner."""
    drawn = []
    for item in SVG.parse(path, reify=True).elements():
        if isinstance(item, Shape) and item.fill is not None and item.fill.value is not None:
            loops = map(SvgPath, SvgPath(item).as_subpaths())
            drawn.append([[spot for piece in loop for spot in along(piece)] for loop in loops])
    spots = [spot for loops in drawn for loop in loops for spot in loop]
    if not spots:
        raise ValueError(f"{path} has no filled shapes to print; convert strokes and text to paths")
    left, right, top = min(p.x for p in spots), max(p.x for p in spots), min(p.y for p in spots)
    scale = width * MM / (right - left)
    art = pcbnew.SHAPE_POLY_SET()
    for loops in drawn:
        area = pcbnew.SHAPE_POLY_SET()
        for loop in loops:
            chain = pcbnew.SHAPE_LINE_CHAIN()
            for p in loop:
                x = right - p.x if mirror else p.x - left
                chain.Append(corner.x + int(x * scale), corner.y + int((p.y - top) * scale))
            chain.SetClosed(True)
            ring = pcbnew.SHAPE_POLY_SET()
            ring.AddOutline(chain)
            area.BooleanXor(ring)
        art.BooleanAdd(area)
    return art


def silkscreen(project: str, texts: list[dict] | None = None, logo: dict | None = None, references: str = "",
               replace: bool = True) -> dict:
    """Print on the board. Millimetres from the outline's top-left corner.
    texts: [{"text", "at": [x, y], "size": 1.0, "rotation", "side": "back"}], centred on at.
    logo: {"svg": file, "at": [x, y] top-left, "width": mm, "side"}; its filled shapes are printed, cut clear of pads.
    references: "arrange" puts every part's label where it reads clearly, "hide" hides them all.
    replace takes off what this tool printed before."""
    home = Project(project)
    board = home.load()
    group = next((g for g in board.Groups() if g.GetName() == GROUP), None)
    if group and replace:
        for item in list(group.GetItems()):
            board.Delete(item.Cast())
    if not group:
        group = pcbnew.PCB_GROUP(board)
        group.SetName(GROUP)
        board.Add(group)
    back = lambda spec: spec.get("side") == "back"

    def put(item, spec):
        item.SetLayer(pcbnew.B_SilkS if back(spec) else pcbnew.F_SilkS)
        board.Add(item)
        group.AddItem(item)

    for spec in texts or []:
        text, size = pcbnew.PCB_TEXT(board), spec.get("size", 1.0)
        text.SetText(spec["text"])
        text.SetMirrored(back(spec))
        text.SetTextSize(pcbnew.VECTOR2I_MM(size, size))
        text.SetTextThickness(int(max(0.15, 0.15 * size) * MM))
        text.SetTextAngleDegrees(spec.get("rotation", 0))
        text.SetPosition(point(board, *spec["at"]))
        put(text, spec)
    printed = len(texts or [])
    if logo:
        art = logo_shape(logo["svg"], logo["width"], point(board, *logo["at"]), back(logo))
        mask = pcbnew.B_Mask if back(logo) else pcbnew.F_Mask
        for pad in board.GetPads():
            if pad.IsOnLayer(mask):
                opening = pcbnew.SHAPE_POLY_SET()
                pad.TransformShapeToPolygon(opening, mask, int(0.15 * MM), 5000, pcbnew.ERROR_OUTSIDE)
                art.BooleanSubtract(opening)
        inside = outline(board)
        inside.Inflate(-int(0.3 * MM), pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, 5000)
        art.BooleanIntersection(inside)
        art.Fracture()
        for i in range(art.OutlineCount()):  # KiCad saves only the first outline of a shape
            shape = pcbnew.PCB_SHAPE(board, pcbnew.SHAPE_T_POLY)
            shape.SetPolyShape(pcbnew.SHAPE_POLY_SET(art.Outline(i)))
            shape.SetFilled(True)
            shape.SetWidth(0)
            put(shape, logo)
        printed += art.OutlineCount() > 0
    labels = [f for f in board.GetFootprints() if not f.GetAttributes() & pcbnew.FP_BOARD_ONLY]
    if references == "hide":
        for shape in labels:
            shape.Reference().SetVisible(False)
    elif references == "arrange":
        tidy_labels(board, [f.GetReference() for f in labels])
    home.save(board)
    limits = frame(board)
    return {"printed": printed,
            "off_the_board": [t["text"] for t in texts or [] if not limits.Contains(point(board, *t["at"]))],
            "labels_hidden": [f.GetReference() for f in labels if not f.Reference().IsVisible()]}


TOOLS = [silkscreen]
