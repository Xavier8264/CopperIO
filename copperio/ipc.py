"""KiCad 11 has no pcbnew module. This is the part of it that CopperIO uses, on KiCad's IPC interface.

A board is loaded once from a headless KiCad, changed here, and sent back when KiCad has to fill, flip or save it."""
import json
import math
import re
import shutil
import subprocess
import tempfile
import threading
import time
import weakref
from collections import Counter, defaultdict
from functools import cache, reduce
from pathlib import Path
from uuid import UUID, uuid4, uuid5

import shapely
from google.protobuf.any_pb2 import Any
from google.protobuf.empty_pb2 import Empty
from kipy.client import KiCadClient
from kipy.errors import ApiError, ConnectionError as Unreachable
from kipy.proto.board import board_commands_pb2 as board_api, board_types_pb2 as kinds
from kipy.proto.common.commands import base_commands_pb2 as base_api, editor_commands_pb2 as editor_api
from kipy.proto.common.types import base_types_pb2 as base, enums_pb2 as enums
from shapely.geometry import LineString, MultiPolygon, Point, Polygon, box as rectangle
from shapely.ops import linemerge, unary_union

from .engine import cli, run

MM = 1_000_000
JOIN = 10_000  # nm, how far apart KiCad lets the ends of outline pieces be

TECHNICAL = ("F_Mask B_Mask F_SilkS B_SilkS F_Adhes B_Adhes F_Paste B_Paste Dwgs_User Cmts_User Eco1_User Eco2_User Edge_Cuts "
             "Margin B_CrtYd F_CrtYd B_Fab F_Fab Rescue").split() + [f"User_{i}" for i in range(1, 46)]
LAYERS = {"F_Cu": 0, "B_Cu": 2} | {f"In{i}_Cu": 2 + 2 * i for i in range(1, 31)} | {
    name: 2 * i + 1 for i, name in enumerate(TECHNICAL)}
globals().update(LAYERS)
TO_IPC = {number: kinds.BoardLayer.Value(f"BL_{name}") for name, number in LAYERS.items()}
FROM_IPC = {value: number for number, value in TO_IPC.items()}

PCB_PAD_T, PCB_VIA_T, PCB_TRACE_T, PCB_ARC_T, PCB_ZONE_T, PCB_SHAPE_T, PCB_TEXT_T, PCB_FOOTPRINT_T, PCB_GROUP_T = range(9)
FP_THROUGH_HOLE, FP_SMD, FP_EXCLUDE_FROM_POS_FILES, FP_EXCLUDE_FROM_BOM, FP_BOARD_ONLY = 1, 2, 4, 8, 16
FLAGS = {FP_EXCLUDE_FROM_POS_FILES: "exclude_from_position_files", FP_EXCLUDE_FROM_BOM: "exclude_from_bill_of_materials",
         FP_BOARD_ONLY: "not_in_schematic"}
SHAPE_T_SEGMENT, SHAPE_T_RECT, SHAPE_T_ARC, SHAPE_T_CIRCLE, SHAPE_T_POLY = (
    "segment", "rectangle", "arc", "circle", "polygon")
ENDS = {"segment": ("start", "end"), "rectangle": ("top_left", "bottom_right"), "arc": ("start", "end"),
        "circle": ("center", "radius_point"), "bezier": ("start", "end")}
PAD_ATTRIB_PTH, PAD_ATTRIB_SMD, PAD_ATTRIB_NPTH = kinds.PT_PTH, kinds.PT_SMD, kinds.PT_NPTH
PAD_SHAPE_CIRCLE, PAD_SHAPE_RECT, PAD_SHAPE_OVAL, PAD_SHAPE_ROUNDRECT = (
    kinds.PSS_CIRCLE, kinds.PSS_RECTANGLE, kinds.PSS_OVAL, kinds.PSS_ROUNDRECT)
PAD_PROP_TESTPOINT = kinds.PFP_TESTPOINT
VIATYPE_BURIED = kinds.VT_BURIED
ZONE_CONNECTION_FULL, ZONE_CONNECTION_THERMAL = kinds.ZCS_FULL, kinds.ZCS_THERMAL
ISLAND_REMOVAL_MODE_ALWAYS = kinds.IRM_ALWAYS
PIN_TYPES = dict(zip(("input output bidirectional tri_state passive free unspecified power_in power_out open_collector "
                      "open_emitter no_connect").split(), range(1, 13)))
LT_POWER, DEGREES_T, FLIP_DIRECTION_LEFT_RIGHT = "power", "degrees", board_api.BFD_LEFT_RIGHT
ERROR_INSIDE, ERROR_OUTSIDE = range(2)
CORNER_STRATEGY_ROUND_ALL_CORNERS, CORNER_STRATEGY_ALLOW_ACUTE_CORNERS = "round", "mitre"

BLANK = """(kicad_pcb (version 20241229) (generator "copperio") (general (thickness 1.6)) (paper "A4") (layers
(0 "F.Cu" signal) (2 "B.Cu" signal) (9 "F.Adhes" user) (11 "B.Adhes" user) (13 "F.Paste" user) (15 "B.Paste" user)
(5 "F.SilkS" user) (7 "B.SilkS" user) (1 "F.Mask" user) (3 "B.Mask" user) (17 "Dwgs.User" user) (19 "Cmts.User" user)
(21 "Eco1.User" user) (23 "Eco2.User" user) (25 "Edge.Cuts" user) (27 "Margin" user) (31 "F.CrtYd" user)
(29 "B.CrtYd" user) (35 "F.Fab" user) (33 "B.Fab" user)) (setup) (net 0 "")%s)"""


class Session:
    """A headless KiCad with one board open. It works on a copy, so nothing appears beside the user's files."""

    def __init__(self, text, beside=None):
        self.folder = tempfile.TemporaryDirectory(prefix="copperio")
        self.file, self.lock = Path(self.folder.name) / "board.kicad_pcb", threading.Lock()
        self.file.write_text(text, encoding="utf-8")
        for suffix in (".kicad_pro", ".kicad_dru") if beside else ():
            if beside.with_suffix(suffix).exists():
                shutil.copy(beside.with_suffix(suffix), self.file.with_suffix(suffix))
        socket, said = Path(self.folder.name) / "api.sock", Path(self.folder.name) / "kicad.log"
        with said.open("w") as log:
            process = subprocess.Popen([cli(), "api-server", "--socket", str(socket), str(self.file)],
                                       stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        self.close = weakref.finalize(self, stop, process, self.folder)
        self.client = KiCadClient(f"ipc://{socket}", "copperio", "", 300_000)
        threading.Thread(target=hang_up, args=(process, self.client), daemon=True).start()
        for _ in range(1200):
            try:
                self.client.send(base_api.Ping(), Empty)
                break
            except (ApiError, Unreachable):
                if process.poll() is not None:
                    raise RuntimeError(f"KiCad could not open the board: {said.read_text(errors='replace').strip()}")
                time.sleep(0.05)
        else:
            raise RuntimeError("KiCad did not start within a minute")
        found = self.send(editor_api.GetOpenDocuments(type=base.DOCTYPE_PCB), editor_api.GetOpenDocumentsResponse)
        if not found.documents:
            raise ValueError("KiCad could not read the board")
        self.document = found.documents[0]

    def send(self, request, answer):
        with self.lock:
            try:
                return self.client.send(request, answer)
            except Unreachable as error:
                raise RuntimeError(f"KiCad stopped during {type(request).__name__}") from error

    def items(self, request, protos=(), answer=None):
        """Send items and return those KiCad answers with."""
        request.header.document.CopyFrom(self.document)
        for proto in protos:
            request.items.add().Pack(proto)
        reply = self.send(request, answer or editor_api.GetItemsResponse)
        results = next((getattr(reply, name) for name in ("created_items", "updated_items", "flipped_items", "items")
                        if hasattr(reply, name)), ())
        for result in results:
            if not isinstance(result, Any) and result.status.code != editor_api.ISC_OK:
                raise RuntimeError(f"KiCad refused a change: {result.status.error_message or result.status.code}")
        return [unpack(r if isinstance(r, Any) else r.item) for r in results]

    def text(self):
        return self.send(editor_api.SaveDocumentToString(document=self.document),
                         editor_api.SavedDocumentResponse).contents


def hang_up(process, client):
    """End the wait for an answer when KiCad crashes."""
    process.wait()
    if client.connected:
        client._conn.close()


def stop(process, folder):
    process.terminate()
    try:
        process.wait(5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
    folder.cleanup()


@cache
def scratch():
    return Session(BLANK % "")


def unpack(packed):
    proto = getattr(kinds, packed.type_url.rsplit(".", 1)[1])()
    packed.Unpack(proto)
    return proto


def fresh():
    return str(uuid4())


class VECTOR2I(tuple):
    __slots__ = ()

    def __new__(cls, x=0, y=0):
        return super().__new__(cls, (int(x), int(y)) if not isinstance(x, tuple) else x)

    x, y = property(lambda self: self[0]), property(lambda self: self[1])

    def __add__(self, other):
        return VECTOR2I(self[0] + other[0], self[1] + other[1])

    def __sub__(self, other):
        return VECTOR2I(self[0] - other[0], self[1] - other[1])

    def __truediv__(self, by):
        return VECTOR2I(self[0] / by, self[1] / by)


def VECTOR2I_MM(x, y):
    return VECTOR2I(round(x * MM), round(y * MM))


def read(proto):
    return VECTOR2I(proto.x_nm, proto.y_nm)


def write(proto, spot):
    proto.x_nm, proto.y_nm = int(spot[0]), int(spot[1])


def accessors(owner, **paths):
    """Give a class pcbnew's Get, Set and Is methods for values its messages hold."""
    for name, path in paths.items():
        *way, last = path.split(".")

        def get(self, *_, way=way, last=last):
            value = getattr(reduce(getattr, way, self), last)
            return read(value) if isinstance(value, base.Vector2) else value

        def put(self, value, way=way, last=last):
            holder = reduce(getattr, way, self)
            if isinstance(getattr(holder, last), base.Vector2):
                write(getattr(holder, last), value)
            else:
                setattr(holder, last, value)

        for method, does in ((f"Get{name}", get), (f"Is{name}", get), (f"Set{name}", put)):
            if method not in vars(owner):
                setattr(owner, method, does)


class EDA_ANGLE:
    def __init__(self, degrees, unit=DEGREES_T):
        self.degrees = degrees

    def AsRadians(self):
        return math.radians(self.degrees)


def upright(degrees):
    """An angle above -180 and up to 180, as pcbnew gives them."""
    return 180 - (180 - degrees) % 360


class BOX2I:
    def __init__(self, bounds=None):
        self.left, self.top, self.right, self.bottom = map(round, bounds or (0, 0, 0, 0))
        self.empty = not bounds

    GetLeft = GetX = lambda self: self.left
    GetTop = GetY = lambda self: self.top
    GetRight, GetBottom = lambda self: self.right, lambda self: self.bottom

    def GetWidth(self):
        return self.right - self.left

    def GetHeight(self):
        return self.bottom - self.top

    def GetOrigin(self):
        return VECTOR2I(self.left, self.top)

    def GetEnd(self):
        return VECTOR2I(self.right, self.bottom)

    def Centre(self):
        return VECTOR2I((self.left + self.right) // 2, (self.top + self.bottom) // 2)

    GetCenter = Centre

    def Merge(self, other):
        if self.empty:
            self.__init__((other.left, other.top, other.right, other.bottom))
        elif not other.empty:
            self.__init__((min(self.left, other.left), min(self.top, other.top),
                           max(self.right, other.right), max(self.bottom, other.bottom)))

    def Inflate(self, by):
        self.__init__((self.left - by, self.top - by, self.right + by, self.bottom + by))

    def Contains(self, other):
        a = other if isinstance(other, BOX2I) else BOX2I((*other, *other))
        return self.left <= a.left and self.top <= a.top and self.right >= a.right and self.bottom >= a.bottom

    def Intersects(self, other):
        return (self.left <= other.right and other.left <= self.right
                and self.top <= other.bottom and other.top <= self.bottom)


def around(shape):
    return BOX2I(shape.bounds) if not shape.is_empty else BOX2I()


def steps(radius, error):
    """Segments per quarter circle that keep within error of the arc."""
    return max(2, math.ceil(math.pi / 4 / math.acos(1 - min(error / radius, 0.3)))) if radius else 2


def grow(shape, by, error=1000, join="round"):
    return shape.buffer(by, quad_segs=steps(abs(by), error), join_style=join, mitre_limit=10) if by else shape


def disc(spot, diameter):
    return grow(Point(spot), diameter / 2)


def sweep(points, width):
    points = list(points)
    line = LineString(points) if len(set(points)) > 1 else Point(points[0])
    return grow(line, width / 2)


def middle(a, b, c):
    """Centre of the circle through three points, None when they are in line."""
    (ux, uy), (vx, vy) = (b[0] - a[0], b[1] - a[1]), (c[0] - a[0], c[1] - a[1])
    twice = 2 * (ux * vy - uy * vx)
    if not twice:
        return None
    u, v = ux * ux + uy * uy, vx * vx + vy * vy
    return a[0] + (vy * u - uy * v) / twice, a[1] + (ux * v - vx * u) / twice


def sweep_angle(a, b, c, centre):
    """Radians turned from a to c by way of b, in the board's axes."""
    first, via, last = (math.atan2(p[1] - centre[1], p[0] - centre[0]) for p in (a, b, c))
    turn = (last - first) % math.tau
    return turn if (via - first) % math.tau <= turn else turn - math.tau


def arc_line(a, b, c, error=1000):
    centre = middle(a, b, c)
    if not centre:
        return [a, c]
    radius, turn = math.dist(a, centre), sweep_angle(a, b, c, centre)
    count = max(1, math.ceil(abs(turn) / (math.pi / 2) * steps(radius, error)))
    first = math.atan2(a[1] - centre[1], a[0] - centre[0])
    return [a, *(tuple(centre[k] + radius * f(first + turn * i / count) for k, f in enumerate((math.cos, math.sin)))
                 for i in range(1, count)), c]


def line_of(proto):
    """The corners of a polyline, its arcs cut into short lines."""
    found = []
    for node in proto.nodes:
        found += [read(node.point)] if node.HasField("point") else arc_line(*(read(p) for p in (
            node.arc.start, node.arc.mid, node.arc.end)))
    return found


def area_of(protos):
    """Polygons as one shape. KiCad joins holes to the outline by slits, which buffer(0) undoes."""
    found = []
    for proto in protos:
        rings = [line_of(line) for line in (proto.outline, *proto.holes)]
        if len(rings[0]) > 2:
            shape = Polygon(rings[0], [r for r in rings[1:] if len(r) > 2])
            found.append(shape if shape.is_valid else shape.buffer(0))
    return unary_union(found) if len(found) > 1 else found[0] if found else MultiPolygon()


def write_area(proto, shape):
    del proto.polygons[:]
    for part in pieces(shape):
        added = proto.polygons.add()
        for ring, line in ((part.exterior, added.outline), *((hole, added.holes.add()) for hole in part.interiors)):
            line.closed = True
            for x, y in ring.coords[:-1]:
                write(line.nodes.add().point, (round(x), round(y)))


def pieces(shape):
    return [p for p in shapely.get_parts(shape) if p.geom_type == "Polygon" and not p.is_empty]


class SHAPE_LINE_CHAIN:
    def __init__(self, points=(), polygon=None):
        self.points, self.polygon = list(points), polygon

    def Append(self, x, y=None):
        self.points.append(VECTOR2I(x, y) if y is not None else VECTOR2I(*x))

    def SetClosed(self, closed):
        pass

    def PointCount(self):
        return len(self.points)

    def CPoint(self, i):
        return self.points[i]

    def Area(self):
        return Polygon(self.points).area

    def Distance(self, spot, outline_only=False):
        ring = LineString([*self.points, self.points[0]])
        return (ring if outline_only else Polygon(self.points)).distance(Point(spot))


class Shape:
    """What GetEffectiveShape gives: something to measure against."""

    def __init__(self, shape):
        self.shape = shape

    def Collide(self, other, clearance=0):
        gap = self.shape.distance(other.shape if isinstance(other, Shape) else Point(other))
        return gap == 0 or gap < clearance

    def BBox(self):
        return around(self.shape)


class SHAPE_POLY_SET(Shape):
    def __init__(self, source=None):
        self.solid, self.draft, self.chains = MultiPolygon(), [], None
        if source is not None:
            self.shape = source.polygon if isinstance(source, SHAPE_LINE_CHAIN) and source.polygon else (
                Polygon(source.points) if isinstance(source, SHAPE_LINE_CHAIN) else
                source.shape if isinstance(source, SHAPE_POLY_SET) else source)

    @property
    def shape(self):
        if self.draft:
            drawn, self.draft = [Polygon(points) for points in self.draft if len(points) > 2], []
            self.shape = unary_union([self.solid, *(p if p.is_valid else p.buffer(0) for p in drawn)])
        return self.solid

    @shape.setter
    def shape(self, value):
        self.solid, self.chains = value, None

    def outlines(self):
        if self.draft or self.chains is None:
            parts = pieces(self.shape)
            chain = lambda ring, part=None: SHAPE_LINE_CHAIN(
                [VECTOR2I(round(x), round(y)) for x, y in ring.coords[:-1]], part)
            self.chains = [(chain(p.exterior, p), [chain(hole) for hole in p.interiors]) for p in parts]
        return self.chains

    def NewOutline(self):
        self.draft.append([])

    def Append(self, x, y=None):
        self.draft[-1].append((x, y) if y is not None else tuple(x))

    def AddOutline(self, chain):
        self.draft.append(list(chain.points))

    def AddPolygon(self, points):
        self.draft.append([tuple(p) for p in points])

    def DeletePolygon(self, index):
        self.shape = MultiPolygon([p for i, p in enumerate(pieces(self.shape)) if i != index])

    def OutlineCount(self):
        return len(self.outlines())

    def Outline(self, i):
        return self.outlines()[i][0]

    def HoleCount(self, i):
        return len(self.outlines()[i][1])

    def Hole(self, i, hole):
        return self.outlines()[i][1][hole]

    def Area(self):
        return self.shape.area

    def Contains(self, spot):
        return self.shape.intersects(Point(spot))

    def Move(self, by):
        self.shape = shapely.transform(self.shape, lambda points: points + (by[0], by[1]))

    def Inflate(self, by, corners, error):
        self.shape = grow(self.shape, by, error, corners)

    def Simplify(self):
        self.shape = unary_union(self.shape)

    def BooleanAdd(self, other):
        self.shape = self.shape.union(other.shape)

    def BooleanSubtract(self, other):
        self.shape = self.shape.difference(other.shape)

    def BooleanIntersection(self, other):
        self.shape = self.shape.intersection(other.shape)

    def BooleanXor(self, other):
        self.shape = self.shape.symmetric_difference(other.shape)

    def Fracture(self):
        """Cut every polygon with a hole through that hole, until none has any."""
        whole, waiting = [], pieces(self.shape)
        while waiting:
            part = waiting.pop()
            if not part.interiors:
                whole.append(part)
                continue
            left, top, right, bottom = part.bounds
            cut = round(Polygon(part.interiors[0]).centroid.x)
            for side in (rectangle(left, top, cut, bottom), rectangle(cut, top, right, bottom)):
                waiting += pieces(part.intersection(side))
        self.shape = MultiPolygon(whole)


class LSET(list):
    def AddLayer(self, layer):
        self.append(layer)

    def Seq(self):
        return self

    def CuStack(self):
        return sorted((layer for layer in self if layer % 2 == 0), key=TO_IPC.get)

    @staticmethod
    def AllCuMask(count=32):
        return LSET([F_Cu, *(2 + 2 * i for i in range(1, count - 1)), B_Cu])


class LIB_ID:
    def __init__(self, library, name):
        self.library, self.name = library, name

    def GetLibItemName(self):
        return self.name


class KIID_PATH(str):
    pass


class NETINFO_ITEM:
    def __init__(self, board, name):
        self.name, self.code = name, 0

    def GetNetname(self):
        return self.name

    def SetNetname(self, name):
        self.name = name

    def GetNetCode(self):
        return self.code


def move(proto, place, turn):
    """Put every position in a message through place, and turn its text and pads by degrees."""
    for field, value in proto.ListFields():
        if field.type != field.TYPE_MESSAGE or field.name in ("custom_shapes", "solder_mask", "border"):
            continue
        for part in value if hasattr(value, "add") else (value,):
            if isinstance(part, base.Vector2):
                if field.name not in ("size", "offset", "diameter", "trapezoid_delta", "hatching_offset", "knockout_margin",
                                      "transform_origin_offset", "anchor"):
                    write(part, place(read(part)))
            elif isinstance(part, (kinds.PadStack, base.TextAttributes)):
                part.angle.value_degrees = (part.angle.value_degrees + turn) % 360
            elif isinstance(part, base.GraphicShape) and turn % 90 and part.HasField("rectangle"):
                shape = rectangle(*read(part.rectangle.top_left), *read(part.rectangle.bottom_right))
                write_area(part.polygon, shape)
                move(part, place, turn)
            else:
                move(part, place, turn)


def turned(centre, degrees):
    c, s = math.cos(math.radians(degrees)), math.sin(math.radians(degrees))
    return lambda p: (round(centre[0] + (p[0] - centre[0]) * c + (p[1] - centre[1]) * s),
                      round(centre[1] - (p[0] - centre[0]) * s + (p[1] - centre[1]) * c))


class BOARD_ITEM:
    KIND = TYPE = None

    def __init__(self, parent=None, proto=None):
        self.parent, self.proto = parent, proto or self.KIND()
        if not proto:
            self.proto.id.value, self.proto.locked = fresh(), base.LS_UNLOCKED
            self.start()

    def start(self):
        """Fill in what KiCad gives a new item."""

    def pack(self):
        return self.proto

    @property
    def board(self):
        return self.parent if isinstance(self.parent, BOARD) else self.parent and self.parent.board

    @property
    def m_Uuid(self):
        return self

    def AsString(self):
        return self.proto.id.value

    def Cast(self):
        return self

    def Type(self):
        return self.TYPE

    def GetParentFootprint(self):
        return self.parent if isinstance(self.parent, FOOTPRINT) else None

    def Duplicate(self):
        proto = self.KIND()
        proto.CopyFrom(self.pack())
        proto.id.value = fresh()
        return type(self)(self.parent, proto)

    def IsLocked(self):
        return self.proto.locked == base.LS_LOCKED

    def SetLocked(self, locked):
        self.proto.locked = base.LS_LOCKED if locked else base.LS_UNLOCKED

    def GetLayer(self):
        return FROM_IPC.get(self.proto.layer, -1)

    def SetLayer(self, layer):
        self.proto.layer = TO_IPC[layer]

    def IsOnLayer(self, layer):
        return self.GetLayer() == layer

    def Move(self, by):
        move(self.proto, lambda p: (p[0] + by[0], p[1] + by[1]), 0)

    def Rotate(self, centre, angle):
        move(self.proto, turned(centre, angle.degrees), angle.degrees)

    def solid(self, layer=None):
        """The shape on one layer, in nm."""
        return MultiPolygon()

    def GetBoundingBox(self, *_):
        return around(self.solid())

    def GetEffectiveShape(self, layer=None):
        return Shape(self.solid(layer))

    def HitTest(self, spot, accuracy=0):
        return self.solid().distance(Point(spot)) <= accuracy

    def TransformShapeToPolygon(self, poly, layer, clearance, error, side):
        poly.shape = poly.shape.union(grow(self.solid(layer), clearance))


class Text:
    """Shared by free text and fields; `words` is the BoardText message."""

    @property
    def style(self):
        return self.words.text.attributes

    def dress(self):
        style = self.style
        style.horizontal_alignment, style.vertical_alignment = enums.HA_CENTER, enums.VA_CENTER
        style.line_spacing, style.visible, style.multiline, style.stroke_width.value_nm = 1, True, True, 150_000
        write(style.size, (MM, MM))
        write(self.words.text.position, (0, 0))
        style.angle.value_degrees = 0
        self.words.layer = TO_IPC[F_SilkS]

    def GetLayer(self):
        return FROM_IPC.get(self.words.layer, -1)

    def SetLayer(self, layer):
        self.words.layer = TO_IPC[layer]

    def GetBoundingBox(self, *_):
        text, at = base.Text(), self.GetPosition()
        text.CopyFrom(self.words.text)
        write(text.position, (0, 0))
        left, top, right, bottom = self.board.extents(text.SerializeToString(deterministic=True))
        return BOX2I((left + at.x, top + at.y, right + at.x, bottom + at.y))

    def solid(self, layer=None):
        request = base_api.GetTextAsShapes()
        request.text.add().text.CopyFrom(self.words.text)
        drawn = self.board.session.send(request, base_api.GetTextAsShapesResponse).text_with_shapes
        return unary_union([graphic(shape) for text in drawn for shape in text.shapes.shapes])


accessors(Text, Text="words.text.text", Mirrored="style.mirrored", KeepUpright="style.keep_upright",
          TextSize="style.size", TextThickness="style.stroke_width.value_nm",
          TextAngleDegrees="style.angle.value_degrees", Position="words.text.position", Visible="style.visible")


class PCB_TEXT(Text, BOARD_ITEM):
    KIND, TYPE = kinds.BoardText, PCB_TEXT_T

    words = property(lambda self: self.proto)

    def start(self):
        self.dress()


class FIELD(Text, BOARD_ITEM):
    KIND, TYPE = kinds.Field, PCB_TEXT_T

    words = property(lambda self: self.proto.text)

    def __init__(self, parent, proto):
        self.parent, self.proto = parent, proto

    def SetVisible(self, visible):
        self.proto.visible = self.style.visible = visible

    def AsString(self):
        return self.words.id.value


accessors(FIELD, Name="proto.name")


def curve(proto):
    a, b, c, d = map(read, (proto.start, proto.control1, proto.control2, proto.end))
    return [tuple((1 - t) ** 3 * a[k] + 3 * (1 - t) ** 2 * t * b[k] + 3 * (1 - t) * t * t * c[k] + t ** 3 * d[k]
                  for k in (0, 1)) for t in (i / 32 for i in range(33))]


def graphic(proto):
    """The painted area of a graphic shape."""
    kind, width = proto.WhichOneof("geometry"), proto.attributes.stroke.width.value_nm
    shape = getattr(proto, kind)
    if kind == "segment":
        return sweep((read(shape.start), read(shape.end)), width)
    if kind == "arc":
        return sweep(arc_line(read(shape.start), read(shape.mid), read(shape.end)), width)
    if kind == "bezier":
        return sweep(curve(shape), width)
    if kind == "circle":
        inside = disc(read(shape.center), 2 * math.dist(read(shape.center), read(shape.radius_point)))
    elif kind == "rectangle":
        (a, b), (c, d) = read(shape.top_left), read(shape.bottom_right)
        inside = rectangle(min(a, c), min(b, d), max(a, c), max(b, d))
        if shape.corner_radius.value_nm:
            inside = grow(inside.buffer(-shape.corner_radius.value_nm, join_style="mitre"), shape.corner_radius.value_nm)
    else:
        inside = area_of(shape.polygons)
    return grow(inside if proto.attributes.fill.fill_type == base.GFT_FILLED else inside.boundary, width / 2)


class PCB_SHAPE(BOARD_ITEM):
    KIND, TYPE = kinds.BoardGraphicShape, PCB_SHAPE_T

    def __init__(self, parent=None, kind=SHAPE_T_SEGMENT):
        """kind is a shape's name or, for one KiCad sent, its message."""
        super().__init__(parent, None if isinstance(kind, str) else kind)
        if isinstance(kind, str):
            getattr(self.proto.shape, kind).SetInParent()
            for end in ENDS.get(kind, ()):
                write(getattr(self.form, end), (0, 0))

    def start(self):
        self.proto.layer = TO_IPC[F_SilkS]
        self.proto.shape.attributes.stroke.width.value_nm = 100_000
        self.proto.shape.attributes.stroke.style = enums.SLS_SOLID
        self.proto.shape.attributes.fill.fill_type = base.GFT_UNFILLED

    @property
    def form(self):
        return getattr(self.proto.shape, self.GetShape())

    def GetShape(self):
        return self.proto.shape.WhichOneof("geometry")

    def GetStart(self):
        return read(getattr(self.form, ENDS[self.GetShape()][0])) if self.GetShape() in ENDS else VECTOR2I()

    def GetEnd(self):
        return read(getattr(self.form, ENDS[self.GetShape()][1])) if self.GetShape() in ENDS else VECTOR2I()

    def SetStart(self, spot):
        write(getattr(self.form, ENDS[self.GetShape()][0]), spot)

    SetCenter = SetStart

    def SetEnd(self, spot):
        write(getattr(self.form, ENDS[self.GetShape()][1]), spot)

    def SetArcGeometry(self, start, mid, end):
        for name, spot in (("start", start), ("mid", mid), ("end", end)):
            write(getattr(self.form, name), spot)

    def SetPolyShape(self, poly):
        write_area(self.form, poly.shape)

    def GetPolyShape(self):
        return SHAPE_POLY_SET(area_of(self.form.polygons))

    def SetFilled(self, filled):
        self.proto.shape.attributes.fill.fill_type = base.GFT_FILLED if filled else base.GFT_UNFILLED

    def GetLength(self):
        return LineString(self.path()).length

    def path(self):
        """The centre line, closed shapes ending where they start."""
        kind, form = self.GetShape(), self.form
        if kind == "segment":
            return [read(form.start), read(form.end)]
        if kind == "arc":
            return arc_line(read(form.start), read(form.mid), read(form.end))
        if kind == "bezier":
            return curve(form)
        filled = base.GraphicShape()
        filled.CopyFrom(self.proto.shape)
        filled.attributes.fill.fill_type, filled.attributes.stroke.width.value_nm = base.GFT_FILLED, 0
        return list(pieces(graphic(filled))[0].exterior.coords)

    def solid(self, layer=None):
        return graphic(self.proto.shape)


accessors(PCB_SHAPE, Width="proto.shape.attributes.stroke.width.value_nm")


class BOARD_CONNECTED_ITEM(BOARD_ITEM):
    net = None

    def __init__(self, parent=None, proto=None):
        super().__init__(parent, proto)
        if proto and self.link.name and self.board:
            self.net = self.board.net(self.link.name)

    link = property(lambda self: self.proto.net)

    def pack(self):
        self.link.Clear()
        self.link.name = self.GetNetname()
        return self.proto

    def GetNetname(self):
        return self.net.name if self.net else ""

    def GetNetCode(self):
        return self.net.code if self.net else 0

    def SetNet(self, net):
        self.net = net

    def SetNetCode(self, code):
        self.net = self.board.nets[code] if code else None


class PCB_TRACK(BOARD_CONNECTED_ITEM):
    KIND, TYPE = kinds.Track, PCB_TRACE_T

    def GetLength(self):
        return math.dist(self.GetStart(), self.GetEnd())

    def HasHole(self):
        return False

    def ends(self, layer):
        return [disc(end, self.GetWidth() - 10) for end in (self.GetStart(), self.GetEnd())]

    def layers(self):
        return [self.GetLayer()]

    def path(self):
        return [self.GetStart(), self.GetEnd()]

    def solid(self, layer=None):
        return sweep(self.path(), self.GetWidth())


accessors(PCB_TRACK, Start="proto.start", End="proto.end", Position="proto.start", Width="proto.width.value_nm")


class PCB_ARC(PCB_TRACK):
    KIND, TYPE = kinds.Arc, PCB_ARC_T

    def corners(self):
        return self.GetStart(), read(self.proto.mid), self.GetEnd()

    def GetCenter(self):
        return VECTOR2I(*map(round, middle(*self.corners())))

    def GetAngle(self):
        return EDA_ANGLE(math.degrees(sweep_angle(*self.corners(), middle(*self.corners()))))

    def GetLength(self):
        centre = middle(*self.corners())
        return abs(sweep_angle(*self.corners(), centre)) * math.dist(centre, self.GetStart()) if centre else super().GetLength()

    def path(self):
        return arc_line(*self.corners())


accessors(PCB_ARC, Mid="proto.mid")


class Stack:
    """Shared by pads and vias, which have a pad stack. KiCad joins pads that just touch, but not round vias: REACH."""

    @property
    def stack(self):
        return self.proto.pad_stack

    def copper(self, layer=None):
        """The pad stack's entry for a layer: its own, or the one that stands for all inner or all layers."""
        entries = {FROM_IPC[c.layer]: c for c in self.stack.copper_layers}
        inner = entries.get(In1_Cu) if layer not in (None, F_Cu, B_Cu) else None
        return entries.get(layer) or inner or entries.get(F_Cu) or self.stack.copper_layers[0]

    def ends(self, layer):
        return [grow(self.solid(layer), self.REACH)]

    def GetEffectiveHoleShape(self):
        return SHAPE_POLY_SET(self.drilled())

    def drilled(self):
        width, height = read(self.stack.drill.diameter)
        reach = abs(width - height) / 2
        ends = ((-reach, 0), (reach, 0)) if width > height else ((0, -reach), (0, reach))
        return self.laid(sweep(ends, min(width, height)))

    def laid(self, shape):
        """A shape drawn around the origin, turned and moved to where the pad is."""
        angle, at = math.radians(self.stack.angle.value_degrees), self.GetPosition()
        c, s = math.cos(angle), math.sin(angle)
        return shapely.transform(shape, lambda p: p @ ((c, -s), (s, c)) + (at.x, at.y))


accessors(Stack, Position="proto.position")


SHAPE_POLY_SET.TransformToPolygon = lambda self, poly, error, side: poly.BooleanAdd(self)


class PCB_VIA(Stack, PCB_TRACK):
    KIND, TYPE, REACH = kinds.Via, PCB_VIA_T, -5

    def start(self):
        self.proto.type = kinds.VT_THROUGH
        stack = self.stack
        stack.type, stack.angle.value_degrees = kinds.PST_NORMAL, 0
        stack.layers.extend(TO_IPC[layer] for layer in LSET.AllCuMask())
        stack.drill.shape = kinds.DS_CIRCLE
        self.SetLayerPair(F_Cu, B_Cu)
        entry = stack.copper_layers.add()
        entry.layer, entry.shape = TO_IPC[F_Cu], kinds.PSS_CIRCLE

    GetStart = GetEnd = Stack.GetPosition

    def SetLayerPair(self, first, last):
        self.stack.drill.start_layer, self.stack.drill.end_layer = TO_IPC[first], TO_IPC[last]

    def GetWidth(self, layer=None):
        return self.copper(layer).size.x_nm

    def SetWidth(self, width):
        for entry in self.stack.copper_layers:
            write(entry.size, (width, width))

    def SetDrill(self, width):
        write(self.stack.drill.diameter, (width, width))

    def HasHole(self):
        return True

    def GetLength(self):
        return 0

    def GetLayer(self):
        return FROM_IPC[self.stack.drill.start_layer]

    def IsOnLayer(self, layer):
        return layer % 2 == 0 and self.stack.drill.start_layer <= TO_IPC[layer] <= self.stack.drill.end_layer

    def layers(self):
        return [layer for layer in self.board.copper() if self.IsOnLayer(layer)]

    def solid(self, layer=None):
        return disc(self.GetPosition(), self.GetWidth(layer))


accessors(PCB_VIA, ViaType="proto.type", DrillValue="stack.drill.diameter.x_nm", Drill="stack.drill.diameter.x_nm")


class PAD(Stack, BOARD_CONNECTED_ITEM):
    KIND, TYPE, REACH = kinds.Pad, PCB_PAD_T, 1

    def start(self):
        self.proto.type, stack = kinds.PT_PTH, self.stack
        stack.type, stack.angle.value_degrees = kinds.PST_NORMAL, 0
        stack.drill.shape = kinds.DS_CIRCLE
        stack.drill.start_layer, stack.drill.end_layer = TO_IPC[F_Cu], TO_IPC[B_Cu]
        write(stack.drill.diameter, (0, 0))
        entry = stack.copper_layers.add()
        entry.layer, entry.shape, entry.corner_rounding_ratio = TO_IPC[F_Cu], kinds.PSS_CIRCLE, 0.25
        self.SetPosition((0, 0))

    SMDMask = staticmethod(lambda: LSET([F_Cu, F_Mask, F_Paste]))
    PTHMask = UnplatedHoleMask = staticmethod(lambda: LSET([*LSET.AllCuMask(), F_Mask, B_Mask]))

    def SetShape(self, shape):
        self.copper().shape = shape

    def GetSize(self, layer=None):
        return read(self.copper(layer).size)

    def SetSize(self, size):
        write(self.copper().size, size)

    def GetSizeX(self):
        return self.GetSize().x

    def GetSizeY(self):
        return self.GetSize().y

    def HasHole(self):
        return bool(self.GetDrillSize().x)

    def GetOrientation(self):
        return EDA_ANGLE(self.stack.angle.value_degrees)

    def SetOrientation(self, angle):
        self.stack.angle.value_degrees = angle.degrees % 360

    def SetLayerSet(self, layers):
        del self.stack.layers[:]
        self.stack.layers.extend(TO_IPC[layer] for layer in layers)

    def IsOnLayer(self, layer):
        return TO_IPC[layer] in self.stack.layers

    def layers(self):
        return [layer for layer in self.board.copper() if self.IsOnLayer(layer)]

    def IsOnCopperLayer(self):
        return self.proto.type != kinds.PT_NPTH and any(FROM_IPC[layer] % 2 == 0 for layer in self.stack.layers)

    def GetPrincipalLayer(self):
        return B_Cu if self.IsOnLayer(B_Cu) and not self.IsOnLayer(F_Cu) else F_Cu

    def GetPinType(self):
        name = next((n for n, value in PIN_TYPES.items() if value == self.proto.symbol_pin.type), "")
        return name + "+no_connect" * (self.proto.symbol_pin.no_connect and name != "no_connect")

    def SetPinType(self, kind):
        name, _, rest = kind.partition("+")
        self.proto.symbol_pin.type, self.proto.symbol_pin.no_connect = PIN_TYPES.get(name, 0), bool(rest)

    def SetLocalSolderMaskMargin(self, margin):
        for side in (self.stack.front_outer_layers, self.stack.back_outer_layers):
            side.solder_mask_settings.solder_mask_margin.value_nm = margin

    def SetLocalZoneConnection(self, style):
        self.stack.zone_settings.zone_connection = style
        for entry in self.stack.copper_layers:
            entry.zone_settings.zone_connection = style

    def solid(self, layer=None):
        entry = self.copper(layer)
        shape = self.outline(entry, entry.shape)
        if entry.shape == kinds.PSS_CUSTOM:
            shape = unary_union([shape, *(graphic(s.shape) for s in entry.custom_shapes)])
        offset = read(entry.offset)
        return self.laid(shapely.transform(shape, lambda points: points + (offset.x, offset.y)))

    def outline(self, entry, kind):
        width, height = read(entry.size)
        short, x, y = min(width, height), width / 2, height / 2
        if kind == kinds.PSS_CUSTOM:
            return self.outline(entry, entry.custom_anchor_shape)
        if kind in (kinds.PSS_CIRCLE, kinds.PSS_OVAL):
            height = width if kind == kinds.PSS_CIRCLE else height
            reach = abs(width - height) / 2
            return sweep(((-reach, 0), (reach, 0)) if width > height else ((0, -reach), (0, reach)), min(width, height))
        if kind == kinds.PSS_TRAPEZOID:
            dx, dy = (v / 2 for v in read(entry.trapezoid_delta))
            return Polygon([(-x - dy, y + dx), (x + dy, y - dx), (x - dy, -y + dx), (-x + dy, -y - dx)])
        shape, radius = rectangle(-x, -y, x, y), 0
        if kind in (kinds.PSS_ROUNDRECT, kinds.PSS_CHAMFEREDRECT):
            radius, cut, cuts = entry.corner_rounding_ratio * short, entry.chamfer_ratio * short, entry.chamfered_corners
            for flag, sx, sy in ((cuts.top_left, -1, -1), (cuts.top_right, 1, -1), (cuts.bottom_left, -1, 1),
                                 (cuts.bottom_right, 1, 1)):
                if flag and kind == kinds.PSS_CHAMFEREDRECT:
                    shape = shape.difference(Polygon([(sx * x, sy * y), (sx * (x - cut), sy * y), (sx * x, sy * (y - cut))]))
        return grow(shape.buffer(-radius, join_style="mitre"), radius) if radius else shape

    def GetEffectivePolygon(self, layer, side):
        return SHAPE_POLY_SET(self.solid(layer))


accessors(PAD, Number="proto.number", Attribute="proto.type", Property="proto.fab_property",
          DrillSize="stack.drill.diameter", PinFunction="proto.symbol_pin.name",
          LocalClearance="proto.copper_clearance_override.value_nm")


class ZONE(BOARD_CONNECTED_ITEM):
    KIND, TYPE = kinds.Zone, PCB_ZONE_T

    link = property(lambda self: self.proto.copper_settings.net)

    def __init__(self, parent=None, proto=None):
        self.drawn, self.filled = None, {}
        super().__init__(parent, proto)

    def start(self):
        self.proto.type, copper = kinds.ZT_COPPER, self.proto.copper_settings
        copper.clearance.value_nm, copper.min_thickness.value_nm = 500_000, 250_000
        copper.connection.zone_connection = kinds.ZCS_THERMAL
        copper.connection.thermal_spokes.gap.value_nm = copper.connection.thermal_spokes.width.value_nm = 500_000
        copper.fill_mode, copper.island_mode = kinds.ZFM_SOLID, kinds.IRM_ALWAYS
        self.proto.border.style, self.proto.border.pitch.value_nm = kinds.ZBS_DIAGONAL_EDGE, 500_000

    def pack(self):
        if self.drawn and self.drawn.shape is not self.sent:
            write_area(self.proto.outline, self.drawn.shape)
            self.sent = self.drawn.shape
        if self.GetIsRuleArea():
            return self.proto
        return super().pack()

    def Outline(self):
        if not self.drawn:
            self.drawn = SHAPE_POLY_SET(area_of(self.proto.outline.polygons))
            self.sent = self.drawn.shape
        return self.drawn

    def Move(self, by):
        self.drawn, self.filled = None, {}
        super().Move(by)

    def Rotate(self, centre, angle):
        self.drawn, self.filled = None, {}
        super().Rotate(centre, angle)

    def GetIsRuleArea(self):
        return self.proto.type == kinds.ZT_RULE_AREA

    def SetIsRuleArea(self, rule):
        self.proto.type = kinds.ZT_RULE_AREA if rule else kinds.ZT_COPPER

    def GetLayerSet(self):
        return LSET(FROM_IPC[layer] for layer in self.proto.layers)

    def SetLayerSet(self, layers):
        del self.proto.layers[:]
        self.proto.layers.extend(TO_IPC[layer] for layer in layers)

    def SetLayer(self, layer):
        self.SetLayerSet([layer])

    def GetLayer(self):
        return self.GetLayerSet()[0]

    GetFirstLayer = GetLayer

    def IsOnLayer(self, layer):
        return TO_IPC[layer] in self.proto.layers

    def AddPolygon(self, points):
        self.Outline().AddPolygon(points)

    def UnFill(self):
        self.proto.filled, self.filled = False, {}
        del self.proto.filled_polygons[:]

    def fill(self, layer):
        if layer not in self.filled:
            self.filled[layer] = SHAPE_POLY_SET(area_of(
                p for entry in self.proto.filled_polygons if entry.layer == TO_IPC[layer] for p in entry.shapes.polygons))
        return self.filled[layer]

    GetFilledPolysList = fill

    def CalculateFilledArea(self):
        return sum(self.fill(layer).Area() for layer in self.GetLayerSet())

    def HitTestFilledArea(self, layer, spot):
        return self.fill(layer).Contains(spot)


accessors(ZONE, ZoneName="proto.name", AssignedPriority="proto.priority",
          LocalClearance="proto.copper_settings.clearance.value_nm",
          MinThickness="proto.copper_settings.min_thickness.value_nm",
          ThermalReliefGap="proto.copper_settings.connection.thermal_spokes.gap.value_nm",
          ThermalReliefSpokeWidth="proto.copper_settings.connection.thermal_spokes.width.value_nm",
          IslandRemovalMode="proto.copper_settings.island_mode",
          PadConnection="proto.copper_settings.connection.zone_connection", Filled="proto.filled",
          DoNotAllowCopperPour="proto.rule_area_settings.keepout_copper",
          DoNotAllowTracks="proto.rule_area_settings.keepout_tracks",
          DoNotAllowVias="proto.rule_area_settings.keepout_vias",
          DoNotAllowPads="proto.rule_area_settings.keepout_pads",
          DoNotAllowFootprints="proto.rule_area_settings.keepout_footprints")


class MODEL:
    def __init__(self, proto):
        self.m_Filename = proto.filename


STANDARD = "reference_field", "value_field", "datasheet_field", "description_field"


class FOOTPRINT(BOARD_ITEM):
    KIND, TYPE = kinds.FootprintInstance, PCB_FOOTPRINT_T

    def __init__(self, parent=None, proto=None):
        super().__init__(parent, proto)
        self.fields = [FIELD(self, getattr(self.proto, name)) for name in STANDARD]
        self.items = [wrap(self, unpack(item)) for item in self.proto.definition.items]

    def start(self):
        self.proto.layer = TO_IPC[F_Cu]
        self.proto.orientation.value_degrees = 0
        write(self.proto.position, (0, 0))
        for number, name in enumerate(STANDARD, 1):
            field = getattr(self.proto, name)
            field.name, field.text.id.value, field.text.locked = name[:-6].title(), fresh(), base.LS_UNLOCKED
            FIELD(self, field).dress()
            field.visible = field.text.text.attributes.visible = number < 3
            field.text.layer = TO_IPC[F_SilkS if number == 1 else F_Fab]

    def pack(self):
        del self.proto.definition.items[:]
        for item in self.items:
            self.proto.definition.items.add().Pack(item.pack() if isinstance(item, BOARD_ITEM) else item)
        return self.proto

    def Duplicate(self):
        twin = super().Duplicate()
        for part in [*twin.fields, *twin.kept(BOARD_ITEM)]:
            (part.words if isinstance(part, FIELD) else part.proto).id.value = fresh()
        return twin

    def kept(self, kind):
        return [item for item in self.items if isinstance(item, kind)]

    def Add(self, item):
        item.parent = self
        self.items.append(item)

    def Delete(self, item):
        self.items.remove(item)

    def Pads(self):
        return self.kept(PAD)

    def Zones(self):
        return self.kept(ZONE)

    def GetPadCount(self):
        return len(self.Pads())

    def FindPadByNumber(self, number):
        return next((p for p in self.Pads() if p.GetNumber() == number), None)

    def GraphicalItems(self):
        return [i for i in self.kept(BOARD_ITEM) if not isinstance(i, (PAD, ZONE, FIELD))]

    def Models(self):
        return [MODEL(item) for item in self.items if isinstance(item, kinds.Footprint3DModel)]

    def Reference(self):
        return self.fields[0]

    def Value(self):
        return self.fields[1]

    def GetFields(self):
        return self.fields + self.kept(FIELD)

    def GetReference(self):
        return self.Reference().GetText()

    def SetReference(self, text):
        self.Reference().SetText(text)

    def GetValue(self):
        return self.Value().GetText()

    def SetValue(self, text):
        self.Value().SetText(text)

    def field(self, name):
        return next((f for f in self.GetFields() if f.GetName() == name), None)

    def HasField(self, name):
        return self.field(name) is not None

    def GetFieldText(self, name):
        return self.field(name).GetText()

    def SetField(self, name, text):
        field = self.field(name)
        if not field:
            field = FIELD(self, kinds.Field(name=name))
            field.words.id.value, field.words.locked = fresh(), base.LS_UNLOCKED
            field.dress()
            field.SetLayer(B_Fab if self.IsFlipped() else F_Fab)
            field.SetPosition(self.GetPosition())
            field.SetVisible(False)
            self.items.append(field)
        field.SetText(text)

    def GetFPID(self):
        return LIB_ID(self.proto.definition.id.library_nickname, self.proto.definition.id.entry_name)

    def SetFPID(self, name):
        self.proto.definition.id.library_nickname, self.proto.definition.id.entry_name = name.library, name.name

    def GetFPIDAsString(self):
        return f"{self.GetFPID().library}:{self.GetFPID().name}".removeprefix(":")

    def SetPath(self, path):
        del self.proto.symbol_path.path[:]
        for part in filter(None, path.split("/")):
            self.proto.symbol_path.path.add().value = part

    def GetAttributes(self):
        given = self.proto.attributes
        return sum(flag for flag, name in FLAGS.items() if getattr(given, name)) | {
            kinds.FMS_THROUGH_HOLE: FP_THROUGH_HOLE, kinds.FMS_SMD: FP_SMD}.get(given.mounting_style, 0)

    def SetAttributes(self, flags):
        given = self.proto.attributes
        for flag, name in FLAGS.items():
            setattr(given, name, bool(flags & flag))
        given.mounting_style = kinds.FMS_THROUGH_HOLE if flags & FP_THROUGH_HOLE else (
            kinds.FMS_SMD if flags & FP_SMD else kinds.FMS_UNSPECIFIED)

    def IsFlipped(self):
        return self.proto.layer == TO_IPC[B_Cu]

    def Flip(self, centre, direction):
        """KiCad mirrors the part about its own position, so a part not on the board visits it for the flip."""
        board = self.board
        visiting = self not in board.items
        if visiting:
            board.Add(self)
        board.flush()
        request = board_api.FlipItems(items=[self.proto.id], direction=direction)
        self.__init__(board, board.session.items(request, answer=board_api.FlipItemsResponse)[0])
        self.SetPosition(centre)
        if visiting:
            board.Delete(self)
            board.flush()
        else:
            board.remember(self)

    def GetPosition(self):
        return read(self.proto.position)

    def SetPosition(self, spot):
        by = VECTOR2I(*spot) - self.GetPosition()
        self.place(lambda p: (p[0] + by.x, p[1] + by.y), 0)

    def Move(self, by):
        self.SetPosition(self.GetPosition() + by)

    def Rotate(self, centre, angle):
        self.place(turned(centre, angle.degrees), angle.degrees)

    def place(self, spot, turn):
        self.proto.orientation.value_degrees = upright(self.proto.orientation.value_degrees + turn)
        write(self.proto.position, spot(self.GetPosition()))
        for item in [*self.fields, *self.kept(BOARD_ITEM)]:
            move(item.proto, spot, turn)
            if isinstance(item, ZONE):
                item.drawn = None

    def GetOrientationDegrees(self):
        return upright(self.proto.orientation.value_degrees)

    def GetOrientation(self):
        return EDA_ANGLE(self.GetOrientationDegrees())

    def SetOrientationDegrees(self, degrees):
        turn = degrees - self.GetOrientationDegrees()
        self.place(turned(self.GetPosition(), turn), turn)

    def SetOrientation(self, angle):
        self.SetOrientationDegrees(angle.degrees)

    def solid(self, layer=None):
        return unary_union([i.solid() for i in self.items if isinstance(i, (PAD, PCB_SHAPE))] or [Point(self.GetPosition())])

    def GetArea(self):
        return self.GetBoundingBox(False).GetWidth() * self.GetBoundingBox(False).GetHeight()

    def GetCourtyard(self, layer):
        lines = [i for i in self.kept(PCB_SHAPE) if i.GetLayer() == layer]
        return Courtyard(enclosed(lines) or MultiPolygon(), lines[0].GetWidth() if lines else 0)


accessors(FOOTPRINT, DNP="proto.attributes.do_not_populate")


class Courtyard(SHAPE_POLY_SET):
    """KiCad lets courtyards touch, so it shrinks them by 5 um, but measures them with their line."""

    def __init__(self, area, line):
        super().__init__(grow(area, -5000, join="mitre"))
        self.line = line

    def BBox(self):
        box = super().BBox()
        if self.OutlineCount():
            box.Inflate(self.line)
        return box


class PCB_GROUP(BOARD_ITEM):
    KIND, TYPE = kinds.Group, PCB_GROUP_T

    def AddItem(self, item):
        self.proto.items.add().value = item.AsString()

    def GetItems(self):
        members = {i.value for i in self.proto.items}
        return [item for item in self.board.items if item.AsString() in members]


accessors(PCB_GROUP, Name="proto.name")


class OTHER(BOARD_ITEM):
    """Dimensions, text boxes, tables and images: carried along, and measured by KiCad."""

    def __init__(self, parent, proto):
        self.KIND, self.TYPE = type(proto), None
        super().__init__(parent, proto)

    def solid(self, layer=None):
        request = editor_api.GetBoundingBox(items=[self.proto.id])
        request.header.document.CopyFrom(self.board.session.document)
        found = self.board.session.send(request, editor_api.GetBoundingBoxResponse).boxes
        return unary_union([rectangle(*read(b.position), *(read(b.position) + read(b.size))) for b in found])


CLASSES = {kind.KIND: kind for kind in (
    PCB_TEXT, PCB_SHAPE, PCB_TRACK, PCB_ARC, PCB_VIA, PAD, ZONE, FOOTPRINT, PCB_GROUP)}


def wrap(parent, proto):
    if isinstance(proto, kinds.Footprint3DModel):
        return proto
    return FIELD(parent, proto) if isinstance(proto, kinds.Field) else CLASSES.get(type(proto), OTHER)(parent, proto)


def enclosed(shapes):
    """The area inside closed outlines, holes left out; None when a loose end stays open."""
    corners, lines, areas = [], [], []

    def snap(spot):
        near = next((c for c in corners if math.dist(c, spot) <= JOIN), None)
        if not near:
            corners.append(near := spot)
        return near

    for shape in shapes:
        path = [(float(x), float(y)) for x, y in shape.path()]
        if path[0] == path[-1] and len(path) > 3:
            areas.append(Polygon(path))
        elif path[0] != path[-1]:
            lines.append(LineString([snap(path[0]), *path[1:-1], snap(path[-1])]))
    for ring in shapely.get_parts(linemerge(lines)) if lines else ():
        if not ring.is_ring:
            return None
        areas.append(Polygon(ring))
    found = MultiPolygon()
    for area in sorted(areas, key=lambda a: -a.area):
        found = found.symmetric_difference(area if area.is_valid else area.buffer(0))
    return found


class NETCLASS:
    def __init__(self, proto, given):
        """given: the values the project file states, where KiCad would answer with its defaults."""
        self.rules, self.given = proto.board, given

    def GetViaDiameter(self):
        return self.rules.via_stack.copper_layers[0].size.x_nm

    def HasDiffPairWidth(self):
        return "diff_pair_width" in self.given

    def HasDiffPairGap(self):
        return "diff_pair_gap" in self.given


accessors(NETCLASS, Clearance="rules.clearance.value_nm", TrackWidth="rules.track_width.value_nm",
          ViaDrill="rules.via_stack.drill.diameter.x_nm", DiffPairWidth="rules.diff_pair_track_width.value_nm",
          DiffPairGap="rules.diff_pair_gap.value_nm")


class Settings:
    """The board's design rules, from its project file as KiCad does not serve them yet."""
    RULES = {"m_MinClearance": ("min_clearance", 0), "m_TrackMinWidth": ("min_track_width", 0.2),
             "m_ViasMinSize": ("min_via_diameter", 0.5), "m_ViasMinAnnularWidth": ("min_via_annular_width", 0.1),
             "m_MinThroughDrill": ("min_through_hole_diameter", 0.3), "m_HoleToHoleMin": ("min_hole_to_hole", 0.25),
             "m_CopperEdgeClearance": ("min_copper_edge_clearance", 0.5)}

    def __init__(self, board):
        self.board, self.m_NetSettings, self.known = board, self, {}
        project = board.session.file.with_suffix(".kicad_pro")
        data = json.loads(project.read_text(encoding="utf-8")) if project.exists() else {}
        rules = data.get("board", {}).get("design_settings", {}).get("rules", {})
        self.classes = {c["name"]: c for c in data.get("net_settings", {}).get("classes", [])}
        for name, (key, default) in self.RULES.items():
            setattr(self, name, round(rules.get(key, default) * MM))

    def SetBoardThickness(self, thickness):
        self.board.thickness = thickness / MM

    def GetEffectiveNetClass(self, name):
        if name not in self.known:
            request = board_api.GetNetClassForNets(net=[kinds.Net(name=n) for n in {name, *self.board.names()} if n])
            found = self.board.session.send(request, board_api.NetClassForNetsResponse).classes
            self.known |= {net: NETCLASS(proto, {key for one in proto.constituents for key in self.classes.get(one, ())})
                           for net, proto in found.items()}
        return self.known[name]


class Connectivity:
    """Which copper touches which, by KiCad's rule: pads and vias where they overlap, tracks by their ends."""

    def __init__(self, board):
        self.items = [i for i in [*board.GetPads(), *board.GetTracks()] if i.net]
        self.index = {item.AsString(): n for n, item in enumerate(self.items)}
        self.trees, self.links, self.board = {}, [set() for _ in self.items], board
        for layer in board.copper():
            here = [n for n, item in enumerate(self.items) if layer in item.layers()]
            tree = shapely.STRtree([item.ends(layer)[0] if isinstance(item, Stack) else item.solid(layer)
                                    for item in (self.items[n] for n in here)])
            self.trees[layer] = tree, here
            ends = [(n, end) for n in here for end in self.items[n].ends(layer)]
            if ends:
                for end, other in tree.query([end for _, end in ends], "intersects").T:
                    n, m = ends[end][0], here[other]
                    if n != m and self.items[n].net is self.items[m].net:
                        self.links[n].add(m)
                        self.links[m].add(n)

    def touching(self, item, kind):
        return [self.items[m] for m in self.links[self.index[item.AsString()]] if isinstance(self.items[m], kind)
                ] if item.AsString() in self.index else []

    def GetConnectedPads(self, item):
        return self.touching(item, PAD)

    def GetConnectedTracks(self, item):
        return self.touching(item, PCB_TRACK)

    def fills(self):
        """Every separate filled area with a net: (net, layer, shape)."""
        found = defaultdict(list)
        for zone in self.board.Zones():
            for layer in self.trees.keys() & zone.GetLayerSet() if zone.net and not zone.GetIsRuleArea() else ():
                found[zone.net, layer].append(zone.fill(layer).shape)
        for (net, layer), shapes in found.items():
            for part in pieces(unary_union(shapes)):
                yield net, layer, part

    def GetUnconnectedCount(self, visible_only):
        parent = list(range(len(self.items)))

        def root(n):
            while parent[n] != n:
                parent[n] = parent[parent[n]]
                n = parent[n]
            return n

        for n, others in enumerate(self.links):
            for m in others:
                parent[root(n)] = root(m)
        for net, layer, part in self.fills():
            tree, here = self.trees[layer]
            inside = [here[k] for k in tree.query(part, "intersects") if self.items[here[k]].net is net]
            for n in inside[1:]:
                parent[root(n)] = root(inside[0])
        groups = {(item.net.code, root(n)) for n, item in enumerate(self.items)}
        return len(groups) - len({net for net, _ in groups})

    def TestTrackEndpointDangling(self, track, ignore_in_pads):
        layer = track.GetLayer()
        tree, here = self.trees[layer]
        for spot in track.ends(layer):
            others = (here[k] for k in tree.query(spot, "intersects"))
            if not any(self.items[n] is not track and self.items[n].net is track.net for n in others) and not any(
                    net is track.net and on == layer and part.intersects(spot) for net, on, part in self.fills()):
                return True
        return False


class BOARD:
    ITEMS = [getattr(enums, f"KOT_PCB_{kind}") for kind in (
        "FOOTPRINT TRACE ARC VIA ZONE SHAPE TEXT TEXTBOX DIMENSION TABLE REFERENCE_IMAGE BARCODE GROUP").split()]
    TABLE = re.compile(r'^\t\t\((\d+) "([^"]+)" (\w+)(?: "([^"]+)")?\)$', re.M)

    def __init__(self, text=BLANK % "", path=None):
        self.session = Session(text, path)
        self.nets, self.sent, self.measured = [NETINFO_ITEM(self, "")], {}, {}
        found = self.session.text()
        self.layers = {int(number): [name, kind, called or name] for number, name, kind, called in
                       self.TABLE.findall(found.partition("(setup")[0])}
        self.thickness = float(re.search(r"\(thickness ([\d.]+)\)", found)[1])
        for net in self.session.send(board_api.GetNets(board=self.session.document), board_api.NetsResponse).nets:
            self.net(net.name)
        self.items = [wrap(self, proto) for proto in self.fetch()]
        for item in self.items:
            self.remember(item)

    def fetch(self):
        try:
            return self.session.items(editor_api.GetItems(types=self.ITEMS))
        except ApiError as error:
            if "none of the requested" in str(error):
                return []
            raise

    def remember(self, item):
        self.sent[item.AsString()] = item.pack().SerializeToString(deterministic=True)

    def flush(self):
        """Send KiCad what changed since it last knew."""
        now = {item.AsString(): item for item in self.items}
        gone = [base.KIID(value=key) for key in self.sent.keys() - now.keys()]
        if gone:
            self.session.items(editor_api.DeleteItems(item_ids=gone), answer=editor_api.DeleteItemsResponse)
            self.sent = {key: value for key, value in self.sent.items() if key in now}
        new = [item for key, item in now.items() if key not in self.sent]
        groups = [item for item in new if isinstance(item, PCB_GROUP)]  # KiCad drops a group whose members it lacks
        new = [item for item in new if item not in groups]
        changed = [item for key, item in now.items() if key in self.sent
                   and self.sent[key] != item.pack().SerializeToString(deterministic=True)]
        for items, request, answer in ((new, editor_api.CreateItems(), editor_api.CreateItemsResponse),
                                       (groups, editor_api.CreateItems(), editor_api.CreateItemsResponse),
                                       (changed, editor_api.UpdateItems(), editor_api.UpdateItemsResponse)):
            if items:
                self.session.items(request, [item.pack() for item in items], answer)
                for item in items:
                    self.remember(item)

    def text(self):
        """The board file. KiCad 11's interface cannot set the board's thickness or layer types, and turns a footprint's
        text with its footprint a second time, so those are written here."""
        self.flush()
        texts = {f.AsString(): f.style.angle.value_degrees for part in self.GetFootprints()
                 for f in part.GetFields() + part.kept(PCB_TEXT)}
        angle = lambda m: f"(at {m[1]} {texts[m[3]]:g}){m[2]}" if m[3] in texts else m[0]
        found = re.sub(r'\(at (\S+ [^\s()]+)(?: [^\s()]+)?\)((?:(?!\(at |\(uuid ).)*?\(uuid "([^"]+)"\))', angle,
                       self.session.text(), flags=re.S)
        head, setup, rest = found.partition("(setup")
        head = re.sub(r"\(thickness [\d.]+\)", f"(thickness {self.thickness:g})", head, count=1)
        return self.TABLE.sub(lambda m: m[0].replace(f'" {m[3]}', f'" {self.layers[int(m[1])][1]}', 1), head) + setup + rest

    def extents(self, text):
        if text not in self.measured:
            box = self.session.send(base_api.GetTextExtents(text=base.Text.FromString(text)), base.Box2)
            (x, y), (w, h) = read(box.position), read(box.size)
            self.measured[text] = x, y, x + w, y + h
        return self.measured[text]

    def net(self, name):
        found = self.FindNet(name)
        if not found:
            self.Add(found := NETINFO_ITEM(self, name))
        return found

    def names(self):
        return [net.name for net in self.nets]

    def FindNet(self, key):
        if isinstance(key, int):
            return self.nets[key]
        return next((net for net in self.nets if net.name == key), None)

    def GetNetCount(self):
        return len(self.nets)

    def GetNetsByName(self):
        return {net.name: net for net in self.nets}

    def DpCoupledNet(self, net):
        match = re.fullmatch(r"(.*)([-+PN])([\d_]*)", net.name)
        return match and self.FindNet(match[1] + dict(zip("+-PN", "-+NP"))[match[2]] + match[3])

    def Add(self, item):
        if isinstance(item, NETINFO_ITEM):
            item.code = len(self.nets)
            self.nets.append(item)
        else:
            item.parent = self
            self.items.append(item)

    def Remove(self, item):
        self.items.remove(item)

    Delete = Remove

    def kept(self, kind):
        return [item for item in self.items if isinstance(item, kind)]

    def GetFootprints(self):
        return self.kept(FOOTPRINT)

    def GetTracks(self):
        return self.kept(PCB_TRACK)

    def Zones(self):
        return self.kept(ZONE)

    def Groups(self):
        return self.kept(PCB_GROUP)

    def GetDrawings(self):
        return [i for i in self.items if not isinstance(i, (FOOTPRINT, PCB_TRACK, ZONE, PCB_GROUP))]

    def GetPads(self):
        return [pad for part in self.GetFootprints() for pad in part.Pads()]

    def FindFootprintByReference(self, ref):
        return next((f for f in self.GetFootprints() if f.GetReference() == ref), None)

    def copper(self):
        return LSET(self.layers).CuStack()

    def GetEnabledLayers(self):
        return LSET(self.layers)

    def GetCopperLayerCount(self):
        return len(self.copper())

    def SetCopperLayerCount(self, count):
        inner = {layer: self.layers.get(layer, [f"In{i}.Cu", "signal", f"In{i}.Cu"])
                 for i in range(1, count - 1) for layer in [2 + 2 * i]}
        self.layers = {n: row for n, row in self.layers.items() if n % 2 or n in (F_Cu, B_Cu)} | inner
        self.session.send(board_api.SetBoardEnabledLayers(
            board=self.session.document, copper_layer_count=count,
            layers=[TO_IPC[n] for n in self.layers if n % 2]), board_api.BoardEnabledLayersResponse)

    def GetLayerName(self, layer):
        return self.layers[layer][2]

    def GetLayerID(self, name):
        return next((n for n, (own, _, called) in self.layers.items() if name in (own, called)), -1)

    def GetLayerType(self, layer):
        return self.layers[layer][1]

    def SetLayerType(self, layer, kind):
        self.layers[layer][1] = kind

    def GetDesignSettings(self):
        self.settings = getattr(self, "settings", None) or Settings(self)
        return self.settings

    def BuildConnectivity(self):
        pass

    def GetConnectivity(self):
        return Connectivity(self)

    def edges(self):
        return [i for i in [*self.kept(PCB_SHAPE), *(g for f in self.GetFootprints() for g in f.kept(PCB_SHAPE))]
                if i.GetLayer() == Edge_Cuts]

    def GetBoardPolygonOutlines(self, poly, infer):
        found = enclosed(self.edges())
        poly.shape = found or MultiPolygon()
        return bool(found)

    def GetBoardEdgesBoundingBox(self):
        return around(unary_union([edge.solid() for edge in self.edges()]))

    def ConvertBrdLayerToPolygonalContours(self, layer, poly):
        copper = [i.solid(layer) for i in [*self.GetPads(), *self.GetTracks()] if layer in i.layers()]
        copper += [zone.fill(layer).shape for zone in self.Zones() if zone.IsOnLayer(layer) and not zone.GetIsRuleArea()]
        poly.shape = unary_union([*copper, *(d.solid() for d in self.GetDrawings() if d.GetLayer() == layer)])


class ZONE_FILLER:
    def __init__(self, board):
        self.board = board

    def Fill(self, zones):
        board, wanted = self.board, {z.AsString(): z for z in zones if not z.GetIsRuleArea()}
        board.flush()
        if wanted:
            board.session.send(board_api.RefillZones(
                board=board.session.document, zones=[z.proto.id for z in wanted.values()]), Empty)
            for proto in board.session.items(editor_api.GetItems(types=[enums.KOT_PCB_ZONE])):
                if proto.id.value in wanted:
                    zone = wanted[proto.id.value]
                    zone.__init__(board, proto)
                    board.remember(zone)


ZONES = VECTOR_VECTOR2I = list


def LoadBoard(path):
    """Copied footprints can share ids, but KiCad's interface tells items apart by them, so repeats get new ones."""
    seen = Counter()

    def own(found):
        seen[found[2]] += 1
        return found[0] if seen[found[2]] == 1 else f"{found[1]}{uuid5(UUID(found[2]), str(seen[found[2]]))}"

    text = Path(path).read_text(encoding="utf-8")
    return BOARD(re.sub(r'(\((?:uuid|tstamp) "?)([\da-f-]{36})', own, text), Path(path))


def NewBoard(path):
    return BOARD(path=Path(path))


CreateEmptyBoard = BOARD


def SaveBoard(path, board, skip_settings=True):
    Path(path).write_text(board.text(), encoding="utf-8")


@cache
def GetMajorMinorVersion():
    return ".".join(run("version").strip().split(".")[:2])


def FootprintLoad(folder, name):
    path = Path(folder) / f"{name}.kicad_mod"
    if not path.exists():
        return None
    session, text = scratch(), path.read_text(encoding="utf-8")
    version = re.search(r"\(version (\d+)\)", text)
    session.file.write_text((BLANK % text).replace("20241229", version[1] if version else "20241229"), encoding="utf-8")
    session.send(editor_api.RevertDocument(document=session.document), Empty)
    return FOOTPRINT(None, session.items(editor_api.GetItems(types=[enums.KOT_PCB_FOOTPRINT]))[0]).Duplicate()


class PCB_IO_KICAD_SEXPR:
    def FootprintSave(self, folder, shape):
        """KiCad writes the footprint into a board of its own; the library file is that block of it."""
        board = CreateEmptyBoard()
        board.Add(twin := shape.Duplicate())
        text = board.text()
        name, version = twin.GetFPID().name, re.search(r"\(version (\d+)\)", text)[1]
        block = re.search(r'^\t\(footprint "[^"]*"\n(.*?)^\t\)$', text, re.M | re.S)[1]
        block = re.sub(r'^\t\t\((?:transform|at|path|sheetname|sheetfile|net)\b(?:[^\n]*\)|\n.*?^\t\t\))\n', "", block,
                       flags=re.M | re.S)
        Path(folder, f"{name}.kicad_mod").write_text(
            f'(footprint "{name}"\n\t(version {version})\n\t(generator "copperio")\n'
            + re.sub(r"^\t", "", block, flags=re.M) + ")\n", encoding="utf-8")
