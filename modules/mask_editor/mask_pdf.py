"""Stream mask geometry into a one-page vector PDF with reusable cell forms."""

from math import cos, sin
import zlib

from mask_layout import ignore_progress


POINTS_PER_UM = 72 / 25400


def _numbers(values):
    return " ".join(f"{value:.10f}".rstrip("0").rstrip(".") or "0" for value in values)


class _Pdf:
    def __init__(self, file):
        self.file = file
        self.offsets = {}
        self.next_number = 1
        file.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")

    def reserve(self):
        number = self.next_number
        self.next_number += 1
        return number

    def begin(self, number):
        self.offsets[number] = self.file.tell()
        self.file.write(f"{number} 0 obj\n".encode("ascii"))

    def object(self, number, contents):
        self.begin(number)
        self.file.write((contents + "\nendobj\n").encode("ascii"))

    def stream(self, number, dictionary, commands):
        length = self.reserve()
        self.begin(number)
        header = f"<< {dictionary} /Length {length} 0 R /Filter /FlateDecode >>\nstream\n"
        self.file.write(header.encode("ascii"))
        start = self.file.tell()
        compressor = zlib.compressobj(level=3)
        for command in commands:
            self.file.write(compressor.compress(command.encode("ascii")))
        self.file.write(compressor.flush())
        size = self.file.tell() - start
        self.file.write(b"\nendstream\nendobj\n")
        self.object(length, str(size))

    def finish(self, catalog):
        start = self.file.tell()
        self.file.write(f"xref\n0 {self.next_number}\n0000000000 65535 f \n".encode("ascii"))
        for number in range(1, self.next_number):
            offset = self.offsets[number]
            if offset >= 10**10:
                raise ValueError("PDF 超出檔案大小上限。")
            self.file.write(f"{offset:010d} 00000 n \n".encode("ascii"))
        trailer = f"trailer\n<< /Size {self.next_number} /Root {catalog} 0 R >>\nstartxref\n{start}\n%%EOF\n"
        self.file.write(trailer.encode("ascii"))


def _offsets(element):
    repetition = element.repetition
    if repetition.size:
        yield from repetition.get_offsets()
    else:
        yield 0, 0


def _polygon_commands(polygon):
    points = polygon.points.tolist()
    if len(points) < 3:
        return
    # Even-odd per boundary preserves GDS keyhole cutouts. Separate paint
    # commands let geometry from another boundary fill a cutout if it overlaps.
    x, y = points[0]
    outline = [f"{x:.9f} {y:.9f} m\n"]
    outline.extend(f"{x:.9f} {y:.9f} l\n" for x, y in points[1:])
    outline.append("h f*\n")
    commands = "".join(outline)
    for dx, dy in _offsets(polygon):
        if dx or dy:
            yield f"q 1 0 0 1 {_numbers((dx, dy))} cm\n{commands}Q\n"
        else:
            yield commands


def _form_commands(cell, forms):
    for polygon in cell.polygons:
        yield from _polygon_commands(polygon)
    for path in cell.paths:
        for polygon in path.to_polygons():
            for dx, dy in _offsets(path):
                if dx or dy:
                    yield f"q 1 0 0 1 {_numbers((dx, dy))} cm\n"
                yield from _polygon_commands(polygon)
                if dx or dy:
                    yield "Q\n"
    for reference in cell.references:
        number = forms.get(reference.cell_name)
        if number is None:
            continue
        angle = reference.rotation
        magnification = reference.magnification
        a, b = magnification * cos(angle), magnification * sin(angle)
        reflection = -1 if reference.x_reflection else 1
        x, y = reference.origin
        for dx, dy in _offsets(reference):
            matrix = _numbers((a, b, -b * reflection, a * reflection, x + dx, y + dy))
            yield f"q {matrix} cm /F{number} Do Q\n"


def write_mask_pdf(path, top, extent, *, progress=ignore_progress):
    progress("準備 PDF 版圖範圍")
    (left, bottom), (right, upper) = extent
    scale = POINTS_PER_UM
    width, height = (right - left) * scale, (upper - bottom) * scale
    if not (0 < width <= 14400 and 0 < height <= 14400):
        raise ValueError("光罩尺寸超出 1:1 PDF 可表示的頁面範圍。")
    cells = [top, *sorted(top.dependencies(recursive=True), key=lambda cell: cell.name)]
    bounds = {cell.name: cell.bounding_box() for cell in cells}
    with path.open("wb") as file:
        pdf = _Pdf(file)
        catalog, pages, page, content = (pdf.reserve() for _ in range(4))
        forms = {cell.name: pdf.reserve() for cell in cells if bounds[cell.name] is not None}
        pdf.object(catalog, f"<< /Type /Catalog /Pages {pages} 0 R >>")
        pdf.object(pages, f"<< /Type /Pages /Count 1 /Kids [{page} 0 R] >>")
        root = forms.get(top.name)
        page_resources = f"/F{root} {root} 0 R" if root is not None else ""
        pdf.object(page, f"<< /Type /Page /Parent {pages} 0 R /MediaBox [0 0 {_numbers((width, height))}] "
                         f"/Resources << /XObject << {page_resources} >> >> /Contents {content} 0 R >>")
        page_ops = [f"1 g 0 0 {_numbers((width, height))} re f\n0 g\n"]
        if root is not None:
            placement = _numbers((scale, 0, 0, scale, -left * scale, -bottom * scale))
            page_ops.append(f"q {placement} cm /F{root} Do Q\n")
        pdf.stream(content, "", page_ops)
        drawn_cells = (cell for cell in cells if cell.name in forms)
        for completed, cell in enumerate(drawn_cells):
            progress(f"寫入向量圖形 {cell.name}（已完成 cell）", completed, len(forms))
            (x0, y0), (x1, y1) = bounds[cell.name]
            bbox = _numbers((x0 - 1, y0 - 1, x1 + 1, y1 + 1))
            dependencies = sorted({forms[r.cell_name] for r in cell.references if r.cell_name in forms})
            references = " ".join(f"/F{number} {number} 0 R" for number in dependencies)
            dictionary = (f"/Type /XObject /Subtype /Form /BBox [{bbox}] "
                          f"/Resources << /XObject << {references} >> >>")
            pdf.stream(forms[cell.name], dictionary, _form_commands(cell, forms))
        progress("完成 PDF 索引", len(forms), len(forms))
        pdf.finish(catalog)
