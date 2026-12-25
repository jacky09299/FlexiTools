"""Grid, die catalog, and GDS export for the mask editor."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, replace
from math import atan2, cos, degrees, floor, hypot, isfinite, radians, sin
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import warnings

import gdstk


MICROMETRE = 1e-6


@dataclass(frozen=True)
class Die:
    pattern: int
    number: int
    group: str
    path: Path

    @property
    def label(self):
        return f"P{self.pattern} / D{self.number:02d}"


def scan_catalog(directory):
    if not directory.is_dir():
        raise ValueError("找不到 die 資料夾。")
    catalog = {}
    for group in sorted(directory.iterdir()):
        pattern = re.match(r"^([0-9]+)(?:_|$)", group.name)
        if not group.is_dir() or pattern is None:
            continue
        for path in sorted(group.iterdir()):
            number = re.search(r"_D(\d+)\.gds$", path.name, re.IGNORECASE)
            if not path.is_file() or number is None:
                continue
            key = int(pattern[1]), int(number[1])
            if key in catalog:
                raise ValueError(f"重複的 die 編號：{catalog[key].path.name}、{path.name}")
            catalog[key] = Die(*key, group.name, path.resolve())
    if not catalog:
        raise ValueError("找不到以數字開頭的 Pattern 資料夾及以 _D編號.gds 結尾的檔案。")
    return catalog


def allocate(patterns, catalog, *, reserved=(), ordered=False):
    """Rows increase down the table, columns increase to the right."""
    available = defaultdict(deque)
    reserved = set(reserved)
    for key in sorted(catalog):
        if key not in reserved:
            available[key[0]].append(catalog[key])
    assignments = patterns.items() if ordered else sorted(patterns.items())
    return {
        slot: available[pattern].popleft() if available[pattern] else None
        for slot, pattern in assignments
    }


@dataclass(frozen=True)
class Grid:
    x: float = 0
    y: float = 0
    col_x: float = 10200
    col_y: float = 0
    row_x: float = 0
    row_y: float = -10200
    width: float = 10000
    height: float = 10000
    first_row: int = -4
    last_row: int = 4
    first_col: int = -4
    last_col: int = 4

    def __post_init__(self):
        if not all(isfinite(v) for v in (
            self.x, self.y, self.col_x, self.col_y, self.row_x, self.row_y, self.width, self.height,
        )):
            raise ValueError("格點座標和尺寸必須是有限數值。")
        col_pitch, row_pitch = self.pitch
        if abs(self.determinant) <= 1e-9 * max(1, col_pitch * row_pitch):
            raise ValueError("行、列週期向量必須非零且不可平行。")
        if self.width <= 0 or self.height <= 0:
            raise ValueError("格位寬和高必須大於零。")
        if self.first_row > self.last_row or self.first_col > self.last_col:
            raise ValueError("格位起始行列必須小於或等於結束行列。")

    @property
    def determinant(self):
        return self.col_x * self.row_y - self.col_y * self.row_x

    @property
    def angle(self):
        return atan2(self.col_y, self.col_x)

    @property
    def pitch(self):
        return hypot(self.col_x, self.col_y), hypot(self.row_x, self.row_y)

    @property
    def cuts(self):
        col_pitch, row_pitch = self.pitch
        if abs(self.col_x * self.row_x + self.col_y * self.row_y) > 1e-9 * col_pitch * row_pitch:
            return None
        return col_pitch - self.width, row_pitch - self.height

    def center(self, slot):
        row, col = slot
        return self.x + col * self.col_x + row * self.row_x, self.y + col * self.col_y + row * self.row_y

    def indices(self, point):
        x, y = point[0] - self.x, point[1] - self.y
        det = self.determinant
        return (self.col_x * y - self.col_y * x) / det, (self.row_y * x - self.row_x * y) / det

    def slots(self):
        for row in range(self.first_row, self.last_row + 1):
            for col in range(self.first_col, self.last_col + 1):
                yield row, col

    def offset(self, u, v):
        c, s = cos(self.angle), sin(self.angle)
        return c * u - s * v, s * u + c * v

    def corners(self, slot):
        x, y = self.center(slot)
        return [
            (x + dx, y + dy)
            for dx, dy in (self.offset(u * self.width / 2, v * self.height / 2)
                           for u, v in [(-1, -1), (1, -1), (1, 1), (-1, 1)])
        ]

    def slot_at(self, point):
        row, col = self.indices(point)
        return floor(row + 0.5), floor(col + 0.5)

    def pose(self, slot):
        return Pose(*self.center(slot), degrees(self.angle))


@dataclass(frozen=True)
class Pose:
    x: float
    y: float
    degrees: float

    def __post_init__(self):
        if not all(isfinite(value) for value in (self.x, self.y, self.degrees)):
            raise ValueError("X、Y 和角度必須是有限數值。")

    @property
    def angle(self):
        return radians(self.degrees % 360)

    def points(self, points):
        c, s = cos(self.angle), sin(self.angle)
        return [(self.x + c*x - s*y, self.y + s*x + c*y) for x, y in points]


@dataclass(frozen=True)
class Placement:
    label: str
    die: Die | None
    pose: Pose
    grid: Grid | None = None
    slot: tuple[int, int] | None = None
    customized: bool = False

    @property
    def angle(self):
        if self.grid is not None and not self.customized:
            return self.grid.angle
        return self.pose.angle

    def anchor(self, bounds, align_origin):
        if align_origin:
            return 0, 0
        (x0, y0), (x1, y1) = bounds
        return (x0 + x1) / 2, (y0 + y1) / 2

    def outline(self, bounds, align_origin):
        (x0, y0), (x1, y1) = bounds
        x, y = self.anchor(bounds, align_origin)
        return self.pose.points([(x0-x, y0-y), (x1-x, y0-y), (x1-x, y1-y), (x0-x, y1-y)])


def grid_placements(grid, allocation):
    return tuple(Placement(str(slot), die, grid.pose(slot), grid, slot)
                 for slot, die in sorted(allocation.items()))


def calibrate(grid, controls):
    """Solve an affine grid from three (row, column, world point) controls."""
    (r0, c0, (x0, y0)), (r1, c1, (x1, y1)), (r2, c2, (x2, y2)) = controls
    a, b, c, d = c1 - c0, r1 - r0, c2 - c0, r2 - r0
    det = a * d - b * c
    if not det:
        raise ValueError("校正點的行列編號不可共線。")
    col_x = ((x1 - x0) * d - (x2 - x0) * b) / det
    row_x = (a * (x2 - x0) - c * (x1 - x0)) / det
    col_y = ((y1 - y0) * d - (y2 - y0) * b) / det
    row_y = (a * (y2 - y0) - c * (y1 - y0)) / det
    return replace(
        grid, x=x0-col_x*c0-row_x*r0, y=y0-col_y*c0-row_y*r0,
        col_x=col_x, col_y=col_y, row_x=row_x, row_y=row_y,
    )


def read_layout(path, layer_filter=None):
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Missing reference.", category=RuntimeWarning)
        return gdstk.read_gds(path, unit=MICROMETRE, filter=layer_filter)


def select_top(layout, name=None):
    cells = {cell.name: cell for cell in layout.top_level()}
    if name in cells:
        return cells[name]
    if name is None and len(cells) == 1:
        return next(iter(cells.values()))
    raise ValueError(f"請指定頂層 cell，候選：{', '.join(sorted(cells)) or '無'}")


def parse_layers(text):
    if not text.strip():
        return set()
    if not re.fullmatch(r"\s*\d+/\d+(?:\s*,\s*\d+/\d+)*\s*", text):
        raise ValueError("切割道圖層請填入 layer/datatype，例如 1/100, 3/0。")
    layers = {tuple(map(int, token.strip().split("/"))) for token in text.split(",")}
    if any(value > 65535 for pair in layers for value in pair):
        raise ValueError("GDS layer/datatype 超出範圍。")
    return layers


def polygons_on(cell, layers):
    return [
        polygon
        for layer, datatype in sorted(layers)
        for polygon in cell.get_polygons(layer=layer, datatype=datatype)
    ]


def suggest_slots(grid, street):
    """Find empty rectangular slots framed by the explicitly selected street layers."""
    cuts = grid.cuts
    if cuts is None or min(cuts) <= 0 or not street:
        return set()
    xgap, ygap = cuts
    inner = [(0, 0), *[(u * grid.width / 4, v * grid.height / 4)
                       for u in (-1, 1) for v in (-1, 1)]]
    rim = [(u * (grid.width / 2 + xgap / 4), v * grid.height / 4)
           for u in (-1, 1) for v in (-1, 1)]
    rim += [(u * grid.width / 4, v * (grid.height / 2 + ygap / 4))
            for u in (-1, 1) for v in (-1, 1)]
    offsets = [grid.offset(u, v) for u, v in [*inner, *rim]]
    slots = list(grid.slots())
    probes = [(x + dx, y + dy) for x, y in map(grid.center, slots) for dx, dy in offsets]
    hits = gdstk.inside(probes, street)
    step = len(offsets)
    return {
        slot for index, slot in enumerate(slots)
        if not any(hits[index * step:index * step + len(inner)])
        and all(hits[index * step + len(inner):(index + 1) * step])
    }


def unresolved(cells):
    return {
        ref.cell_name
        for cell in cells
        for ref in cell.references
        if isinstance(ref.cell, str)
    }


@dataclass(frozen=True)
class ExportResult:
    placed: int
    top_name: str
    layers: tuple[tuple[int, int], ...]
    skipped_references: int


def geometry_layers(top):
    """Report the layer/datatype pairs with drawn geometry under the selected top."""
    layers = set()
    for cell in [top, *top.dependencies(recursive=True)]:
        layers.update((polygon.layer, polygon.datatype) for polygon in cell.polygons)
        for path in cell.paths:
            layers.update(zip(path.layers, path.datatypes))
    return tuple(sorted(layers))


def _die_cells(die):
    layout = read_layout(die.path)
    top = select_top(layout)
    visited = set()
    visiting = set()
    ordered = []
    skipped = 0

    def visit(cell):
        nonlocal skipped
        identity = id(cell)
        if identity in visiting:
            raise ValueError(f"{die.label} 的 cell 參照形成循環：{cell.name}")
        if identity in visited:
            return
        visiting.add(identity)
        for ref in list(cell.references):
            target = ref.cell
            if isinstance(target, str):
                # An undefined target contributes no geometry to the source view.
                cell.remove(ref)
                skipped += 1
            else:
                visit(target)
        visiting.remove(identity)
        visited.add(identity)
        ordered.append(cell)

    visit(top)
    return layout.precision, top, ordered, skipped


def _bbox_overlap(first, second):
    return all(
        first[0][axis] < second[1][axis] and second[0][axis] < first[1][axis]
        for axis in (0, 1)
    )


def write_layout(layout, path):
    # Source dies already use multiple XY records for large boundaries.
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Saved file uses unofficially supported extensions.",
                                category=RuntimeWarning)
        layout.write_gds(path, max_points=0)


def ignore_progress(_message, _completed=None, _total=None):
    """Allow direct exports without a progress listener."""


def export_mask(mask_path, top_name, grid, allocation, destination, street_layers, *,
                align_origin=False, top_only=False, placements=None, boundary_layers=(),
                progress=ignore_progress):
    if placements is None:
        placements = grid_placements(grid, allocation)
    if not placements or any(item.die is None for item in placements):
        raise ValueError("請先完成 die 分配，並補足缺額。")
    dies = sorted({item.die for item in placements}, key=lambda item: (item.pattern, item.number))
    source_paths = [mask_path, *(die.path for die in dies)]
    if any(destination.resolve() == path.resolve() for path in source_paths):
        raise ValueError("請另存新檔，輸出路徑與來源檔相同。")

    progress(f"讀取空光罩 {mask_path.name}")
    layout = read_layout(mask_path)
    mask = select_top(layout, top_name)
    if top_only:
        reachable = {mask, *mask.dependencies(recursive=True)}
        layout.remove(*(cell for cell in layout.cells if cell not in reachable))
    if missing := unresolved(layout.cells):
        raise ValueError("底圖有缺失的 cell：" + "、".join(sorted(missing)))

    prepared = {}
    problems = []
    precision = layout.precision
    skipped_references = 0
    for completed, die in enumerate(dies):
        progress(f"讀取 die {die.label}（已完成 die）", completed, len(dies))
        die_precision, root, cells, skipped = _die_cells(die)
        skipped_references += skipped
        if root.bounding_box() is None:
            problems.append(f"{die.label}：沒有可放置的幾何。")
        prepared[die] = root, cells
        precision = min(precision, die_precision)
    if problems:
        details = "\n".join(problems[:12])
        more = f"\n另有 {len(problems)-12} 顆 die。" if len(problems) > 12 else ""
        raise ValueError(f"無法匯出以下 die。\n{details}{more}")

    progress("準備切割道與 die 的 cell")
    step = precision / MICROMETRE
    street = [(polygon, polygon.bounding_box()) for polygon in polygons_on(mask, street_layers)]
    boundary = polygons_on(mask, boundary_layers)
    if boundary_layers and not boundary:
        raise ValueError("指定的有效邊界圖層沒有填滿的圖形。")
    occupied = []
    names = {cell.name for cell in layout.cells}
    planned = []
    for die, (root, cells) in prepared.items():
        for index, cell in enumerate(cells):
            base = f"P{die.pattern}_D{die.number:02d}_{index:03d}"
            name = base
            suffix = 0
            while name in names:
                suffix += 1
                name = f"{base}_{suffix}"
            cell.name = name
            names.add(name)
        layout.add(*cells)

    for completed, item in enumerate(placements):
        die = item.die
        label = f"{item.label} {die.label}"
        progress(f"檢查 {label}（已檢查放置）", completed, len(placements))
        root, _ = prepared[die]
        local_bounds = root.bounding_box()
        (x0, y0), (x1, y1) = local_bounds
        anchor = item.anchor(local_bounds, align_origin)
        tolerance = step / 2 + 1e-9
        placement_grid = item.grid
        if placement_grid is not None and not item.customized:
            if max(abs(x0 - anchor[0]), abs(x1 - anchor[0])) > placement_grid.width / 2 + tolerance or (
                max(abs(y0 - anchor[1]), abs(y1 - anchor[1])) > placement_grid.height / 2 + tolerance
            ):
                problems.append(f"{label} 超出格位尺寸。")
                continue
        ideal_origin, = item.pose.points([(-anchor[0], -anchor[1])])
        # Keep the previous floating-point transform for ordinary grid placements.
        if placement_grid is not None and not item.customized:
            dx, dy = placement_grid.offset(*anchor)
            ideal_origin = item.pose.x - dx, item.pose.y - dy
        origin = tuple(round(value / step) * step for value in ideal_origin)
        reference = gdstk.Reference(root, origin=origin, rotation=item.angle)
        bounds = reference.bounding_box()
        die_outline = Pose(*origin, degrees(item.angle)).points([
            (x0, y0), (x1, y0), (x1, y1), (x0, y1),
        ])
        if any(abs(coordinate / step) >= 2**31 - 1 for corner in die_outline for coordinate in corner):
            problems.append(f"{label} 超出目前 GDS 精度可表示的座標範圍。")
            continue
        if placement_grid is not None and item.customized:
            cx, cy = placement_grid.center(item.slot)
            c, s = cos(placement_grid.angle), sin(placement_grid.angle)
            local_points = [(c*(x-cx)+s*(y-cy), -s*(x-cx)+c*(y-cy)) for x, y in die_outline]
            if any(abs(u) > placement_grid.width/2 + step or abs(v) > placement_grid.height/2 + step
                   for u, v in local_points):
                problems.append(f"{label} 超出格位尺寸。")
                continue
        corners = die_outline if item.customized or placement_grid is None else placement_grid.corners(item.slot)
        footprint = gdstk.Polygon(corners)
        footprint_bounds = footprint.bounding_box()
        for other, other_footprint, other_bounds in occupied:
            if _bbox_overlap(footprint_bounds, other_bounds) and gdstk.boolean(
                footprint, other_footprint, "and", precision=step,
            ):
                problems.append(f"{label} 與 {other} 重疊。")
                break
        occupied.append((label, footprint, footprint_bounds))
        if boundary and gdstk.boolean(gdstk.Polygon(die_outline), boundary, "not", precision=step):
            problems.append(f"{label} 超出光罩有效邊界。")
        candidates = [polygon for polygon, bbox in street if _bbox_overlap(bounds, bbox)]
        if candidates:
            polygons = reference.get_polygons()
            for layer, datatype in sorted(street_layers):
                obstacles = [p for p in candidates if (p.layer, p.datatype) == (layer, datatype)]
                if obstacles and gdstk.boolean(polygons, obstacles, "and", precision=step):
                    problems.append(f"{label} 與切割道 {layer}/{datatype} 重疊。")
        mask.add(reference)
        planned.append((root.name, origin, item.angle))

    if problems:
        details = "\n".join(problems[:12])
        more = f"\n另有 {len(problems)-12} 項問題。" if len(problems) > 12 else ""
        raise ValueError(f"請修正放置問題。\n{details}{more}")

    progress("檢查 GDS 座標範圍")
    output = gdstk.Library(name=layout.name, unit=MICROMETRE, precision=precision)
    output.add(*layout.cells)
    for cell in output.cells:
        bounds = cell.bounding_box()
        if bounds and any(abs(value / step) >= 2**31 - 1 for corner in bounds for value in corner):
            raise ValueError(f"Cell {cell.name} 超出目前精度所能表示的 GDS 座標範圍。")

    with TemporaryDirectory(dir=destination.parent) as directory:
        staged = Path(directory) / "layout.gds"
        progress(f"寫入 {destination.name}")
        write_layout(output, staged)
        progress(f"讀回並驗證 {destination.name}")
        reopened = read_layout(staged)
        if unresolved(reopened.cells) or {cell.name for cell in reopened.cells} != names:
            raise ValueError("匯出驗證失敗：cell 參照或名稱不完整。")
        written_mask = select_top(reopened, mask.name)
        if len(written_mask.references) != len(mask.references):
            raise ValueError("匯出驗證失敗：頂層的放置數量不一致。")
        placed = written_mask.references[-len(planned):]
        if len(placed) != len(planned):
            raise ValueError("匯出驗證失敗：放置座標或旋轉角不一致。")
        for ref, (name, origin, angle) in zip(placed, planned):
            if ref.cell_name != name or hypot(ref.origin[0]-origin[0], ref.origin[1]-origin[1]) > step / 2 + 1e-9 or (
                abs(sin(ref.rotation) - sin(angle)) > 1e-10 or abs(cos(ref.rotation) - cos(angle)) > 1e-10
            ):
                raise ValueError("匯出驗證失敗：放置座標或旋轉角不一致。")
        report = ExportResult(len(planned), written_mask.name, geometry_layers(written_mask), skipped_references)
        staged.replace(destination)
    return report
