"""FlexiTools module for converting GDSII layout files to PNG images."""

import logging
import math
import os
from pathlib import Path
from queue import Empty, SimpleQueue
from tempfile import TemporaryDirectory
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from main import Module

__version__ = "1.1.0"

_IMPORT_ERROR = None
try:
    import gdstk
    from PIL import Image, ImageDraw
except ImportError as exc:
    _IMPORT_ERROR = exc


class ConversionError(ValueError):
    """A conversion error with a message that the module can translate."""

    def __init__(self, key, message):
        super().__init__(message)
        self.key = f"module_gds_to_png_{key}"


def image_size(width, height, resolution, padding, max_pixels):
    minimum_side = 2 * padding + 1
    if minimum_side ** 2 > max_pixels:
        raise ConversionError("err_pixel_budget", "The maximum pixel count is too low for the requested padding.")

    def dimensions(scale):
        return max(1, math.ceil(width * scale)) + 2 * padding, max(1, math.ceil(height * scale)) + 2 * padding

    # The shorter side occupies at least one pixel plus its margins.
    longest_content = max_pixels // minimum_side - 2 * padding
    upper = min(resolution, longest_content / max(width, height))
    img_width, img_height = dimensions(upper)
    if img_width * img_height <= max_pixels:
        return img_width, img_height, upper

    # Preserve the aspect ratio and account for padding and integer rounding.
    lower = 0.0
    for _ in range(56):
        midpoint = (lower + upper) / 2
        img_width, img_height = dimensions(midpoint)
        if img_width * img_height <= max_pixels:
            lower = midpoint
        else:
            upper = midpoint
    img_width, img_height = dimensions(lower)
    return img_width, img_height, lower


def validate_options(resolution, padding, max_pixels):
    if not math.isfinite(resolution) or resolution <= 0:
        raise ConversionError("err_resolution", "Resolution must be a finite number greater than 0.")
    if not isinstance(padding, int) or padding < 0:
        raise ConversionError("err_padding", "Padding must be a non-negative integer.")
    if not isinstance(max_pixels, int) or max_pixels <= 0:
        raise ConversionError("err_max_pixels", "Maximum pixels must be a positive integer.")


def gds_to_png(
    gds_path,
    png_path,
    resolution=50.0,
    padding=20,
    max_pixels=100_000_000,
):
    """Render all top-level polygons in a GDSII file to a black-on-white PNG."""
    if _IMPORT_ERROR is not None:
        raise RuntimeError("Install gdstk and Pillow to convert GDS files.") from _IMPORT_ERROR
    validate_options(resolution, padding, max_pixels)
    gds_path = Path(gds_path)
    output = Path(png_path)
    if output.resolve() == gds_path.resolve():
        raise ConversionError("err_same_file", "Choose an output path different from the GDS source.")
    if output.suffix.lower() != ".png":
        raise ConversionError("err_png_extension", "The output filename must end in .png.")

    library = gdstk.read_gds(gds_path)
    gds_to_um = library.unit * 1e6

    top_cells = library.top_level()
    if not top_cells:
        raise ConversionError("err_top_cells", "No top-level cell found in the GDS file.")

    polygons = []
    min_x = math.inf
    max_x = -math.inf
    min_y = math.inf
    max_y = -math.inf

    for cell in top_cells:
        polys = cell.get_polygons(apply_repetitions=True, include_paths=True)
        for poly in polys:
            points = poly.points
            if len(points) >= 3:
                polygons.append(points)
                px_min = float(points[:, 0].min())
                px_max = float(points[:, 0].max())
                py_min = float(points[:, 1].min())
                py_max = float(points[:, 1].max())
                if px_min < min_x:
                    min_x = px_min
                if px_max > max_x:
                    max_x = px_max
                if py_min < min_y:
                    min_y = py_min
                if py_max > max_y:
                    max_y = py_max

    if not polygons:
        raise ConversionError("err_polygons", "No drawable polygons found in the GDS file.")

    width_um = (max_x - min_x) * gds_to_um
    height_um = (max_y - min_y) * gds_to_um
    if not all(math.isfinite(value) and value > 0 for value in (width_um, height_um)):
        raise ConversionError("err_dimensions", "The GDS layout must have a positive width and height.")

    img_width, img_height, actual_resolution = image_size(width_um, height_um, resolution, padding, max_pixels)

    image = Image.new("RGB", (img_width, img_height), (255, 255, 255))
    draw = ImageDraw.Draw(image)

    scale = gds_to_um * actual_resolution
    for points in polygons:
        pixel_points = [
            (round((float(x) - min_x) * scale + padding), round((max_y - float(y)) * scale + padding))
            for x, y in points
        ]
        draw.polygon(pixel_points, fill=(0, 0, 0))

    with TemporaryDirectory(dir=output.parent) as directory:
        staged = Path(directory) / "conversion.png"
        image.save(staged, format="PNG")
        staged.replace(output)

    return {
        "width": img_width,
        "height": img_height,
        "layout_width": width_um,
        "layout_height": height_um,
        "input_resolution": resolution,
        "actual_resolution": actual_resolution,
    }


class GdsToPngModule(Module):
    def __init__(self, master, shared_state, module_name="gds_to_png", gui_manager=None):
        self._destroyed = False
        self._poll_after_id = None
        self._result_queue = SimpleQueue()
        self._converting = False
        self._status_key = "module_gds_to_png_status_ready"
        self._status_color = "blue"

        self.missing_label = None
        self.lbl_heading = None
        self.lbl_gds = None
        self.lbl_png = None
        self.btn_browse_gds = None
        self.btn_browse_png = None
        self.lbl_resolution = None
        self.lbl_padding = None
        self.lbl_max_pixels = None
        self.btn_convert = None
        self.status_label = None

        super().__init__(master, shared_state, module_name, gui_manager)

        if _IMPORT_ERROR is not None:
            self.shared_state.log(
                f"GdsToPngModule missing dependency: {_IMPORT_ERROR}",
                level=logging.ERROR,
            )
            self._build_missing_dependency_ui()
            self.update_language()
            return

        self.gds_path = tk.StringVar(master=self.frame)
        self.png_path = tk.StringVar(master=self.frame)
        self.resolution = tk.StringVar(master=self.frame, value="50")
        self.padding = tk.StringVar(master=self.frame, value="20")
        self.max_pixels = tk.StringVar(master=self.frame, value="100000000")

        self.create_ui()
        self.update_language()
        self.shared_state.log(f"GdsToPngModule '{self.module_name}' initialized.")

    def _build_missing_dependency_ui(self):
        container = ttk.Frame(self.frame, padding=20)
        container.pack(fill=tk.BOTH, expand=True)
        self.missing_label = ttk.Label(container, text="", justify="center", wraplength=420)
        self.missing_label.pack(expand=True)

    def create_ui(self):
        frame = ttk.Frame(self.frame, padding=16)
        frame.pack(fill=tk.BOTH, expand=True)

        self.lbl_heading = ttk.Label(frame, text="", font=("Arial", 14, "bold"))
        self.lbl_heading.pack(pady=(0, 12))

        # GDS input row
        self.lbl_gds = ttk.Label(frame, text="")
        self.lbl_gds.pack(anchor="w")

        row_gds = ttk.Frame(frame)
        row_gds.pack(fill=tk.X, pady=4)
        ttk.Entry(row_gds, textvariable=self.gds_path).pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.btn_browse_gds = ttk.Button(row_gds, text="", command=self.select_gds)
        self.btn_browse_gds.pack(side=tk.RIGHT, padx=(6, 0))

        # PNG output row
        self.lbl_png = ttk.Label(frame, text="")
        self.lbl_png.pack(anchor="w", pady=(6, 0))

        row_png = ttk.Frame(frame)
        row_png.pack(fill=tk.X, pady=4)
        ttk.Entry(row_png, textvariable=self.png_path).pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.btn_browse_png = ttk.Button(row_png, text="", command=self.select_png)
        self.btn_browse_png.pack(side=tk.RIGHT, padx=(6, 0))

        # Numeric options
        options = ttk.Frame(frame)
        options.pack(fill=tk.X, pady=(10, 6))
        options.columnconfigure(1, weight=1)

        self.lbl_resolution = ttk.Label(options, text="")
        self.lbl_resolution.grid(row=0, column=0, sticky="w", pady=3, padx=(0, 8))
        ttk.Entry(options, textvariable=self.resolution, width=18).grid(row=0, column=1, sticky="w", pady=3)

        self.lbl_padding = ttk.Label(options, text="")
        self.lbl_padding.grid(row=1, column=0, sticky="w", pady=3, padx=(0, 8))
        ttk.Entry(options, textvariable=self.padding, width=18).grid(row=1, column=1, sticky="w", pady=3)

        self.lbl_max_pixels = ttk.Label(options, text="")
        self.lbl_max_pixels.grid(row=2, column=0, sticky="w", pady=3, padx=(0, 8))
        ttk.Entry(options, textvariable=self.max_pixels, width=18).grid(row=2, column=1, sticky="w", pady=3)

        # Convert button
        self.btn_convert = ttk.Button(frame, text="", command=self.convert)
        self.btn_convert.pack(pady=(12, 6))

        # Status
        self.status_label = ttk.Label(frame, text="", foreground=self._status_color)
        self.status_label.pack(pady=4)
        ttk.Label(frame, text=f"v{__version__}").pack(side=tk.BOTTOM, anchor=tk.SE)

    def _set_status(self, key, color="blue"):
        self._status_key = key
        self._status_color = color
        if self.status_label and self.status_label.winfo_exists():
            defaults = {
                "module_gds_to_png_status_ready": "Ready",
                "module_gds_to_png_status_converting": "Converting...",
                "module_gds_to_png_status_done": "Conversion completed!",
                "module_gds_to_png_status_failed": "Conversion failed",
            }
            self.status_label.config(text=self.tr(key, defaults.get(key, key)), foreground=color)

    def update_language(self):
        super().update_language()

        if getattr(self, "missing_label", None) is not None:
            self.missing_label.config(
                text=self.tr(
                    "module_gds_to_png_missing_dep",
                    "Install gdstk and Pillow in the Python environment used by FlexiTools.",
                )
            )
            return

        if not getattr(self, "lbl_heading", None):
            return

        self.lbl_heading.config(text=self.tr("module_gds_to_png_lbl_heading", "GDS to PNG Converter"))
        self.lbl_gds.config(text=self.tr("module_gds_to_png_lbl_gds", "GDS Input File:"))
        self.lbl_png.config(text=self.tr("module_gds_to_png_lbl_png", "PNG Output File:"))
        browse_text = self.tr("module_gds_to_png_btn_browse", "Browse")
        self.btn_browse_gds.config(text=browse_text)
        self.btn_browse_png.config(text=browse_text)
        self.lbl_resolution.config(text=self.tr("module_gds_to_png_lbl_resolution", "Resolution (pixels / µm):"))
        self.lbl_padding.config(text=self.tr("module_gds_to_png_lbl_padding", "Image Padding (pixels):"))
        self.lbl_max_pixels.config(text=self.tr("module_gds_to_png_lbl_max_pixels", "Maximum Image Pixels:"))
        self.btn_convert.config(text=self.tr("module_gds_to_png_btn_convert", "Convert GDS to PNG"))
        self._set_status(self._status_key, self._status_color)

    def select_gds(self):
        path = filedialog.askopenfilename(
            parent=self.frame,
            filetypes=[
                (self.tr("module_gds_to_png_file_gds", "GDS files"), "*.gds *.gdsii *.GDS *.GDSII"),
                (self.tr("module_gds_to_png_file_all", "All files"), "*"),
            ],
        )
        if path:
            self.gds_path.set(path)
            base = os.path.splitext(path)[0]
            self.png_path.set(base + ".png")

    def select_png(self):
        path = filedialog.asksaveasfilename(
            parent=self.frame,
            defaultextension=".png",
            filetypes=[(self.tr("module_gds_to_png_file_png", "PNG image"), "*.png *.PNG")],
        )
        if path:
            self.png_path.set(path)

    def convert(self):
        if self._converting:
            return

        err_title = self.tr("module_gds_to_png_err_title", "Error")
        gds = self.gds_path.get().strip()
        png = self.png_path.get().strip()

        if not gds or not os.path.isfile(gds):
            messagebox.showerror(
                err_title,
                self.tr("module_gds_to_png_err_gds", "Please select a valid GDS file."),
                parent=self.frame,
            )
            return

        if not png:
            messagebox.showerror(
                err_title,
                self.tr("module_gds_to_png_err_png", "Please select a PNG output path."),
                parent=self.frame,
            )
            return

        try:
            fields = (
                (float, self.resolution, "err_resolution", "Resolution must be a finite number greater than 0."),
                (int, self.padding, "err_padding", "Padding must be a non-negative integer."),
                (int, self.max_pixels, "err_max_pixels", "Maximum pixels must be a positive integer."),
            )
            values = []
            for parse, field, key, default in fields:
                try:
                    values.append(parse(field.get()))
                except ValueError as error:
                    raise ConversionError(key, default) from error
            resolution, padding, max_pixels = values

            validate_options(resolution, padding, max_pixels)
        except ValueError as exc:
            self._set_status("module_gds_to_png_status_failed", "red")
            detail = self.tr(exc.key, str(exc)) if isinstance(exc, ConversionError) else str(exc)
            messagebox.showerror(err_title, detail, parent=self.frame)
            return

        self._converting = True
        self.btn_convert.state(["disabled"])
        self._set_status("module_gds_to_png_status_converting", "blue")
        self._result_queue = SimpleQueue()

        def worker():
            try:
                result = gds_to_png(
                    gds_path=gds,
                    png_path=png,
                    resolution=resolution,
                    padding=padding,
                    max_pixels=max_pixels,
                )
                self._result_queue.put(("ok", result, png))
            except Exception as exc:
                self._result_queue.put(("err", exc, png))

        threading.Thread(target=worker, daemon=True).start()
        self._poll_after_id = self.frame.after(100, self._poll_result)

    def _poll_result(self):
        self._poll_after_id = None
        if self._destroyed or not self.frame.winfo_exists():
            return

        try:
            status, payload, png_path = self._result_queue.get_nowait()
        except Empty:
            self._poll_after_id = self.frame.after(100, self._poll_result)
            return

        self._converting = False
        self.btn_convert.state(["!disabled"])

        if status == "err":
            self._set_status("module_gds_to_png_status_failed", "red")
            self.shared_state.log(f"[{self.module_name}] Conversion failed: {payload}", level=logging.ERROR)
            messagebox.showerror(
                self.tr("module_gds_to_png_err_title", "Error"),
                self.tr(payload.key, str(payload)) if isinstance(payload, ConversionError) else str(payload),
                parent=self.frame,
            )
            return

        self._set_status("module_gds_to_png_status_done", "green")
        self.shared_state.log(
            f"[{self.module_name}] Exported {png_path} ({payload['width']}x{payload['height']})."
        )
        scaled_note = ""
        if payload["actual_resolution"] < payload["input_resolution"]:
            scaled_note = self.tr(
                "module_gds_to_png_scaled_note",
                "\n\nImage was too large.\nResolution was automatically reduced.",
            )
        body = self.tr(
            "module_gds_to_png_ok_body",
            "PNG Export Successful!\n\nImage Size:\n{width} x {height} pixels\n\n"
            "Layout Width: {layout_width:.3f} µm\nLayout Height: {layout_height:.3f} µm\n\n"
            "Requested Resolution: {input_resolution:.4f} pixels/µm\n"
            "Actual Resolution: {actual_resolution:.4f} pixels/µm{scaled_note}\n\n"
            "Saved to:\n{png_path}",
        ).format(
            width=payload["width"],
            height=payload["height"],
            layout_width=payload["layout_width"],
            layout_height=payload["layout_height"],
            input_resolution=payload["input_resolution"],
            actual_resolution=payload["actual_resolution"],
            scaled_note=scaled_note,
            png_path=png_path,
        )
        messagebox.showinfo(
            self.tr("module_gds_to_png_ok_title", "Success"),
            body,
            parent=self.frame,
        )

    def on_destroy(self):
        self._destroyed = True
        if self._poll_after_id is not None:
            try:
                self.frame.after_cancel(self._poll_after_id)
            except tk.TclError:
                pass
            self._poll_after_id = None
        self.shared_state.log(f"GdsToPngModule '{self.module_name}' destroyed.")
        super().on_destroy()
