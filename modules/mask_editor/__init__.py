"""FlexiTools module for arranging die GDS files on a mask."""

from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import asdict, fields
import json
import logging
from pathlib import Path
from queue import Empty, SimpleQueue
from shutil import copymode
import sys
from tempfile import TemporaryDirectory
from time import monotonic
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

from main import Module

__version__ = "1.0.0"

_MODULE_DIR = str(Path(__file__).resolve().parent)
if _MODULE_DIR not in sys.path:
    sys.path.insert(0, _MODULE_DIR)

_IMPORT_ERROR = None
try:
    import mask_bundle as bundle
    import mask_layout as layout
    import mask_project as project_model
    from mask_worker import run_export_job
except ModuleNotFoundError as exc:
    bundle = None
    layout = None
    project_model = None
    run_export_job = None
    _IMPORT_ERROR = exc


GDS_FILES = [("GDS II", "*.gds *.GDS"), ("所有檔案", "*")]
GRID_LABELS = (
    "中心 X", "中心 Y", "向右一欄 ΔX", "向右一欄 ΔY", "向下一列 ΔX", "向下一列 ΔY",
    "格位寬度", "格位高度", "起始列", "結束列", "起始欄", "結束欄",
)


def skipped_reference_note(result):
    if result.skipped_references:
        return f"\n\n已略過 {result.skipped_references} 筆來源檔內沒有圖形定義的參照。"
    return ""


class LayerGroupsDialog(simpledialog.Dialog):
    def __init__(self, parent, layers, alignment_layers=()):
        self.layers = layers
        self.alignment_layers = alignment_layers
        self.rows = []
        self.result = None
        super().__init__(parent, title="設定光罩分層")

    def body(self, master):
        ttk.Label(master, text="套件固定包含完整光罩。勾選每組分層要包含的 layer/datatype。").pack(
            anchor="w", pady=(4, 9),
        )
        if self.alignment_layers:
            pairs = "、".join(f"{a}/{b}" for a, b in sorted(self.alignment_layers))
            ttk.Label(master, text=f"大型對位標記 {pairs} 已預選加入每組。").pack(anchor="w", pady=(0, 9))
        panel = ttk.Frame(master)
        panel.pack(fill="both", expand=True)
        canvas = tk.Canvas(panel, width=min(800, 230 + 72 * len(self.layers)), height=230,
                           highlightthickness=0)
        vertical = ttk.Scrollbar(panel, orient="vertical", command=canvas.yview)
        horizontal = ttk.Scrollbar(panel, orient="horizontal", command=canvas.xview)
        canvas.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        canvas.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        panel.rowconfigure(0, weight=1)
        panel.columnconfigure(0, weight=1)
        self.table = ttk.Frame(canvas, padding=4)
        canvas.create_window(0, 0, window=self.table, anchor="nw")
        self.table.bind("<Configure>", lambda _: canvas.configure(scrollregion=canvas.bbox("all")))
        ttk.Label(self.table, text="分層檔名").grid(row=0, column=0, sticky="w", padx=5)
        for column, (layer, datatype) in enumerate(self.layers, start=1):
            ttk.Label(self.table, text=f"{layer}/{datatype}", width=8, anchor="center").grid(row=0, column=column)
        for group in bundle.default_groups(self.layers, self.alignment_layers):
            self.add_group(group)
        ttk.Button(master, text="新增分層", command=self.add_group).pack(anchor="w", pady=7)
        return canvas

    def add_group(self, group=None):
        row = max((item[0] for item in self.rows), default=0) + 1
        name = tk.StringVar(self, group.name if group else "")
        selected_layers = group.layers if group is not None else self.alignment_layers
        choices = {pair: tk.BooleanVar(self, pair in selected_layers) for pair in self.layers}
        entry = ttk.Entry(self.table, textvariable=name, width=19)
        entry.grid(row=row, column=0, padx=4, pady=3)
        widgets = [entry]
        for column, pair in enumerate(self.layers, start=1):
            control = ttk.Checkbutton(self.table, variable=choices[pair])
            control.grid(row=row, column=column)
            widgets.append(control)

        def remove():
            self.rows.remove(record)
            for widget in widgets:
                widget.destroy()

        button = ttk.Button(self.table, text="移除", command=remove)
        button.grid(row=row, column=len(self.layers) + 1, padx=4, pady=3)
        widgets.append(button)
        record = row, name, choices
        self.rows.append(record)
        if group is None:
            entry.focus_set()

    def validate(self):
        groups = tuple(
            bundle.MaskGroup(name.get().strip(), frozenset(pair for pair, chosen in choices.items() if chosen.get()))
            for _, name, choices in self.rows
        )
        try:
            bundle.validate_groups(groups, self.layers)
        except ValueError as error:
            messagebox.showerror("分層設定", str(error), parent=self)
            return False
        self.result = groups
        return True


class DiePicker(simpledialog.Dialog):
    def __init__(self, parent, catalog, initial=None):
        self.catalog = catalog
        self.initial = initial
        super().__init__(parent, title="選擇 die")

    def body(self, master):
        self.search = tk.StringVar()
        entry = ttk.Entry(master, textvariable=self.search)
        entry.pack(fill="x", pady=(0, 6))
        panel = ttk.Frame(master)
        panel.pack(fill="both", expand=True)
        self.table = ttk.Treeview(panel, columns=("die", "file"), show="headings",
                                  selectmode="browse", height=12)
        self.table.heading("die", text="Pattern / die")
        self.table.heading("file", text="GDS 檔")
        self.table.column("die", width=130, stretch=False)
        self.table.column("file", width=370)
        scroll = ttk.Scrollbar(panel, orient="vertical", command=self.table.yview)
        self.table.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.table.pack(side="left", fill="both", expand=True)
        self.search.trace_add("write", lambda *_: self.populate())
        self.table.bind("<Double-1>", self.ok)
        self.populate()
        return entry

    def populate(self):
        term = self.search.get().casefold().strip()
        self.table.delete(*self.table.get_children())
        self.keys = {}
        for key, die in sorted(self.catalog.items()):
            if term in f"{die.label} {die.group} {die.path.name}".casefold():
                row = self.table.insert("", "end", values=(die.label, die.path.name))
                self.keys[row] = key
                if key == self.initial:
                    self.table.selection_set(row)
                    self.table.see(row)
        if not self.table.selection() and self.keys:
            self.table.selection_set(next(iter(self.keys)))

    def validate(self):
        selected = self.table.selection()
        if selected:
            self.result = self.keys[selected[0]]
        return bool(selected)


class PoseDialog(simpledialog.Dialog):
    def __init__(self, parent, pose):
        self.pose = pose
        super().__init__(parent, title="放置屬性")

    def body(self, master):
        self.values = []
        for row, (label, value) in enumerate(zip(("X（µm）", "Y（µm）", "角度（度，逆時針）"),
                                                    (self.pose.x, self.pose.y, self.pose.degrees))):
            ttk.Label(master, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=3)
            entry = ttk.Entry(master, width=18)
            entry.grid(row=row, column=1, sticky="ew")
            entry.insert(0, f"{value:.12g}")
            self.values.append(entry)
        return self.values[0]

    def validate(self):
        try:
            self.result = layout.Pose(*(float(field.get()) for field in self.values))
        except ValueError:
            messagebox.showerror("放置屬性", "請輸入有效的 X、Y 和角度數值。", parent=self)
            return False
        return True


class MaskEditorModule(Module):
    def __init__(self, master, shared_state, module_name="mask_editor", gui_manager=None):
        self._destroyed = False
        self._poll_after_id = None
        self.executor = None
        self.missing_label = None
        self._ui_initialized = False

        super().__init__(master, shared_state, module_name, gui_manager)

        self.root = self.frame
        self.toplevel = self.frame.winfo_toplevel()

        if _IMPORT_ERROR is not None:
            self.shared_state.log(
                f"MaskEditorModule missing dependency: {_IMPORT_ERROR}",
                level=logging.ERROR,
            )
            self._build_missing_dependency_ui()
            self.update_language()
            return

        grid = layout.Grid()
        self.regions = [project_model.Region("主區", grid, set(grid.slots()))]
        self.free = {}
        self.resolution = project_model.resolve(self.regions, self.free, {})
        self.attach_region(0)
        self.bounds_cache = {}
        self.assigned = {}
        self.selection = set()
        self.history = []
        self.catalog = {}
        self.catalog_path = None
        self.mask_path = None
        self.mask_top = None
        self.mask_polygons = []
        self.mask_bounds = None
        self.project = None
        self.controls = None
        self.drag = None
        self.pan_start = None
        self.zoom = [1.0, 1.0]
        self.pan = [(0.0, 0.0), (0.0, 0.0)]
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.export_events = SimpleQueue()
        self.export_started = None
        self.export_stage = tk.StringVar(master=self.frame)
        self.export_elapsed = tk.StringVar(master=self.frame)

        self.mask_display = tk.StringVar(master=self.frame, value=self.tr("module_mask_editor_no_mask", "尚未選擇底圖"))
        self.catalog_display = tk.StringVar(master=self.frame, value=self.tr("module_mask_editor_no_catalog", "尚未選擇 die 資料夾"))
        self.street_layers = tk.StringVar(master=self.frame, value="1/100")
        self.boundary_layers = ""
        self.align_origin = tk.BooleanVar(master=self.frame)
        self.export_report = ""
        self.status = tk.StringVar(master=self.frame, value=self.tr("module_mask_editor_status_initial", "先載入空光罩和 die 資料夾，再確認格位。"))
        self.pitch_display = tk.StringVar(master=self.frame)
        self.selected_display = tk.StringVar(master=self.frame)
        self.position = tk.StringVar(master=self.frame)
        self.vars = {field.name: tk.StringVar(master=self.frame) for field in fields(self.grid)}

        self.create_ui()
        self.show_grid_values()
        directory = Path(__file__).resolve().parent
        for name in ("alignmet_mark外移", "alignmentmark_舊holder"):
            if (directory / name).is_dir():
                self.action(self.load_catalog, directory / name)
                break
        self.refresh()
        self.update_language()
        self.shared_state.log(f"MaskEditorModule '{self.module_name}' initialized.")

    def _build_missing_dependency_ui(self):
        container = ttk.Frame(self.frame, padding=20)
        container.pack(fill=tk.BOTH, expand=True)
        self.missing_label = ttk.Label(container, text="", justify="center", wraplength=420)
        self.missing_label.pack(expand=True)

    def create_ui(self):
        outer = ttk.Frame(self.frame, padding=8)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(4, weight=1)

        files = ttk.Frame(outer)
        files.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        files.columnconfigure(1, weight=1)
        self.btn_open_mask = ttk.Button(files, command=self.choose_mask)
        self.btn_open_mask.grid(row=0, column=0, sticky="ew", pady=2)
        ttk.Label(files, textvariable=self.mask_display).grid(row=0, column=1, sticky="w", padx=8)

        self.btn_choose_catalog = ttk.Button(files, command=self.choose_catalog)
        self.btn_choose_catalog.grid(row=1, column=0, sticky="ew", pady=2)
        ttk.Label(files, textvariable=self.catalog_display).grid(row=1, column=1, sticky="w", padx=8)

        project_actions = ttk.Frame(files)
        project_actions.grid(row=0, column=2, rowspan=2, sticky="ne")
        self.btn_open_project = ttk.Button(project_actions, command=self.open_project)
        self.btn_open_project.pack(side="left", padx=2)
        self.btn_save_project = ttk.Button(project_actions, command=self.save_project)
        self.btn_save_project.pack(side="left", padx=2)
        self.export_button = ttk.Button(project_actions, command=self.begin_export)
        self.export_button.pack(side="left", padx=2)
        self.bundle_button = ttk.Button(project_actions, command=self.begin_bundle)
        self.bundle_button.pack(side="left", padx=2)
        self.copy_layers_button = ttk.Button(project_actions, command=self.copy_layers)
        self.copy_layers_button.state(["disabled"])
        self.copy_layers_button.pack(side="left", padx=2)

        self.settings_frame = ttk.LabelFrame(outer, padding=6)
        self.settings_frame.grid(row=1, column=0, sticky="ew", pady=(0, 5))
        for index, (name, label) in enumerate(zip(self.vars, GRID_LABELS)):
            row, col = divmod(index, 6)
            self.settings_frame.columnconfigure(2 * col + 1, weight=1)
            ttk.Label(self.settings_frame, text=label).grid(row=row, column=2 * col, sticky="e", padx=(5, 3), pady=2)
            ttk.Entry(self.settings_frame, textvariable=self.vars[name], width=9).grid(
                row=row, column=2 * col + 1, sticky="ew", pady=2,
            )
        grid_actions = ttk.Frame(self.settings_frame)
        grid_actions.grid(row=2, column=0, columnspan=12, sticky="ew", pady=(4, 0))
        self.btn_generate_grid = ttk.Button(grid_actions, command=lambda: self.action(self.generate_grid))
        self.btn_generate_grid.pack(side="left", padx=(0, 4))
        self.btn_detect_slots = ttk.Button(grid_actions, command=lambda: self.action(self.detect_slots))
        self.btn_detect_slots.pack(side="left", padx=(0, 4))
        self.btn_calibrate = ttk.Button(grid_actions, command=self.start_calibration)
        self.btn_calibrate.pack(side="left", padx=(0, 4))
        self.btn_reset_view = ttk.Button(grid_actions, command=self.reset_view)
        self.btn_reset_view.pack(side="left", padx=(0, 4))
        ttk.Label(grid_actions, textvariable=self.pitch_display).pack(side="left", padx=4)

        editing = ttk.Frame(outer)
        editing.grid(row=2, column=0, sticky="ew", pady=3)
        self.btn_clear_pattern = ttk.Button(editing, command=lambda: self.apply_pattern(None))
        self.btn_clear_pattern.pack(side="left", padx=(0, 4))
        self.btn_disable_slot = ttk.Button(editing, command=lambda: self.enable_selected(False))
        self.btn_disable_slot.pack(side="left", padx=(0, 4))
        self.btn_enable_slot = ttk.Button(editing, command=lambda: self.enable_selected(True))
        self.btn_enable_slot.pack(side="left", padx=(0, 4))
        self.btn_undo = ttk.Button(editing, command=self.undo)
        self.btn_undo.pack(side="left", padx=(0, 4))
        ttk.Label(editing, textvariable=self.selected_display).pack(side="left", padx=5)
        self.lbl_hint_select = ttk.Label(editing)
        self.lbl_hint_select.pack(side="right")

        options = ttk.Frame(outer)
        options.grid(row=3, column=0, sticky="ew", pady=(2, 5))
        self.lbl_street_layers = ttk.Label(options)
        self.lbl_street_layers.pack(side="left")
        ttk.Entry(options, width=14, textvariable=self.street_layers).pack(side="left", padx=4)
        self.chk_align_origin = ttk.Checkbutton(
            options,
            variable=self.align_origin,
            command=lambda: self.redraw(self.tabs.index("current")),
        )
        self.chk_align_origin.pack(side="left", padx=6)
        self.btn_advanced = ttk.Menubutton(options)
        self.btn_advanced.pack(side="right")
        menu = tk.Menu(self.btn_advanced, tearoff=False)
        self.btn_advanced.configure(menu=menu)
        for text, command in (
            ("指定 die／重複放置…", self.pin_dies),
            ("改回自動分配", self.unpin_dies),
            ("放置屬性…", self.edit_slot_pose),
            ("恢復格位座標", self.reset_slot_poses),
            ("新增自由放置…", self.add_free),
            ("編輯或刪除自由放置…", self.manage_free),
            ("新增區域…", self.add_region),
            ("區域重新命名…", self.rename_region),
            ("刪除目前區域", self.delete_region),
            ("設定有效邊界圖層…", self.edit_boundary_layers),
        ):
            menu.add_command(label=text, command=lambda fn=command: self.action(fn))
        self.region_list = ttk.Combobox(options, state="readonly", width=15)
        self.region_list.bind("<<ComboboxSelected>>", lambda _: self.action(self.change_region))

        main_area = ttk.Frame(outer)
        main_area.grid(row=4, column=0, sticky="nsew")
        main_area.columnconfigure(1, weight=1)
        main_area.rowconfigure(0, weight=1)
        side = ttk.Frame(main_area, padding=(0, 4, 8, 0))
        side.grid(row=0, column=0, sticky="nsew")
        side.columnconfigure(0, weight=1)
        side.rowconfigure(1, weight=1)
        self.lbl_assign_pattern = ttk.Label(side)
        self.lbl_assign_pattern.grid(row=0, column=0, sticky="w", columnspan=2)
        self.pattern_canvas = tk.Canvas(side, width=224, height=180, highlightthickness=0)
        scrollbar = ttk.Scrollbar(side, orient="vertical", command=self.pattern_canvas.yview)
        self.pattern_canvas.configure(yscrollcommand=scrollbar.set)
        self.pattern_canvas.grid(row=1, column=0, sticky="nsew")
        scrollbar.grid(row=1, column=1, sticky="ns")
        self.pattern_panel = ttk.Frame(self.pattern_canvas)
        window = self.pattern_canvas.create_window(0, 0, anchor="nw", window=self.pattern_panel)
        self.pattern_panel.bind("<Configure>", self.update_pattern_scroll_region)
        self.pattern_canvas.bind("<Configure>", lambda event: self.pattern_canvas.itemconfigure(
            window, width=event.width,
        ))
        self.bind_pattern_scroll(self.pattern_canvas)
        self.bind_pattern_scroll(self.pattern_panel)
        self.pattern_buttons = {}
        ttk.Label(side, textvariable=self.position, justify="left", wraplength=216).grid(
            row=2, column=0, sticky="w", pady=8, columnspan=2,
        )

        self.tabs = ttk.Notebook(main_area)
        self.tabs.grid(row=0, column=1, sticky="nsew")
        self.canvases = []
        for index in range(2):
            canvas = tk.Canvas(self.tabs, bg="#fafbfc", highlightthickness=0)
            self.tabs.add(canvas, text="")
            self.canvases.append(canvas)
            canvas.bind("<Configure>", lambda event, tab=index: self.redraw(tab))
            canvas.bind("<ButtonPress-1>", lambda event, tab=index: self.press(event, tab))
            canvas.bind("<B1-Motion>", lambda event, tab=index: self.drag_to(event, tab))
            canvas.bind("<ButtonRelease-1>", lambda event, tab=index: self.release(event, tab))
            canvas.bind("<Button-3>", lambda event, tab=index: self.action(self.context_menu, event, tab))
            canvas.bind("<ButtonPress-2>", lambda event, tab=index: self.start_pan(event, tab))
            canvas.bind("<B2-Motion>", lambda event, tab=index: self.pan_to(event, tab))
            canvas.bind("<ButtonRelease-2>", lambda event: setattr(self, "pan_start", None))
            canvas.bind("<Escape>", self.escape)
            for binding in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                canvas.bind(binding, lambda event, tab=index: self.scroll(event, tab))
        self.tabs.bind("<<NotebookTabChanged>>", lambda _: self.redraw(self.tabs.index("current")))

        self.export_progress = ttk.LabelFrame(outer, padding=(8, 5))
        self.export_progress.grid(row=5, column=0, sticky="ew", pady=(5, 0))
        self.export_progress.columnconfigure(0, weight=1)
        ttk.Label(self.export_progress, textvariable=self.export_stage).grid(row=0, column=0, sticky="w")
        ttk.Label(self.export_progress, textvariable=self.export_elapsed).grid(row=0, column=1, sticky="e", padx=(12, 0))
        self.export_bar = ttk.Progressbar(self.export_progress, mode="determinate")
        self.export_bar.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(5, 0))
        self.export_progress.grid_remove()
        ttk.Label(outer, textvariable=self.status, padding=(2, 5)).grid(row=6, column=0, sticky="ew")

        for widget in (self.frame, self.tabs, self.pattern_canvas):
            widget.bind("<Escape>", self.escape)

        self._ui_initialized = True

    def update_language(self):
        super().update_language()

        if getattr(self, "missing_label", None) is not None:
            self.missing_label.config(
                text=self.tr(
                    "module_mask_editor_missing_dep",
                    "找不到相依套件 gdstk，無法啟用 GDS 光罩排版模組。\n\n"
                    "請使用已安裝 gdstk 的 Python / Conda 環境啟動 FlexiTools，或執行：\n"
                    "pip install gdstk pillow",
                )
            )
            return

        if not getattr(self, "_ui_initialized", False):
            return

        self.btn_open_mask.config(text=self.tr("module_mask_editor_btn_open_mask", "開啟空光罩 GDS"))
        self.btn_choose_catalog.config(text=self.tr("module_mask_editor_btn_choose_catalog", "選擇 die 資料夾"))
        self.btn_open_project.config(text=self.tr("module_mask_editor_btn_open_project", "開啟專案"))
        self.btn_save_project.config(text=self.tr("module_mask_editor_btn_save_project", "儲存專案"))
        self.export_button.config(text=self.tr("module_mask_editor_btn_export_gds", "匯出 GDS"))
        self.bundle_button.config(text=self.tr("module_mask_editor_btn_export_bundle", "匯出光罩套件"))
        self.copy_layers_button.config(text=self.tr("module_mask_editor_btn_copy_layers", "複製匯出圖層"))
        self.settings_frame.config(text=self.tr("module_mask_editor_grp_grid", "格位設定（µm）"))
        self.btn_generate_grid.config(text=self.tr("module_mask_editor_btn_generate_grid", "生成格位表"))
        self.btn_detect_slots.config(text=self.tr("module_mask_editor_btn_detect_slots", "由光罩開口建議格位"))
        self.btn_calibrate.config(text=self.tr("module_mask_editor_btn_calibrate", "三點校正"))
        self.btn_reset_view.config(text=self.tr("module_mask_editor_btn_reset_view", "檢視重置"))
        self.btn_clear_pattern.config(text=self.tr("module_mask_editor_btn_clear_pattern", "清除 Pattern"))
        self.btn_disable_slot.config(text=self.tr("module_mask_editor_btn_disable_slot", "停用格位"))
        self.btn_enable_slot.config(text=self.tr("module_mask_editor_btn_enable_slot", "啟用格位"))
        self.btn_undo.config(text=self.tr("module_mask_editor_btn_undo", "復原"))
        self.lbl_hint_select.config(text=self.tr("module_mask_editor_hint_select", "點選或拖曳框選，Ctrl 加選，中鍵拖曳與滾輪縮放"))
        self.lbl_street_layers.config(text=self.tr("module_mask_editor_lbl_street_layers", "切割道 layer/datatype"))
        self.chk_align_origin.config(text=self.tr("module_mask_editor_chk_align_origin", "以 die 原點對齊"))
        self.btn_advanced.config(text=self.tr("module_mask_editor_btn_advanced", "進階放置"))
        self.lbl_assign_pattern.config(text=self.tr("module_mask_editor_lbl_assign_pattern", "指派 Pattern"))
        self.tabs.tab(0, text=self.tr("module_mask_editor_tab_grid", "格位表"))
        self.tabs.tab(1, text=self.tr("module_mask_editor_tab_preview", "光罩預覽"))
        self.export_progress.config(text=self.tr("module_mask_editor_grp_progress", "匯出進度"))

        if self.mask_path is None:
            self.mask_display.set(self.tr("module_mask_editor_no_mask", "尚未選擇底圖"))
        if self.catalog_path is None:
            self.catalog_display.set(self.tr("module_mask_editor_no_catalog", "尚未選擇 die 資料夾"))

    def _schedule_poll(self, delay_ms, callback, *args):
        if self._poll_after_id is not None:
            try:
                self.frame.after_cancel(self._poll_after_id)
            except tk.TclError:
                pass
            self._poll_after_id = None
        if not self._destroyed and self.frame.winfo_exists():
            self._poll_after_id = self.frame.after(delay_ms, self._run_poll, callback, args)

    def _run_poll(self, callback, args):
        self._poll_after_id = None
        if self._destroyed or not self.frame.winfo_exists():
            return
        callback(*args)

    def action(self, function, *args):
        try:
            return function(*args)
        except (OSError, RuntimeError, ValueError, TypeError, KeyError) as error:
            messagebox.showerror("GDS 光罩排版", str(error), parent=self.root)
            return None

    def choose_mask(self):
        path = filedialog.askopenfilename(parent=self.root, filetypes=GDS_FILES)
        if path:
            self.action(self.load_mask, Path(path))

    def read_mask(self, path, top_name=None):
        library = layout.read_layout(path)
        tops = library.top_level()
        if top_name is None and len(tops) > 1:
            top_name = simpledialog.askstring(
                "選擇頂層 cell", "輸入其中一個頂層 cell 名稱\n" + "、".join(c.name for c in tops),
                parent=self.root,
            )
            if top_name is None:
                return None
        top = layout.select_top(library, top_name)
        return path.resolve(), top, top.get_polygons(), top.bounding_box()

    def set_mask(self, values):
        self.mask_path, self.mask_top, self.mask_polygons, self.mask_bounds = values
        self.mask_display.set(f"{self.mask_path.name}  [{self.mask_top.name}]")

    def load_mask(self, path):
        values = self.read_mask(path)
        if values is not None:
            self.set_mask(values)
            self.reset_view()
            self.status.set("已載入底圖。請確認格點設定和有效格位，再指派 Pattern。")
            self.shared_state.log(f"[{self.module_name}] Loaded mask: {self.mask_path}")

    def choose_catalog(self):
        path = filedialog.askdirectory(parent=self.root)
        if path:
            self.action(self.load_catalog, Path(path))

    def load_catalog(self, path):
        catalog = layout.scan_catalog(path)
        self.catalog_path = path.resolve()
        self.catalog = catalog
        self.bounds_cache.clear()
        self.catalog_display.set(f"{path.name}  ·  {len(catalog)} 份 die")
        self.refresh()
        self.shared_state.log(f"[{self.module_name}] Loaded catalog: {self.catalog_path} ({len(catalog)} dies)")

    def show_grid_values(self):
        for name, value in asdict(self.grid).items():
            self.vars[name].set(str(value))
        cut = self.grid.cuts
        px, py = self.grid.pitch
        tail = f"  ·  道寬 {cut[0]:g} × {cut[1]:g}" if cut else ""
        self.pitch_display.set(f"Pitch {px:g} × {py:g} µm{tail}")

    def read_grid_values(self):
        values = list(self.vars.values())
        return layout.Grid(*(float(entry.get()) for entry in values[:8]),
                           *(int(entry.get()) for entry in values[8:]))

    def remember(self):
        self.history.append((deepcopy(self.regions), self.free.copy(), self.region_index, self.boundary_layers))

    def undo(self):
        if not self.history:
            return
        self.regions, self.free, index, self.boundary_layers = self.history.pop()
        if index != self.region_index:
            self.selection.clear()
        self.attach_region(index)
        self.selection.intersection_update(self.slots)
        self.sync_region_selector()
        self.show_grid_values()
        self.refresh()
        self.status.set("已復原上一個格位或 Pattern 操作。")

    def attach_region(self, index):
        self.region_index = index
        self.region = self.regions[index]
        self.grid = self.region.grid
        self.slots = set(self.grid.slots())
        self.enabled = self.region.enabled
        self.patterns = self.region.patterns

    def sync_region_selector(self):
        self.region_list.configure(values=[region.name for region in self.regions])
        self.region_list.current(self.region_index)
        if len(self.regions) > 1:
            if not self.region_list.winfo_manager():
                self.region_list.pack(side="right", padx=6)
        else:
            self.region_list.pack_forget()

    def require_applied_grid(self):
        if self.read_grid_values() != self.grid:
            raise ValueError("格位欄位有未套用的修改。請先按「生成格位表」。")

    def show_region(self, index):
        self.attach_region(index)
        self.selection.clear()
        self.controls = None
        self.sync_region_selector()
        self.show_grid_values()
        self.refresh()
        self.reset_view()

    def change_region(self):
        index = self.region_list.current()
        try:
            self.require_applied_grid()
        except ValueError:
            self.region_list.current(self.region_index)
            raise
        self.show_region(index)

    def region_name(self, title, initial, *, excluding=None):
        name = simpledialog.askstring(title, "區域名稱", initialvalue=initial, parent=self.root)
        if name is None:
            return None
        name = name.strip()
        if not name or any(region is not excluding and region.name == name for region in self.regions):
            raise ValueError("請使用非空白且未使用的區域名稱。")
        return name

    def add_region(self):
        self.require_applied_grid()
        index = 2
        names = {region.name for region in self.regions}
        while f"區域 {index}" in names:
            index += 1
        name = self.region_name("新增區域", f"區域 {index}")
        if name is not None:
            self.remember()
            self.regions.append(project_model.Region(name, self.grid, self.slots.copy()))
            self.show_region(len(self.regions) - 1)
            self.status.set(f"已新增「{name}」。可調整本區格點後生成格位表。")

    def rename_region(self):
        self.require_applied_grid()
        name = self.region_name("區域重新命名", self.region.name, excluding=self.region)
        if name is not None and name != self.region.name:
            self.remember()
            self.region.name = name
            self.sync_region_selector()
            self.refresh()

    def delete_region(self):
        self.require_applied_grid()
        if len(self.regions) == 1:
            raise ValueError("專案至少需要一個區域。")
        self.remember()
        self.regions.pop(self.region_index)
        self.show_region(min(self.region_index, len(self.regions) - 1))
        self.status.set("已刪除區域。可用「復原」取回格位與指派。")

    def set_grid(self, grid, enabled=None):
        self.remember()
        slots = set(grid.slots())
        if enabled is None:
            enabled = (self.enabled | (slots - self.slots)) & slots
        self.region.grid, self.region.enabled = grid, enabled
        for slot in self.patterns.keys() - enabled:
            self.region.remove(slot)
        self.attach_region(self.region_index)
        self.selection.intersection_update(slots)
        self.show_grid_values()
        self.reset_view()
        self.refresh()

    def generate_grid(self):
        grid = self.read_grid_values()
        self.set_grid(grid)
        self.status.set(f"已生成 {len(self.slots)} 個格位。")

    def detect_slots(self):
        if self.mask_top is None:
            raise ValueError("請先載入空光罩。")
        grid = self.read_grid_values()
        layers = layout.parse_layers(self.street_layers.get())
        suggested = layout.suggest_slots(grid, layout.polygons_on(self.mask_top, layers))
        if not suggested:
            raise ValueError("未找到以切割道包圍的開口。可確認圖層與格點，或手動啟用格位。")
        removed = self.patterns.keys() - suggested
        if removed and not messagebox.askyesno(
            "確認格位", f"採用建議會清除 {len(removed)} 個格位的 Pattern。繼續？", parent=self.root,
        ):
            return
        self.set_grid(grid, suggested)
        self.status.set(f"已啟用 {len(suggested)} 個疑似 die 開口，請在預覽核對。")

    def start_calibration(self):
        if self.mask_top is None:
            messagebox.showinfo("三點校正", "請先載入空光罩。", parent=self.root)
            return
        self.controls = []
        self.tabs.select(1)
        self.status.set("在預覽點選第一個已知的 die 中心，再輸入其列、欄編號。Esc 取消。")

    def calibration_point(self, point):
        text = simpledialog.askstring(
            "三點校正", f"第 {len(self.controls) + 1} 點\n輸入列、欄，例如 0,0。", parent=self.root,
        )
        if text is None:
            return
        row, col = (int(value) for value in text.split(","))
        self.controls.append((row, col, point))
        if len(self.controls) == 3:
            controls, self.controls = self.controls, None
            self.set_grid(layout.calibrate(self.read_grid_values(), controls))
            self.status.set("三點校正完成，請核對光罩預覽中的格位。")
        else:
            self.status.set(f"請點選第 {len(self.controls) + 1} 個已知的 die 中心。Esc 取消。")

    def escape(self, _event):
        if self.controls is not None:
            self.controls = None
            self.status.set("已取消三點校正。")
        else:
            self.selection.clear()
            self.refresh()

    def apply_pattern(self, pattern):
        targets = self.selection & self.enabled
        if not targets:
            self.status.set("請先選擇至少一個已啟用格位。")
            return
        self.remember()
        for slot in targets:
            if pattern is None:
                self.region.remove(slot)
            else:
                self.patterns[slot] = pattern
                self.region.fixed.pop(slot, None)
        self.refresh()
        self.status.set(f"已更新 {len(targets)} 格。編號依順序重新分配。")

    def enable_selected(self, enable):
        if not self.selection:
            return
        self.remember()
        if enable:
            self.enabled.update(self.selection)
        else:
            self.enabled.difference_update(self.selection)
            for slot in self.selection:
                self.region.remove(slot)
        self.refresh()
        self.status.set(f"可排版格位：{len(self.enabled)}。")

    def pin_dies(self):
        targets = self.selection & self.enabled
        if not targets:
            raise ValueError("請先選擇要放置 die 的格位。")
        if not self.catalog:
            raise ValueError("請先選擇 die 資料夾。")
        current = self.assigned.get(min(targets))
        initial = (current.pattern, current.number) if current else None
        key = DiePicker(self.root, self.catalog, initial).result
        if key is not None:
            self.remember()
            pattern, number = key
            for slot in targets:
                self.patterns[slot] = pattern
                self.region.fixed[slot] = number
            self.refresh()
            self.status.set(f"已固定 {len(targets)} 個格位使用 {self.catalog[key].label}。")

    def unpin_dies(self):
        targets = self.selection & self.region.fixed.keys()
        if targets:
            self.remember()
            for slot in targets:
                del self.region.fixed[slot]
            self.refresh()
            self.status.set(f"已改為自動分配 {len(targets)} 格。")

    def edit_slot_pose(self):
        if len(self.selection) != 1:
            raise ValueError("請選擇一個已指派 die 的格位。")
        slot, = self.selection
        if slot not in self.patterns:
            raise ValueError("請先指派這個格位的 die。")
        pose = self.region.poses.get(slot) or self.grid.pose(slot)
        updated = PoseDialog(self.root, pose).result
        if updated is not None and updated != pose:
            self.remember()
            self.region.poses[slot] = updated
            self.refresh()
            self.status.set(f"已調整 {self.region.name} {slot} 的放置位置。")

    def reset_slot_poses(self):
        targets = self.selection & self.region.poses.keys()
        if targets:
            self.remember()
            for slot in targets:
                del self.region.poses[slot]
            self.refresh()
            self.status.set(f"已恢復 {len(targets)} 格的區域座標與角度。")

    def add_free(self, point=None):
        if not self.catalog:
            raise ValueError("請先選擇 die 資料夾。")
        key = DiePicker(self.root, self.catalog).result
        if key is None:
            return
        pose = PoseDialog(self.root, layout.Pose(*(point or (self.grid.x, self.grid.y)), 0)).result
        if pose is not None:
            self.remember()
            number = max(self.free, default=0) + 1
            self.free[number] = project_model.FreeDie(*key, pose)
            self.refresh()
            self.tabs.select(1)
            self.status.set(f"已新增自由 {number}。")

    def edit_free(self, number):
        item = self.free[number]
        pose = PoseDialog(self.root, item.pose).result
        if pose is not None and pose != item.pose:
            self.remember()
            self.free[number] = project_model.FreeDie(*item.key, pose)
            self.refresh()
            self.status.set(f"已調整自由 {number}。")

    def delete_free(self, number):
        self.remember()
        del self.free[number]
        self.refresh()
        self.status.set(f"已刪除自由 {number}。")

    def manage_free(self):
        if not self.free:
            raise ValueError("目前沒有自由放置的 die。")
        available = "、".join(map(str, sorted(self.free)))
        number = simpledialog.askinteger("自由放置", f"輸入自由放置編號。現有編號 {available}",
                                         minvalue=1, parent=self.root)
        if number is None:
            return
        if number not in self.free:
            raise ValueError("找不到這個自由放置編號。")
        menu = tk.Menu(self.root, tearoff=False)
        menu.add_command(label=f"編輯自由 {number} 座標…", command=lambda: self.action(self.edit_free, number))
        menu.add_command(label=f"刪除自由 {number}", command=lambda: self.delete_free(number))
        self.popup_menu(menu, self.root.winfo_pointerx(), self.root.winfo_pointery())

    def edit_boundary_layers(self):
        value = simpledialog.askstring("有效邊界圖層", "輸入包住可用區域的填滿圖形圖層，例如 5/0。留空可清除。",
                                       initialvalue=self.boundary_layers, parent=self.root)
        if value is not None and value != self.boundary_layers:
            layout.parse_layers(value)
            self.remember()
            self.boundary_layers = value
            self.status.set(f"有效邊界圖層 {value}" if value else "已移除有效邊界圖層設定。")

    def placement_outline(self, item):
        if item.die is None:
            return None
        path = item.die.path
        if path not in self.bounds_cache:
            try:
                self.bounds_cache[path] = layout.select_top(layout.read_layout(path)).bounding_box()
            except (OSError, ValueError):
                self.bounds_cache[path] = None
        bounds = self.bounds_cache[path]
        return item.outline(bounds, self.align_origin.get()) if bounds is not None else None

    @staticmethod
    def popup_menu(menu, x, y):
        try:
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()

    def context_menu(self, event, tab):
        if self.controls is not None:
            return
        point = self.world((event.x, event.y), self.transform(tab))
        menu = tk.Menu(self.root, tearoff=False)
        if tab == 1:
            for number, item in reversed(list(self.resolution.free.items())):
                outline = self.placement_outline(item)
                if outline and layout.gdstk.inside([point], [layout.gdstk.Polygon(outline)])[0]:
                    menu.add_command(label=f"編輯自由 {number} 座標…",
                                     command=lambda n=number: self.action(self.edit_free, n))
                    menu.add_command(label=f"刪除自由 {number}", command=lambda n=number: self.delete_free(n))
                    self.popup_menu(menu, event.x_root, event.y_root)
                    return
            slot = self.grid.slot_at(point)
        else:
            slot = int((.5 - point[1]) // 1), int((point[0] + .5) // 1)
        if slot in self.slots:
            if slot not in self.selection:
                self.selection = {slot}
                self.refresh()
            menu.add_command(label="指定 die／重複放置…", command=lambda: self.action(self.pin_dies))
            menu.add_command(label="改回自動分配", command=self.unpin_dies)
            menu.add_command(label="放置屬性…", command=lambda: self.action(self.edit_slot_pose))
            menu.add_command(label="恢復格位座標", command=self.reset_slot_poses)
        if tab == 1:
            menu.add_command(label="在此新增自由放置…", command=lambda: self.action(self.add_free, point))
        if menu.index("end") is not None:
            self.popup_menu(menu, event.x_root, event.y_root)

    def refresh(self):
        self.resolution = project_model.resolve(self.regions, self.free, self.catalog)
        self.assigned = self.resolution.assigned[self.region.name]
        self.refresh_pattern_buttons()
        self.selected_display.set(f"選取 {len(self.selection)} 格｜有效 {len(self.enabled)}｜指派 {len(self.patterns)}")
        if len(self.selection) == 1:
            slot, = self.selection
            pose = self.region.poses.get(slot) or self.grid.pose(slot)
            die = self.assigned.get(slot)
            note = die.path.name if die else ""
            if slot in self.region.fixed:
                pattern, number = self.patterns[slot], self.region.fixed[slot]
                note = f"已固定 P{pattern} / D{number:02d}\n{note}"
            if slot in self.region.poses:
                note = f"角度 {pose.degrees:g}°\n{note}"
            self.position.set(f"列 {slot[0]}，欄 {slot[1]}\nX {pose.x:g} µm\nY {pose.y:g} µm\n{note}")
        else:
            self.position.set("")
        self.redraw(self.tabs.index("current"))

    def update_pattern_scroll_region(self, _event=None):
        self.pattern_canvas.configure(scrollregion=self.pattern_canvas.bbox("all"))

    def bind_pattern_scroll(self, widget):
        for binding in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            widget.bind(binding, self.scroll_patterns)

    def scroll_patterns(self, event):
        if event.num in (4, 5):
            direction = -1 if event.num == 4 else 1
        else:
            direction = -1 if event.delta > 0 else 1
        self.pattern_canvas.yview_scroll(direction, "units")
        return "break"

    def refresh_pattern_buttons(self):
        inventory = Counter(die.pattern for die in self.catalog.values())
        names = {die.pattern: die.group for die in self.catalog.values()}
        assigned = Counter(pattern for region in self.regions for pattern in region.patterns.values())
        assigned.update(item.pattern for item in self.free.values())
        shortages = {pattern for region in self.regions for slot, pattern in region.patterns.items()
                     if self.resolution.assigned[region.name][slot] is None}
        shortages.update(item.pattern for number, item in self.free.items()
                         if self.resolution.free[number].die is None)
        pattern_ids = sorted(inventory.keys() | assigned.keys())
        if list(self.pattern_buttons) != pattern_ids:
            for button in self.pattern_buttons.values():
                button.destroy()
            self.pattern_buttons.clear()
            for pattern in pattern_ids:
                color = bundle.pattern_color(pattern)
                foreground = bundle.pattern_text_color(color)
                button = tk.Button(self.pattern_panel, bg=color, fg=foreground,
                                   activebackground=color, activeforeground=foreground,
                                   disabledforeground=foreground, anchor="w",
                                   justify="left", wraplength=200, padx=5,
                                   command=lambda selected=pattern: self.apply_pattern(selected))
                button.pack(fill="x", pady=(0, 3))
                self.bind_pattern_scroll(button)
                self.pattern_buttons[pattern] = button
        for pattern, button in self.pattern_buttons.items():
            group = names.get(pattern, "")
            count = f"{assigned[pattern]}/{inventory[pattern]}"
            if pattern in shortages:
                count += "  缺額"
            button.configure(text=f"P{pattern}  ·  {count}\n{group or '缺少來源 die'}",
                             state="normal" if inventory[pattern] else "disabled")

    def reset_view(self):
        self.zoom[:] = [1.0, 1.0]
        self.pan[:] = [(0.0, 0.0), (0.0, 0.0)]
        self.redraw(self.tabs.index("current"))

    def transform(self, tab):
        canvas = self.canvases[tab]
        if tab == 0:
            left, right = self.grid.first_col - .5, self.grid.last_col + .5
            bottom, top = -self.grid.last_row - .5, -self.grid.first_row + .5
        else:
            points = []
            for region in self.regions:
                grid = region.grid
                for row in (grid.first_row, grid.last_row):
                    for col in (grid.first_col, grid.last_col):
                        points.extend(grid.corners((row, col)))
            for item in (*self.resolution.by_slot.values(), *self.resolution.free.values()):
                if item.customized or item.grid is None:
                    points.extend(self.placement_outline(item) or [(item.pose.x, item.pose.y)])
            if self.mask_bounds:
                points.extend(self.mask_bounds)
            xs, ys = zip(*points)
            left, right, bottom, top = min(xs), max(xs), min(ys), max(ys)
        width, height = canvas.winfo_width(), canvas.winfo_height()
        scale = self.zoom[tab] * min(max(1, width - 65) / (right - left),
                                     max(1, height - 55) / (top - bottom))
        dx, dy = self.pan[tab]
        return scale, (width - scale * (left + right)) / 2 + dx, (height + scale * (bottom + top)) / 2 + dy

    @staticmethod
    def screen(point, transform):
        scale, x, y = transform
        return x + point[0] * scale, y - point[1] * scale

    @staticmethod
    def world(point, transform):
        scale, x, y = transform
        return (point[0] - x) / scale, (y - point[1]) / scale

    def redraw(self, tab):
        canvas = self.canvases[tab]
        canvas.delete("all")
        if canvas.winfo_width() < 3 or canvas.winfo_height() < 3:
            return
        transform = self.transform(tab)
        scale = transform[0]
        if tab == 1:
            for poly in self.mask_polygons:
                points = [coordinate for point in poly.points for coordinate in self.screen(point, transform)]
                canvas.create_polygon(points, fill="#697a8b", outline="")
        regions = [r for r in self.regions if r is not self.region] + [self.region] if tab else [self.region]
        moved = []
        for region in regions:
            grid = region.grid
            assigned = self.resolution.assigned[region.name]
            for row, col in grid.slots():
                slot = row, col
                if tab and len(regions) > 1 and slot not in region.enabled:
                    continue
                pattern = region.patterns.get(slot)
                die = assigned.get(slot)
                selected = region is self.region and slot in self.selection
                moved_slot = tab and slot in region.poses
                if moved_slot:
                    moved.append((self.resolution.by_slot[region.name, slot], selected))
                fill = ("" if tab else "white") if slot in region.enabled else "#e5e9ed"
                if pattern is not None and not moved_slot:
                    fill = bundle.pattern_color(pattern) if die else "#f8b9b5"
                text_color = bundle.pattern_text_color(fill) if fill and die else "#172b44"
                outline = (text_color if die else "#0069d6") if selected else "#9aabbb"
                border = 3 if selected else 1
                if tab == 0:
                    x0, y0 = self.screen((col - .48, -row + .48), transform)
                    x1, y1 = self.screen((col + .48, -row - .48), transform)
                    canvas.create_rectangle(x0, y0, x1, y1, fill=fill, outline=outline, width=border)
                    x, y = self.screen((col, -row), transform)
                    label_size = scale
                else:
                    points = [coordinate for point in grid.corners(slot)
                              for coordinate in self.screen(point, transform)]
                    canvas.create_polygon(points, fill=fill, outline=outline, width=border)
                    x, y = self.screen(grid.center(slot), transform)
                    label_size = scale * min(grid.width, grid.height)
                if pattern is not None and not moved_slot and label_size >= 22:
                    label = f"P{pattern}\nD{die.number:02d}" if die else f"P{pattern}\n缺額"
                    canvas.create_text(x, y, text=label, justify="center", fill=text_color,
                                       font=("TkDefaultFont", 8 if label_size < 50 else 10, "bold"))
        if tab:
            for item, selected in [*moved, *((item, False) for item in self.resolution.free.values())]:
                outline = self.placement_outline(item)
                x, y = self.screen((item.pose.x, item.pose.y), transform)
                fill = bundle.pattern_color(item.die.pattern) if item.die else "#f8b9b5"
                text_color = bundle.pattern_text_color(fill)
                if outline:
                    points = [coordinate for point in outline for coordinate in self.screen(point, transform)]
                    canvas.create_polygon(points, fill=fill, outline=text_color if selected else "#435468",
                                          width=3 if selected else 1)
                else:
                    canvas.create_oval(x - 5, y - 5, x + 5, y + 5, fill=fill, outline="#435468")
                label = item.die.label if item.die else "缺少 die"
                if item.slot is None:
                    label = f"{item.label}\n{label}"
                canvas.create_text(x, y, text=label, justify="center", fill=text_color if outline else "#172b44",
                                   font=("TkDefaultFont", 8, "bold"))
        if tab == 0 and scale >= 15:
            for col in range(self.grid.first_col, self.grid.last_col + 1):
                x, y = self.screen((col, -self.grid.first_row + .55), transform)
                canvas.create_text(x, y, text=str(col), anchor="s", fill="#485b6e")
            for row in range(self.grid.first_row, self.grid.last_row + 1):
                x, y = self.screen((self.grid.first_col - .55, -row), transform)
                canvas.create_text(x, y, text=str(row), anchor="e", fill="#485b6e")

    def press(self, event, tab):
        self.canvases[tab].focus_set()
        self.drag = (event.x, event.y, bool(event.state & 0x4))

    def drag_to(self, event, tab):
        if self.drag is None or self.controls is not None:
            return
        x, y, _ = self.drag
        canvas = self.canvases[tab]
        canvas.delete("marquee")
        canvas.create_rectangle(x, y, event.x, event.y, outline="#0069d6", dash=(4, 2),
                                tags="marquee")

    def release(self, event, tab):
        if self.drag is None:
            return
        x, y, additive = self.drag
        self.drag = None
        transform = self.transform(tab)
        point = self.world((event.x, event.y), transform)
        if tab == 1 and self.controls is not None:
            self.action(self.calibration_point, point)
            return
        if abs(event.x - x) <= 4 and abs(event.y - y) <= 4:
            if tab:
                candidate = self.grid.slot_at(point)
            else:
                candidate = (int((.5 - point[1]) // 1), int((point[0] + .5) // 1))
            selected = {candidate} & self.slots
            self.selection = self.selection ^ selected if additive else selected
        else:
            left, right = sorted((x, event.x))
            top, bottom = sorted((y, event.y))
            selected = set()
            for row, col in self.slots:
                center = self.grid.center((row, col)) if tab else (col, -row)
                sx, sy = self.screen(center, transform)
                if left <= sx <= right and top <= sy <= bottom:
                    selected.add((row, col))
            self.selection = self.selection | selected if additive else selected
        self.refresh()

    def start_pan(self, event, tab):
        self.pan_start = event.x, event.y, self.pan[tab]

    def pan_to(self, event, tab):
        if self.pan_start is not None:
            x, y, (dx, dy) = self.pan_start
            self.pan[tab] = dx + event.x - x, dy + event.y - y
            self.redraw(tab)

    def scroll(self, event, tab):
        factor = 1.18 if event.num == 4 or event.delta > 0 else 1 / 1.18
        point = self.world((event.x, event.y), self.transform(tab))
        self.zoom[tab] = min(30, max(.15, self.zoom[tab] * factor))
        x, y = self.screen(point, self.transform(tab))
        dx, dy = self.pan[tab]
        self.pan[tab] = dx + event.x - x, dy + event.y - y
        self.redraw(tab)
        return "break"

    def snapshot(self):
        self.require_applied_grid()
        return {
            "version": 2,
            "mask": str(self.mask_path) if self.mask_path else None,
            "top": self.mask_top.name if self.mask_top else None,
            "catalog": str(self.catalog_path) if self.catalog_path else None,
            **project_model.save_layout(self.regions, self.free, self.resolution),
            "street_layers": self.street_layers.get(),
            "boundary_layers": self.boundary_layers,
            "align_origin": self.align_origin.get(),
        }

    def save_project(self):
        project = self.action(self.snapshot)
        if project is None:
            return
        filename = filedialog.asksaveasfilename(
            parent=self.root, defaultextension=".json", filetypes=[("排版專案", "*.json")],
            initialfile=self.project.name if self.project else "光罩排版.json",
        )
        if filename:
            self.action(self.write_project, Path(filename), project)

    def write_project(self, path, project):
        if path.suffix.lower() != ".json":
            raise ValueError("排版專案請使用 .json 副檔名。")
        target = path.resolve()
        contents = json.dumps(project, ensure_ascii=False, indent=2) + "\n"
        with TemporaryDirectory(dir=target.parent) as directory:
            staged = Path(directory) / "project.json"
            staged.write_text(contents, encoding="utf-8")
            if target.exists():
                copymode(target, staged)
            staged.replace(target)
        self.project = path
        self.status.set(f"已儲存專案 {path.name}。")

    def open_project(self):
        filename = filedialog.askopenfilename(parent=self.root, filetypes=[("排版專案", "*.json")])
        if filename:
            self.action(self.read_project, Path(filename))

    def read_project(self, path):
        project = json.loads(path.read_text(encoding="utf-8"))
        regions, free, previous = project_model.load_layout(project)
        catalog_path = Path(project["catalog"]) if project["catalog"] else None
        catalog = layout.scan_catalog(catalog_path) if catalog_path else {}
        mask = self.read_mask(Path(project["mask"]), project["top"]) if project["mask"] else None
        boundary_layers = project.get("boundary_layers", "")
        layout.parse_layers(boundary_layers)

        self.regions, self.free = regions, free
        self.catalog, self.catalog_path = catalog, catalog_path
        self.bounds_cache.clear()
        self.catalog_display.set(
            f"{catalog_path.name}  ·  {len(catalog)} 份 die"
            if catalog_path
            else self.tr("module_mask_editor_no_catalog", "尚未選擇 die 資料夾")
        )
        if mask:
            self.set_mask(mask)
        else:
            self.mask_path, self.mask_top, self.mask_polygons, self.mask_bounds = None, None, [], None
            self.mask_display.set(self.tr("module_mask_editor_no_mask", "尚未選擇底圖"))
        self.street_layers.set(project["street_layers"])
        self.boundary_layers = boundary_layers
        self.align_origin.set(project["align_origin"])
        self.project = path
        self.history.clear()
        self.show_region(0)
        changed = [placement.label for key, placement in self.resolution.by_slot.items()
                   if (placement.die.number if placement.die else None) != previous[key]]
        changed.extend(item.label for item in self.resolution.free.values() if item.die is None)
        self.status.set(f"已載入 {path.name}。")
        if changed:
            detail = "\n".join(changed[:10])
            if len(changed) > 10:
                detail += f"\n另有 {len(changed) - 10} 個位置。"
            messagebox.showwarning("請核對存檔中的 die",
                                   f"這些位置的 die 編號已變動或來源缺失。\n{detail}", parent=self.root)

    def begin_export(self):
        self.action(self.export)

    def check_export_inputs(self):
        if self.mask_path is None:
            raise ValueError("請先載入空光罩。")
        self.require_applied_grid()
        if not self.resolution.placements:
            raise ValueError("請至少放置一顆 die。")
        missing = [item.label for item in self.resolution.placements if item.die is None]
        if missing:
            raise ValueError("以下位置缺少來源 die，請補足後匯出。\n" + "\n".join(missing[:12]))
        return layout.parse_layers(self.street_layers.get()), layout.parse_layers(self.boundary_layers)

    def export(self):
        layers, boundary_layers = self.check_export_inputs()
        path = filedialog.asksaveasfilename(
            parent=self.root, defaultextension=".gds", filetypes=GDS_FILES,
            initialfile=self.mask_path.stem + "_排版.gds",
        )
        if not path:
            return
        destination = Path(path)
        if destination.suffix.lower() != ".gds":
            raise ValueError("輸出檔請使用 .gds 副檔名。")
        if any(destination.resolve() == die.path for die in self.catalog.values()):
            raise ValueError("請另存新檔，避免覆蓋 die 資料庫。")
        events = self.start_export_progress(f"準備匯出 {destination.name}")
        job = self.executor.submit(
            run_export_job, events, layout.export_mask, self.mask_path, self.mask_top.name, self.grid,
            self.assigned.copy(),
            destination, layers, align_origin=self.align_origin.get(), placements=self.resolution.placements,
            boundary_layers=boundary_layers,
        )
        self._schedule_poll(100, self.check_export, job, destination)

    def check_export(self, job, path):
        self.refresh_export_progress()
        if not job.done():
            self._schedule_poll(100, self.check_export, job, path)
            return
        self.set_export_busy(False)
        try:
            result = job.result()
        except Exception as error:
            self.status.set("匯出未完成，請查看檢查訊息。")
            self.focus_export_error(str(error))
            self.shared_state.log(f"[{self.module_name}] Export failed: {error}", level=logging.ERROR)
            messagebox.showerror("GDS 匯出", str(error), parent=self.root)
            return
        by_layer = {}
        for layer, datatype in result.layers:
            by_layer.setdefault(layer, []).append(str(datatype))
        layer_lines = [
            f"Layer {layer}　datatype {', '.join(datatypes)}"
            for layer, datatypes in by_layer.items()
        ]
        self.export_report = "\n".join([path.name, f"頂層 {result.top_name}", *layer_lines])
        self.copy_layers_button.state(["!disabled"])
        self.status.set(f"已匯出 {result.placed} 顆 die 到 {path.name}，GDS 已讀回驗證。")
        self.shared_state.log(f"[{self.module_name}] Exported {result.placed} dies to {path}")
        messagebox.showinfo("匯出 GDS 圖層", self.export_report + skipped_reference_note(result), parent=self.root)

    def set_export_busy(self, busy):
        state = ["disabled" if busy else "!disabled"]
        self.export_button.state(state)
        self.bundle_button.state(state)
        if not busy:
            self.export_bar.stop()
            self.export_progress.grid_remove()
            self.export_started = None

    def start_export_progress(self, message):
        self.set_export_busy(True)
        self.export_events = SimpleQueue()
        self.export_started = monotonic()
        self.export_progress.grid()
        self.export_events.put((message, None, None))
        self.refresh_export_progress()
        return self.export_events

    def refresh_export_progress(self):
        if self.export_started is None:
            return
        elapsed = int(monotonic() - self.export_started)
        minutes, seconds = divmod(elapsed, 60)
        self.export_elapsed.set(f"已經過 {minutes:02d}:{seconds:02d}")
        event = None
        while True:
            try:
                event = self.export_events.get_nowait()
            except Empty:
                break
        if event is None:
            return
        message, completed, total = event
        if completed is not None and total:
            self.export_stage.set(f"{message} {completed}/{total}")
            self.export_bar.stop()
            self.export_bar.configure(mode="determinate", maximum=total, value=completed)
        else:
            self.export_stage.set(message)
            if str(self.export_bar["mode"]) != "indeterminate":
                self.export_bar.configure(mode="indeterminate", maximum=100, value=0)
            self.export_bar.start(30)

    def begin_bundle(self):
        self.action(self.prepare_bundle)

    def prepare_bundle(self):
        street_layers, boundary_layers = self.check_export_inputs()
        placements = self.resolution.placements
        use_physical_map = len(self.regions) > 1 or self.free or self.region.poses
        options = (self.mask_path, self.mask_top.name, self.grid, self.assigned.copy(),
                   self.enabled.copy(), street_layers, self.align_origin.get(), placements,
                   deepcopy(self.regions) if use_physical_map else (), boundary_layers)
        alignment_layers = bundle.alignment_layers(self.mask_top)
        events = self.start_export_progress("準備讀取已分配 die 的圖層")
        job = self.executor.submit(run_export_job, events, bundle.available_layers,
                                   layout.geometry_layers(self.mask_top),
                                   {index: item.die for index, item in enumerate(placements)})
        self._schedule_poll(100, self.choose_bundle_groups, job, options, alignment_layers)

    def choose_bundle_groups(self, job, options, alignment_layers):
        self.refresh_export_progress()
        if not job.done():
            self._schedule_poll(100, self.choose_bundle_groups, job, options, alignment_layers)
            return
        try:
            layers = job.result()
        except Exception as error:
            self.bundle_error(error)
            return
        self.export_progress.grid_remove()
        self.export_bar.stop()
        self.export_started = None
        groups = LayerGroupsDialog(self.root, layers, alignment_layers).result
        if groups is None:
            self.set_export_busy(False)
            self.status.set("已取消套件匯出。")
            return
        selected = filedialog.askdirectory(parent=self.root, title="選擇匯出套件的上層資料夾", mustexist=True)
        if not selected:
            self.set_export_busy(False)
            self.status.set("已取消套件匯出。")
            return
        (mask_path, top_name, grid, assignment, enabled, street_layers, align_origin,
         placements, regions, boundary_layers) = options
        parent = Path(selected)
        name = mask_path.stem + "_匯出套件"
        destination = parent / name
        number = 2
        while destination.exists():
            destination = parent / f"{name}_{number}"
            number += 1
        events = self.start_export_progress("準備產生光罩套件")
        job = self.executor.submit(run_export_job, events, bundle.export_bundle, mask_path, top_name,
                                   grid, assignment, enabled, destination, street_layers, groups,
                                   align_origin=align_origin, placements=placements, regions=regions,
                                   boundary_layers=boundary_layers)
        self._schedule_poll(150, self.check_bundle, job)

    def bundle_error(self, error):
        self.set_export_busy(False)
        self.status.set("套件匯出未完成，請查看檢查訊息。")
        self.focus_export_error(str(error))
        self.shared_state.log(f"[{self.module_name}] Bundle export failed: {error}", level=logging.ERROR)
        messagebox.showerror("光罩套件", str(error), parent=self.root)

    def focus_export_error(self, message):
        try:
            self.require_applied_grid()
        except ValueError:
            return
        for line in message.splitlines():
            for (name, slot), item in self.resolution.by_slot.items():
                if item.die is not None and line.startswith(f"{item.label} {item.die.label} "):
                    index = next(index for index, region in enumerate(self.regions) if region.name == name)
                    self.show_region(index)
                    self.selection = {slot}
                    self.tabs.select(1)
                    self.refresh()
                    return
            for item in self.resolution.free.values():
                if item.die is not None and line.startswith(f"{item.label} {item.die.label} "):
                    self.tabs.select(1)
                    self.zoom[1] = 2
                    self.pan[1] = (0, 0)
                    x, y = self.screen((item.pose.x, item.pose.y), self.transform(1))
                    canvas = self.canvases[1]
                    self.pan[1] = (canvas.winfo_width() / 2 - x, canvas.winfo_height() / 2 - y)
                    self.redraw(1)
                    return

    def check_bundle(self, job):
        self.refresh_export_progress()
        if not job.done():
            self._schedule_poll(150, self.check_bundle, job)
            return
        try:
            report = job.result()
        except Exception as error:
            self.bundle_error(error)
            return
        self.set_export_busy(False)
        groups = (bundle.MaskGroup("完整", frozenset(report.mask.layers)), *report.groups)
        lines = [
            f"光罩_{group.name}　" + ", ".join(f"{a}/{b}" for a, b in sorted(group.layers))
            for group in groups
        ]
        self.export_report = "\n".join([report.directory.name, f"頂層 {report.mask.top_name}", *lines])
        self.copy_layers_button.state(["!disabled"])
        self.status.set(f"已匯出 {report.mask.placed} 顆 die，共 {len(groups)} 種光罩。")
        self.shared_state.log(f"[{self.module_name}] Exported bundle to {report.directory}")
        message = f"{report.directory}\n\n" + "\n".join(lines) + skipped_reference_note(report.mask)
        messagebox.showinfo("光罩套件匯出完成", message, parent=self.root)

    def copy_layers(self):
        self.toplevel.clipboard_clear()
        self.toplevel.clipboard_append(self.export_report)
        self.status.set("已複製最近一次的匯出圖層清單。")

    def on_destroy(self):
        self._destroyed = True
        if self._poll_after_id is not None:
            try:
                self.frame.after_cancel(self._poll_after_id)
            except tk.TclError:
                pass
            self._poll_after_id = None
        if self.executor is not None:
            self.executor.shutdown(wait=False)
            self.executor = None
        self.shared_state.log(f"MaskEditorModule '{self.module_name}' destroyed.")
        super().on_destroy()
