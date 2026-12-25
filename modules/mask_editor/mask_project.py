"""Project regions, die assignments, and placement resolution."""

from dataclasses import asdict, dataclass, field

from mask_layout import Grid, Placement, Pose, allocate


@dataclass
class Region:
    name: str
    grid: Grid = field(default_factory=Grid)
    enabled: set = field(default_factory=set)
    patterns: dict = field(default_factory=dict)
    fixed: dict = field(default_factory=dict)
    poses: dict = field(default_factory=dict)

    def remove(self, slot):
        self.patterns.pop(slot, None)
        self.fixed.pop(slot, None)
        self.poses.pop(slot, None)


@dataclass(frozen=True)
class FreeDie:
    pattern: int
    number: int
    pose: Pose

    @property
    def key(self):
        return self.pattern, self.number


@dataclass
class Resolution:
    assigned: dict
    by_slot: dict
    free: dict

    @property
    def placements(self):
        return (*self.by_slot.values(), *self.free.values())


def resolve(regions, free, catalog):
    reserved = {(region.patterns[slot], number)
                for region in regions for slot, number in region.fixed.items()}
    reserved.update(item.key for item in free.values())
    automatic = {(region.name, slot): pattern for region in regions
                 for slot, pattern in sorted(region.patterns.items()) if slot not in region.fixed}
    assigned_auto = allocate(automatic, catalog, reserved=reserved, ordered=True)
    assigned = {}
    by_slot = {}
    for region in regions:
        assigned[region.name] = {}
        for slot, pattern in sorted(region.patterns.items()):
            key = region.name, slot
            die = (catalog.get((pattern, region.fixed[slot])) if slot in region.fixed
                   else assigned_auto[key])
            assigned[region.name][slot] = die
            pose = region.poses.get(slot)
            row, column = slot
            by_slot[key] = Placement(f"{region.name} ({row}, {column})", die,
                                     pose or region.grid.pose(slot), region.grid, slot, pose is not None)
    free_placements = {number: Placement(f"自由 {number}", catalog.get(item.key), item.pose)
                       for number, item in sorted(free.items())}
    return Resolution(assigned, by_slot, free_placements)


def save_layout(regions, free, resolution):
    return {
        "regions": [
            {
                "name": region.name,
                "grid": asdict(region.grid),
                "disabled": sorted(set(region.grid.slots()) - region.enabled),
                "placements": [
                    {"slot": slot, "pattern": pattern, "fixed": region.fixed.get(slot),
                     "pose": asdict(region.poses[slot]) if slot in region.poses else None,
                     "assigned": die.number if die else None}
                    for slot, pattern in sorted(region.patterns.items())
                    for die in [resolution.assigned[region.name][slot]]
                ],
            }
            for region in regions
        ],
        "free": [{"id": number, **asdict(item)} for number, item in sorted(free.items())],
    }


def _number(value):
    if type(value) is not int or value < 0:
        raise ValueError("專案有不合法的 Pattern 或 die 編號。")
    return value


def load_layout(project):
    version = project["version"]
    if version == 1:
        records = [{
            "name": "主區",
            "grid": project["grid"],
            "disabled": project["disabled"],
            "placements": [
                {"slot": (row, col), "pattern": pattern, "assigned": number}
                for row, col, pattern, number in project["placements"]
            ],
        }]
    elif version == 2:
        records = project["regions"]
    else:
        raise ValueError("此排版專案版本不受支援。")

    regions = []
    previous = {}
    for record in records:
        name = record["name"]
        if not isinstance(name, str) or not name.strip() or any(region.name == name for region in regions):
            raise ValueError("專案有空白或重複的區域名稱。")
        grid = Grid(**record["grid"])
        slots = set(grid.slots())
        disabled = {tuple(slot) for slot in record["disabled"]}
        if disabled - slots:
            raise ValueError(f"「{name}」含範圍外的停用格位。")
        region = Region(name, grid, slots - disabled)
        for saved in record["placements"]:
            slot = tuple(saved["slot"])
            if slot not in region.enabled or slot in region.patterns:
                raise ValueError(f"「{name}」含不合法或重複的放置格位。")
            region.patterns[slot] = _number(saved["pattern"])
            if saved.get("fixed") is not None:
                region.fixed[slot] = _number(saved["fixed"])
            if saved.get("pose") is not None:
                region.poses[slot] = Pose(**saved["pose"])
            previous[name, slot] = saved["assigned"]
        regions.append(region)
    if not regions:
        raise ValueError("專案至少需要一個區域。")

    free = {}
    for item in project.get("free", []):
        number = _number(item["id"])
        if not number or number in free:
            raise ValueError("專案有不合法或重複的自由放置編號。")
        free[number] = FreeDie(_number(item["pattern"]), _number(item["number"]), Pose(**item["pose"]))
    return regions, free, previous
