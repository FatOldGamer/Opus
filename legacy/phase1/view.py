"""Detached OCCT viewport meshes and the first desktop CAD viewer."""

from collections import Counter
from dataclasses import dataclass
from math import cos, isfinite, pi, sin, sqrt
from tkinter import Canvas
from typing import Callable, Iterable, TYPE_CHECKING

if TYPE_CHECKING:
    from OCP.TopoDS import TopoDS_Shape


Point = tuple[float, float, float]


@dataclass(frozen=True, slots=True)
class Triangle:
    nodes: tuple[int, int, int]
    normal: Point
    label: str
    outline: tuple[bool, bool, bool]


@dataclass(frozen=True, slots=True)
class Mesh:
    """Display geometry containing only immutable Python values."""

    points: tuple[Point, ...]
    triangles: tuple[Triangle, ...]
    center: Point
    radius: float


def mesh_from_shape(
    shape: "TopoDS_Shape",
    face_labels: Iterable[tuple["TopoDS_Shape", str]] = (),
    *,
    linear_deflection: float = 0.25,
    angular_deflection: float = 0.35,
) -> Mesh:
    """Tessellate an isolated copy on a worker and return no kernel handles."""

    from OCP.BRep import BRep_Tool
    from OCP.BRepBuilderAPI import BRepBuilderAPI_Copy
    from OCP.BRepMesh import BRepMesh_IncrementalMesh
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopLoc import TopLoc_Location
    from OCP.TopoDS import TopoDS

    if shape.IsNull():
        raise ValueError("Cannot tessellate a null shape")
    for deflection in (linear_deflection, angular_deflection):
        if not isfinite(deflection) or deflection <= 0:
            raise ValueError("Mesh deflection must be finite and positive")

    labels = tuple(face_labels)
    copier = BRepBuilderAPI_Copy(shape, True, False)
    if not copier.IsDone():
        raise RuntimeError("OCCT could not isolate the display shape")
    mesher = BRepMesh_IncrementalMesh(
        copier.Shape(), linear_deflection, False, angular_deflection, False
    )
    if not mesher.IsDone():
        raise RuntimeError("OCCT could not tessellate the display shape")

    points = []
    triangles = []
    explorer = TopExp_Explorer(shape, TopAbs_FACE)
    face_index = 0
    while explorer.More():
        original = explorer.Current()
        face = TopoDS.Face(copier.ModifiedShape(original))
        face_index += 1
        label = next(
            (name for target, name in labels if original.IsSame(target)),
            f"face:{face_index}",
        )
        location = TopLoc_Location()
        tessellation = BRep_Tool.Triangulation_s(face, location)
        if tessellation is None:
            raise RuntimeError(f"OCCT returned no tessellation for face {face_index}")

        transform = location.Transformation()
        offset = len(points) - 1
        for node_index in range(1, tessellation.NbNodes() + 1):
            position = tessellation.Node(node_index).Transformed(transform)
            points.append((position.X(), position.Y(), position.Z()))

        face_triangles = []
        edge_uses = Counter()
        reversed_face = original.Orientation() == TopAbs_REVERSED
        for triangle_index in range(1, tessellation.NbTriangles() + 1):
            first, second, third = tessellation.Triangle(triangle_index).Get()
            if reversed_face:
                second, third = third, second
            nodes = first + offset, second + offset, third + offset
            normal = _normal(*(points[index] for index in nodes))
            if normal is None:
                continue
            edges = tuple(_edge(a, b) for a, b in zip(nodes, nodes[1:] + nodes[:1]))
            edge_uses.update(edges)
            face_triangles.append((nodes, normal, edges))

        for nodes, normal, edges in face_triangles:
            outline = tuple(edge_uses[edge] == 1 for edge in edges)
            triangles.append(Triangle(nodes, normal, label, outline))
        explorer.Next()

    if not triangles:
        raise RuntimeError("The display shape contains no nondegenerate triangles")

    axes = tuple(zip(*points))
    center = tuple((min(axis) + max(axis)) * 0.5 for axis in axes)
    radius = max(sqrt(_dot(delta, delta)) for delta in (_offset(point, center) for point in points))
    return Mesh(tuple(points), tuple(triangles), center, radius)


def _edge(first: int, second: int) -> tuple[int, int]:
    return (first, second) if first <= second else (second, first)


def _offset(first: Point, second: Point) -> Point:
    return first[0] - second[0], first[1] - second[1], first[2] - second[2]


def _dot(first: Point, second: Point) -> float:
    return first[0] * second[0] + first[1] * second[1] + first[2] * second[2]


def _normal(first: Point, second: Point, third: Point) -> Point | None:
    ax, ay, az = _offset(second, first)
    bx, by, bz = _offset(third, first)
    result = ay * bz - az * by, az * bx - ax * bz, ax * by - ay * bx
    norm = sqrt(_dot(result, result))
    if norm <= 1e-15:
        return None
    return result[0] / norm, result[1] / norm, result[2] / norm


def _camera(yaw: float, pitch: float) -> tuple[Point, Point, Point]:
    x, y = cos(yaw), sin(yaw)
    sine, cosine = sin(pitch), cos(pitch)
    return (-y, x, 0.0), (-x * sine, -y * sine, cosine), (x * cosine, y * cosine, sine)


@dataclass(frozen=True, slots=True)
class _ProjectedTriangle:
    points: tuple[Point, Point, Point]
    depth: float
    normal: Point
    label: str
    outline: tuple[bool, bool, bool]


def _project(
    mesh: Mesh, yaw: float, pitch: float, scale: float, anchor: tuple[float, float]
) -> list[_ProjectedTriangle]:
    right, up, front = _camera(yaw, pitch)
    screen = []
    for position in mesh.points:
        offset = _offset(position, mesh.center)
        screen.append((
            anchor[0] + scale * _dot(offset, right),
            anchor[1] - scale * _dot(offset, up),
            _dot(offset, front),
        ))

    result = []
    for triangle in mesh.triangles:
        if _dot(triangle.normal, front) <= 1e-10:
            continue
        first, second, third = (screen[index] for index in triangle.nodes)
        depth = (first[2] + second[2] + third[2]) / 3
        result.append(_ProjectedTriangle(
            (first, second, third), depth, triangle.normal, triangle.label, triangle.outline
        ))
    result.sort(key=lambda triangle: triangle.depth)
    return result


def _pick(triangles: Iterable[_ProjectedTriangle], x: float, y: float) -> str | None:
    closest_depth = float("-inf")
    label = None
    for triangle in triangles:
        ((ax, ay, az), (bx, by, bz), (cx, cy, cz)) = triangle.points
        if x < min(ax, bx, cx) or x > max(ax, bx, cx) or y < min(ay, by, cy) or y > max(ay, by, cy):
            continue
        divisor = (by - cy) * (ax - cx) + (cx - bx) * (ay - cy)
        if abs(divisor) < 1e-9:
            continue
        first = ((by - cy) * (x - cx) + (cx - bx) * (y - cy)) / divisor
        second = ((cy - ay) * (x - cx) + (ax - cx) * (y - cy)) / divisor
        third = 1 - first - second
        if min(first, second, third) < -1e-9:
            continue
        depth = first * az + second * bz + third * cz
        if depth > closest_depth:
            closest_depth = depth
            label = triangle.label
    return label


class CadView(Canvas):
    """An orthographic Tk view with orbit, panning, zoom and mesh picking."""

    def __init__(
        self, parent, *, on_select: Callable[[str | None], None] | None = None, **options
    ):
        options.setdefault("background", "#111923")
        options.setdefault("highlightthickness", 0)
        super().__init__(parent, **options)
        self._mesh = None
        self._on_select = on_select
        self._highlight = None
        self._projected = []
        self._pending = None
        self._yaw = -pi / 3
        self._pitch = pi / 5
        self._zoom = 1.0
        self._pan = (0.0, 0.0)
        self._drag_start = None
        self._drag_point = None
        self._dragged = False

        self.bind("<Configure>", self._queue_frame)
        self.bind("<ButtonPress-1>", self._start_drag)
        self.bind("<B1-Motion>", self._orbit)
        self.bind("<ButtonRelease-1>", self._select)
        self.bind("<ButtonPress-2>", self._start_drag)
        self.bind("<B2-Motion>", self._pan_drag)
        self.bind("<ButtonRelease-2>", self._end_drag)
        self.bind("<ButtonPress-3>", self._start_drag)
        self.bind("<B3-Motion>", self._pan_drag)
        self.bind("<ButtonRelease-3>", self._end_drag)
        self.bind("<MouseWheel>", self._wheel)
        self.bind("<Button-4>", self._wheel)
        self.bind("<Button-5>", self._wheel)
        self.bind("<Destroy>", self._on_destroy)

    def set_mesh(self, mesh: Mesh | None, *, fit: bool = False) -> None:
        """Publish a detached mesh from the Tk thread."""

        first_mesh = self._mesh is None
        self._mesh = mesh
        self._projected = []
        self._highlight = None
        if fit or first_mesh:
            self.fit()
        else:
            self._queue_frame()

    def set_highlight(self, label: str | None) -> None:
        """Show a semantic feature or face selected outside the viewport."""

        self._highlight = label
        self._queue_frame()

    def fit(self) -> None:
        """Center and fit the model at the current orbit angle."""

        self._pan = (0.0, 0.0)
        self._zoom = 1.0
        self._queue_frame()

    def _start_drag(self, event):
        self._drag_start = self._drag_point = (event.x, event.y)
        self._dragged = False

    def _end_drag(self, _event):
        self._drag_start = self._drag_point = None

    def _orbit(self, event):
        if self._drag_start is None:
            return
        x, y = self._drag_start
        if not self._dragged and abs(event.x - x) + abs(event.y - y) < 4:
            return
        self._dragged = True
        last_x, last_y = self._drag_point
        self._drag_point = event.x, event.y
        self._yaw = (self._yaw + (last_x - event.x) * 0.012) % (2 * pi)
        self._pitch = max(-1.54, min(1.54, self._pitch + (event.y - last_y) * 0.012))
        self._queue_frame()

    def _pan_drag(self, event):
        if self._drag_point is None:
            return
        last_x, last_y = self._drag_point
        self._drag_point = event.x, event.y
        self._pan = self._pan[0] + event.x - last_x, self._pan[1] + event.y - last_y
        self._queue_frame()

    def _wheel(self, event):
        if event.num in (4, 5):
            steps = 1 if event.num == 4 else -1
        else:
            steps = event.delta / 120
        new_zoom = max(0.12, min(30.0, self._zoom * 1.16 ** max(-8, min(8, steps))))
        ratio = new_zoom / self._zoom
        x = event.x - self.winfo_width() / 2
        y = event.y - self.winfo_height() / 2
        self._pan = x + (self._pan[0] - x) * ratio, y + (self._pan[1] - y) * ratio
        self._zoom = new_zoom
        self._queue_frame()
        return "break"

    def _select(self, event):
        if self._drag_start is not None and not self._dragged:
            label = _pick(self._projected, event.x, event.y)
            self.set_highlight(label)
            if self._on_select is not None:
                self._on_select(label)
        self._end_drag(event)

    def _queue_frame(self, _event=None):
        if self._pending is None:
            self._pending = self.after(16, self._draw)

    def _on_destroy(self, event):
        if event.widget is self and self._pending is not None:
            self.after_cancel(self._pending)
            self._pending = None

    def _draw(self):
        self._pending = None
        self.delete("all")
        width, height = self.winfo_width(), self.winfo_height()
        if self._mesh is not None:
            scale = 0.39 * min(width, height) * self._zoom / self._mesh.radius
            anchor = width / 2 + self._pan[0], height / 2 + self._pan[1]
            self._projected = _project(self._mesh, self._yaw, self._pitch, scale, anchor)
            self._draw_triangles()
        else:
            self.create_text(
                width / 2, height / 2, text="Geen model", fill="#94a7bd", font=("Segoe UI", 12)
            )

        self._draw_axes(height)
        if self._mesh is not None:
            self.create_text(
                width - 14, height - 13, anchor="se",
                text=f"Voorbeeldweergave · {len(self._mesh.triangles):,} driehoeken".replace(",", "."),
                fill="#94a7bd", font=("Segoe UI", 9),
            )

    def _draw_triangles(self):
        _, up, front = _camera(self._yaw, self._pitch)
        light = tuple((front[index] * 0.8 + up[index] * 0.6) for index in range(3))
        for triangle in self._projected:
            intensity = 0.55 + 0.45 * max(0, _dot(triangle.normal, light))
            selected = triangle.label == self._highlight
            base = (231, 161, 81) if selected else (128, 171, 204)
            fill = "#%02x%02x%02x" % tuple(int(channel * intensity) for channel in base)
            points = tuple((x, y) for x, y, _ in triangle.points)
            self.create_polygon(*points, fill=fill)
            for outlined, first, second in zip(triangle.outline, points, points[1:] + points[:1]):
                if outlined:
                    self.create_line(*first, *second, fill="#fbd8a0" if selected else "#273d52")

    def _draw_axes(self, height):
        right, up, front = _camera(self._yaw, self._pitch)
        origin = 38, height - 38
        axes = ("X", "Y", "Z")
        colors = ("#f38181", "#80c99b", "#80b4f1")
        for index in sorted(range(3), key=lambda axis: front[axis]):
            dx, dy = 21 * right[index], -21 * up[index]
            self.create_line(*origin, origin[0] + dx, origin[1] + dy, fill=colors[index], width=2)
            self.create_text(
                origin[0] + 1.29 * dx, origin[1] + 1.29 * dy,
                text=axes[index], fill=colors[index], font=("Segoe UI", 9),
            )
