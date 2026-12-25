"""Export a matched set of GDS, black/white PDF, and die placement PNG files."""

from collections import Counter
from colorsys import hls_to_rgb
from dataclasses import dataclass
from math import degrees, hypot
from pathlib import Path
import re
from tempfile import TemporaryDirectory

import gdstk

import mask_layout as layout
from mask_pdf import write_mask_pdf


PATTERN_COLORS = (
    "#1768c4",  # blue
    "#f9bb19",  # yellow
    "#be2955",  # raspberry
    "#007d68",  # dark teal
    "#873db3",  # purple
    "#f27628",  # orange
    "#668b19",  # olive green
    "#7b4729",  # brown
    "#46c6ea",  # cyan
    "#ee86c8",  # pink
)


def pattern_color(pattern):
    if pattern < len(PATTERN_COLORS):
        return PATTERN_COLORS[pattern]
    hue = (pattern * 137) % 360 / 360
    rgb = hls_to_rgb(hue, 0.83, 0.58)
    return "#" + "".join(f"{round(channel * 255):02x}" for channel in rgb)


def pattern_text_color(background):
    channels = [value / 255 for value in bytes.fromhex(background[1:])]
    linear = [value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
              for value in channels]
    luminance = sum(value * weight for value, weight in zip(linear, (0.2126, 0.7152, 0.0722)))
    # Pick the higher-contrast of black and white for this background.
    return "#000000" if luminance >= 0.179 else "#ffffff"


@dataclass(frozen=True)
class MaskGroup:
    name: str
    layers: frozenset[tuple[int, int]]


@dataclass(frozen=True)
class BundleResult:
    mask: layout.ExportResult
    directory: Path
    groups: tuple[MaskGroup, ...]


def available_layers(mask_layers, allocation, *, progress=layout.ignore_progress):
    layers = set(mask_layers)
    dies = sorted(set(allocation.values()), key=lambda die: (die.pattern, die.number))
    for completed, die in enumerate(dies):
        progress(f"讀取 {die.label} 的圖層（已完成 die）", completed, len(dies))
        layers.update(gdstk.gds_info(die.path)["layers_and_datatypes"])
    return tuple(sorted(layers))


def alignment_layers(mask_top):
    # This template keeps the wafer-scale marks in the original frame_M2 cell.
    for cell in (mask_top, *mask_top.dependencies(recursive=True)):
        if cell.name == "frame_M2":
            return frozenset(layout.geometry_layers(cell))
    return frozenset()


def default_groups(layers, shared_layers=()):
    available = frozenset(layers)
    shared = available.intersection(shared_layers)
    process = available - shared or available
    groups = []
    for layer in sorted({number for number, _ in process}):
        group_layers = shared.union(pair for pair in process if pair[0] == layer)
        name = "_".join(f"L{number}" for number in (layer, *sorted({a for a, _ in shared} - {layer})))
        groups.append(MaskGroup(name, group_layers))
    return tuple(groups)


def validate_groups(groups, available):
    names = {"完整"}
    for group in groups:
        name = group.name
        if (not name or name != name.strip() or name.endswith(".") or len(name) > 64
                or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)):
            raise ValueError(f"分層名稱無法用於檔名：{name!r}")
        if name.casefold() in names:
            raise ValueError(f"分層名稱重複：{name}")
        if not group.layers or group.layers - set(available):
            raise ValueError(f"「{name}」未選圖層，或包含不存在的圖層。")
        names.add(name.casefold())


def _extent(top, grids):
    points = [point for grid, enabled in grids for slot in enabled for point in grid.corners(slot)]
    if bounds := top.bounding_box():
        points.extend(bounds)
    xs, ys = zip(*points)
    return (min(xs), min(ys)), (max(xs), max(ys))


def _placement_signatures(top):
    return [
        (ref.cell_name, ref.origin, ref.rotation, ref.magnification, ref.x_reflection,
         tuple(map(tuple, ref.repetition.get_offsets())))
        for ref in top.references
    ]


def _export_group(full_path, top_name, directory, group, extent, placements, gds_progress, pdf_progress):
    stem = directory / f"光罩_{group.name}"
    gds_progress("依分組讀取圖層")
    subset = layout.read_layout(full_path, group.layers)
    top = layout.select_top(subset, top_name)
    if set(layout.geometry_layers(top)) != group.layers or _placement_signatures(top) != placements:
        raise ValueError(f"「{group.name}」的分層內容或放置座標不一致。")
    gds_path = stem.with_name(stem.name + ".gds")
    gds_progress("寫入分層 GDS")
    layout.write_layout(subset, gds_path)
    del top, subset

    gds_progress("讀回並驗證分層 GDS")
    verified = layout.read_layout(gds_path)
    top = layout.select_top(verified, top_name)
    if (layout.unresolved(verified.cells) or set(layout.geometry_layers(top)) != group.layers
            or _placement_signatures(top) != placements):
        raise ValueError(f"「{group.name}」的 GDS 讀回驗證失敗。")
    write_mask_pdf(stem.with_name(stem.name + ".pdf"), top, extent, progress=pdf_progress)


def export_bundle(mask_path, top_name, grid, allocation, enabled, destination, street_layers, groups,
                  *, align_origin=False, placements=None, regions=(), boundary_layers=(),
                  progress=layout.ignore_progress):
    if destination.exists():
        raise FileExistsError(f"套件資料夾已存在：{destination}")
    if placements is None and set(allocation) - enabled:
        raise ValueError("有 die 被放在停用格位。")
    if regions and placements is None:
        raise ValueError("多區配置圖需要已解析的放置資料。")
    groups = tuple(groups)
    total_steps = 4 + 2 * len(groups)

    def stage(step, file_name):
        def report(message, completed=None, total=None):
            progress(f"套件 {step}/{total_steps} · {file_name} · {message}", completed, total)
        return report

    with TemporaryDirectory(dir=destination.parent) as temporary:
        directory = Path(temporary)
        full_path = directory / "光罩_完整.gds"
        report = layout.export_mask(mask_path, top_name, grid, allocation, full_path, street_layers,
                                    align_origin=align_origin, top_only=True, placements=placements,
                                    boundary_layers=boundary_layers, progress=stage(1, full_path.name))
        validate_groups(groups, report.layers)
        full_pdf = directory / "光罩_完整.pdf"
        pdf_progress = stage(2, full_pdf.name)
        pdf_progress("讀取完整 GDS")
        full = layout.read_layout(full_path)
        top = layout.select_top(full, report.top_name)
        grids = [(region.grid, region.enabled) for region in regions] or [(grid, enabled)]
        extent = _extent(top, grids)
        signatures = _placement_signatures(top)
        if regions:
            outlines = []
            for reference in top.references[-report.placed:]:
                (x0, y0), (x1, y1) = reference.cell.bounding_box()
                pose = layout.Pose(*reference.origin, degrees(reference.rotation))
                outlines.append(pose.points([(x0, y0), (x1, y0), (x1, y1), (x0, y1)]))
        write_mask_pdf(full_pdf, top, extent, progress=pdf_progress)
        del top, full
        for index, group in enumerate(groups):
            stem = f"光罩_{group.name}"
            step = 3 + 2 * index
            _export_group(full_path, report.top_name, directory, group, extent, signatures,
                          stage(step, stem + ".gds"), stage(step + 1, stem + ".pdf"))
        map_path = directory / "die_配置圖.png"
        stage(total_steps - 1, map_path.name)("產生並驗證配置圖")
        if regions:
            write_placement_map(map_path, extent, regions, placements, outlines)
        else:
            write_die_map(map_path, mask_path.name, grid, allocation, enabled)
        stage(total_steps, destination.name)("完成套件資料夾")
        if destination.exists():
            raise FileExistsError(f"套件資料夾已存在：{destination}")
        directory.rename(destination)
    return BundleResult(report, destination, groups)


def write_die_map(path, mask_name, grid, allocation, enabled):
    from PIL import Image, ImageDraw, ImageFont
    from PIL.PngImagePlugin import PngInfo

    rows = grid.last_row - grid.first_row + 1
    cols = grid.last_col - grid.first_col + 1
    cell_width, cell_height = 138, 102
    left, upper = 110, 264
    width = max(1320, left + cols * cell_width + 62)
    bottom = upper + rows * cell_height
    inventory = Counter(die.pattern for die in allocation.values())
    legend_patterns = sorted(inventory)
    legend_columns = (width - 225 - 56) // 119
    legend_rows = max(1, (len(legend_patterns) + legend_columns - 1) // legend_columns)
    extra_legend_height = (legend_rows - 1) * 46
    height = bottom + 215 + extra_legend_height
    image = Image.new("RGB", (width, height), "#f5f7fb")
    draw = ImageDraw.Draw(image)
    bold = ImageFont.load_default(size=48)
    medium = ImageFont.load_default(size=27)
    small = ImageFont.load_default(size=22)
    tiny = ImageFont.load_default(size=19)
    ink, muted, accent = "#142839", "#53667e", "#245d75"

    draw.rectangle((0, 0, width, 11), fill=accent)
    draw.text((55, 38), "DIE PLACEMENT", fill=ink, font=bold)
    summary = f"{len(allocation)} placed  /  {len(enabled)} usable  /  {rows} rows x {cols} columns"
    draw.text((56, 106), summary, fill=muted, font=medium)
    pitch_x, pitch_y = grid.pitch
    scale = f"Pitch {pitch_x:g} x {pitch_y:g} um   |   Die {grid.width:g} x {grid.height:g} um"
    if grid.cuts:
        scale += f"   |   Street {grid.cuts[0]:g} x {grid.cuts[1]:g} um"
    draw.text((56, 149), scale, fill=ink, font=small)
    position = (f"Grid anchor ({grid.x:g}, {grid.y:g}) um    "
                f"Column +1 ({grid.col_x:g}, {grid.col_y:g})    Row +1 ({grid.row_x:g}, {grid.row_y:g})")
    draw.text((56, 181), position, fill=muted, font=tiny)
    draw.text((56, 221), "ROW", fill=accent, font=tiny)
    for col in range(grid.first_col, grid.last_col + 1):
        x = left + (col - grid.first_col + .5) * cell_width
        draw.text((x, upper - 22), f"C{col}", anchor="mm", fill=accent, font=small)
    for row in range(grid.first_row, grid.last_row + 1):
        y = upper + (row - grid.first_row + .5) * cell_height
        draw.text((left - 15, y), str(row), anchor="rm", fill=accent, font=small)

    for slot in grid.slots():
        row, col = slot
        x = left + (col - grid.first_col) * cell_width
        y = upper + (row - grid.first_row) * cell_height
        die = allocation.get(slot)
        color = pattern_color(die.pattern) if die else ("#ffffff" if slot in enabled else "#e1e5ec")
        draw.rounded_rectangle((x + 2, y + 2, x + cell_width - 3, y + cell_height - 3), radius=8,
                               fill=color, outline="#a9b6c6", width=1)
        if die:
            text_color = pattern_text_color(color)
            draw.text((x + cell_width / 2, y + 28), f"P{die.pattern}", anchor="mm", fill=text_color, font=medium)
            draw.text((x + cell_width / 2, y + 66), f"D{die.number:02d}", anchor="mm", fill=text_color, font=small)
        else:
            label = "Empty" if slot in enabled else "Disabled"
            draw.text((x + cell_width / 2, y + cell_height / 2), label, anchor="mm", fill=muted, font=tiny)

    draw.text((56, bottom + 41), "PATTERNS", fill=accent, font=small)
    for index, pattern in enumerate(legend_patterns):
        row, column = divmod(index, legend_columns)
        x, y = 225 + column * 119, bottom + 41 + row * 46
        color = pattern_color(pattern)
        draw.rounded_rectangle((x, y - 4, x + 104, y + 32), radius=6, fill=color)
        draw.text((x + 52, y + 14), f"P{pattern}  {inventory[pattern]}", anchor="mm",
                  fill=pattern_text_color(color), font=tiny)
    footer = bottom + 104 + extra_legend_height
    draw.line((56, footer, width - 56, footer), fill="#b9c6d5", width=2)
    draw.text((56, footer + 20), "Row and column indices follow the editor table. Vectors are in GDS X/Y.",
              fill=muted, font=tiny)
    # Record the original filename without depending on a platform's CJK fonts.
    metadata = PngInfo()
    metadata.add_itxt("Mask", mask_name)
    placements = "\n".join(
        f"{row},{col},{die.label}" for (row, col), die in sorted(allocation.items())
    )
    metadata.add_itxt("Placements", placements)
    image.save(path, dpi=(300, 300), pnginfo=metadata)
    with Image.open(path) as written:
        if written.size != (width, height) or written.info.get("Placements") != placements:
            raise ValueError("PNG 配置圖的尺寸或 die 編號驗證失敗。")
        written.verify()


def write_placement_map(path, extent, regions, placements, outlines):
    """Draw the physical layout and identify each placement by its numbered row."""
    from PIL import Image, ImageDraw, ImageFont
    from PIL.PngImagePlugin import PngInfo

    (left, bottom), (right, top) = extent
    width = 1440
    scale = min(1280 / (right-left), 900 / (top-bottom))
    region_columns = 3
    region_rows = (len(regions) + region_columns - 1) // region_columns
    map_top = 142 + 26 * region_rows
    map_bottom = map_top + round((top-bottom)*scale)
    columns = 2
    rows = (len(placements) + columns - 1) // columns
    image = Image.new("RGB", (width, map_bottom + 132 + 28*rows), "#f5f7fb")
    draw = ImageDraw.Draw(image)
    title = ImageFont.load_default(size=40)
    text = ImageFont.load_default(size=22)
    small = ImageFont.load_default(size=17)
    zone_font = None
    for name in ("NotoSansCJK-Regular.ttc", "msjh.ttc", "PingFang.ttc"):
        try:
            zone_font = ImageFont.truetype(name, 17)
        except OSError:
            continue
        break
    ink = "#142839"

    def screen(points):
        return [(75 + (x-left)*scale, map_top + (top-y)*scale) for x, y in points]

    draw.text((42, 30), "DIE PLACEMENT", font=title, fill=ink)
    draw.text((44, 84), f"{len(placements)} placements / {len(regions)} grid regions / GDS coordinates in um",
              font=text, fill=ink)
    for index, region in enumerate(regions):
        row, col = divmod(index, region_columns)
        label = region.name
        if zone_font is None:
            label = label.encode("ascii", "ignore").decode().strip()
        draw.text((46 + col*460, 117 + row*26), f"Z{index+1}  {label[:38]}", font=zone_font or small, fill=ink)
        for slot in sorted(region.enabled):
            draw.polygon(screen(region.grid.corners(slot)), fill="#ffffff", outline="#9aabbb")

    region_ids = {region.name: i for i, region in enumerate(regions, 1)}
    metadata_rows = []
    if len(placements) != len(outlines):
        raise ValueError("PNG 配置圖的放置資料與外框數量不一致。")
    for index, (item, outline) in enumerate(zip(placements, outlines), start=1):
        color = pattern_color(item.die.pattern)
        vertices = screen(outline)
        draw.polygon(vertices, fill=color, outline=ink)
        center = (sum(x for x, _ in vertices)/4, sum(y for _, y in vertices)/4)
        if min(hypot(x2-x1, y2-y1) for (x1,y1),(x2,y2) in zip(vertices,vertices[1:]+vertices[:1])) >= 19:
            draw.text(center, str(index), fill=pattern_text_color(color), font=small, anchor="mm")
        if item.slot is None:
            location = f"Free {item.label.split()[-1]}"
        else:
            name = item.label.rsplit(" (", 1)[0]
            location = f"Z{region_ids[name]} R{item.slot[0]} C{item.slot[1]}"
        col, row = divmod(index - 1, rows)
        x, y = 46 + col*690, map_bottom + 84 + row*28
        draw.rounded_rectangle((x, y, x+40, y+23), radius=4, fill=color)
        draw.text((x+20, y+11), str(index), font=small, fill=pattern_text_color(color), anchor="mm")
        caption = (f"{location}  {item.die.label}   "
                   f"({item.pose.x:.3f}, {item.pose.y:.3f})   {item.pose.degrees:g} deg")
        draw.text((x+50, y), caption, font=small, fill=ink)
        metadata_rows.append(f"{index},{item.label},{item.die.label},{item.pose.x},{item.pose.y},{item.pose.degrees}")
    draw.text((46, map_bottom + 36), "PLACEMENTS", font=text, fill=ink)
    metadata = PngInfo()
    metadata.add_itxt("Regions", "\n".join(f"Z{i}: {name}" for name,i in region_ids.items()))
    metadata.add_itxt("Placements", "\n".join(metadata_rows))
    image.save(path, dpi=(300,300), pnginfo=metadata)
    with Image.open(path) as saved:
        if saved.info.get("Placements") != "\n".join(metadata_rows):
            raise ValueError("PNG 配置圖的放置資料驗證失敗。")
        saved.verify()
