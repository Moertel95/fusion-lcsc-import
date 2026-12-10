"""LCSC -> Autodesk Fusion Electronics.

Usage:  python lcsc2fusion.py C2040 [C25804 ...] [-o OUTPUT_DIR]
        (no arguments -> asks for numbers interactively)

Downloads symbol + footprint + STEP from EasyEDA/LCSC and writes/updates
OUTPUT_DIR/LCSC_import.lbr (Eagle library format, opens in Fusion) and
OUTPUT_DIR/3d/<package>.step.

EasyEDA parsing is done by the easyeda2kicad package (pip install easyeda2kicad);
this file only converts its mm-based KiCad objects into Eagle XML.
"""
from __future__ import annotations

import argparse
import math
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from easyeda2kicad.easyeda.easyeda_api import EasyedaApi
from easyeda2kicad.easyeda.easyeda_importer import (
    Easyeda3dModelImporter,
    EasyedaFootprintImporter,
    EasyedaSymbolImporter,
)
from easyeda2kicad.kicad.export_kicad_footprint import ExporterFootprintKicad
from easyeda2kicad.kicad.export_kicad_symbol import convert_to_kicad

LIB_NAME = "LCSC_import.lbr"  # local staging lib; "LCSC" is the cloud library in Fusion

# KiCad layer name -> Eagle layer number
FP_LAYERS = {
    "F.SilkS": 21, "B.SilkS": 22, "F.Fab": 51, "B.Fab": 52, "Cmts.User": 51,
    "Dwgs.User": 51, "F.CrtYd": 39, "Edge.Cuts": 20, "F.Cu": 1, "B.Cu": 16,
    "F.Paste": 31, "B.Paste": 32, "F.Mask": 29, "B.Mask": 30,
}
PIN_DIR = {
    "input": "in", "output": "out", "bidirectional": "io", "power_in": "pwr",
    "power_out": "sup", "open_collector": "oc", "tri_state": "hiz",
}
EAGLE_LAYERS = [
    (1, "Top", 4), (16, "Bottom", 1), (17, "Pads", 2), (18, "Vias", 2),
    (19, "Unrouted", 6), (20, "Dimension", 15), (21, "tPlace", 7), (22, "bPlace", 7),
    (25, "tNames", 7), (26, "bNames", 7), (27, "tValues", 7), (28, "bValues", 7),
    (29, "tStop", 7), (30, "bStop", 7), (31, "tCream", 7), (32, "bCream", 7),
    (35, "tGlue", 7), (39, "tKeepout", 4), (41, "tRestrict", 4), (44, "Drills", 7),
    (45, "Holes", 7), (46, "Milling", 3), (51, "tDocu", 7), (52, "bDocu", 7),
    (91, "Nets", 2), (92, "Busses", 1), (93, "Pins", 2), (94, "Symbols", 4),
    (95, "Names", 7), (96, "Values", 7), (97, "Info", 7), (98, "Guide", 6),
]


def f(v: float) -> str:
    return f"{v:.4f}".rstrip("0").rstrip(".") or "0"


def safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.\-+]", "_", name).strip("_") or "PART"


def sub(parent: ET.Element, tag: str, **attrs) -> ET.Element:
    return ET.SubElement(parent, tag, {k.rstrip("_"): str(v) for k, v in attrs.items()})


def wire(parent, x1, y1, x2, y2, width, layer, curve=0.0):
    w = sub(parent, "wire", x1=f(x1), y1=f(y1), x2=f(x2), y2=f(y2), width=f(width), layer=layer)
    if abs(curve) > 0.01:
        w.set("curve", f(curve))


def arc_curve_3pt(sx, sy, mx, my, ex, ey) -> float:
    """Signed sweep (deg, CCW positive, Y-up) of the arc start->mid->end."""
    d = 2 * (sx * (my - ey) + mx * (ey - sy) + ex * (sy - my))
    if abs(d) < 1e-9:
        return 0.0
    cx = ((sx**2 + sy**2) * (my - ey) + (mx**2 + my**2) * (ey - sy) + (ex**2 + ey**2) * (sy - my)) / d
    cy = ((sx**2 + sy**2) * (ex - mx) + (mx**2 + my**2) * (sx - ex) + (ex**2 + ey**2) * (mx - sx)) / d
    a = lambda x, y: math.atan2(y - cy, x - cx)
    to_mid = (a(mx, my) - a(sx, sy)) % (2 * math.pi)
    to_end = (a(ex, ey) - a(sx, sy)) % (2 * math.pi)
    sweep = to_end if to_mid < to_end else to_end - 2 * math.pi
    return math.degrees(sweep)


# ---------------------------------------------------------------- package
def build_package(fp, name: str) -> tuple[ET.Element, dict[str, list[str]]]:
    """Returns <package> and {pad_number: [eagle pad names]}."""
    pkg = ET.Element("package", name=name)
    sub(pkg, "description", ).text = f"{fp.info.description or fp.info.name} (LCSC {fp.info.lcsc_id})"
    pads: dict[str, list[str]] = {}

    for p in fp.pads:
        num = p.number or "~"
        pname = num if num not in pads else f"{num}_{len(pads[num]) + 1}"
        pads.setdefault(num, []).append(pname)
        x, y = p.pos_x, -p.pos_y
        rot = f"R{f((-p.orientation) % 360)}"
        if p.type == "smd":
            if p.shape == "custom":
                # shortcut: polygon pads become their bounding-box SMD; fix by hand if odd-shaped
                pts = [float(v) for pair in re.findall(r"xy ([-\d.]+) ([-\d.]+)", p.polygon) for v in pair]
                xs, ys = pts[0::2] or [0], pts[1::2] or [0]
                w, h = max(xs) - min(xs) or 0.1, max(ys) - min(ys) or 0.1
                x, y = p.pos_x + (max(xs) + min(xs)) / 2, -(p.pos_y + (max(ys) + min(ys)) / 2)
                rot = "R0"
            else:
                w, h = p.width, p.height
            layer = 16 if p.layers.startswith("B.") else 1
            round_ = 0 if p.shape in ("rect", "custom") else 100
            sub(pkg, "smd", name=pname, x=f(x), y=f(y), dx=f(w), dy=f(h), layer=layer,
                roundness=round_, rot=rot)
        else:
            m = re.search(r"\(drill(?: oval)? ([\d.]+)(?: ([\d.]+))?", p.drill)
            drill = min(float(v) for v in m.groups() if v) if m else 0.8
            # shortcut: slotted holes are drilled round (min slot dimension); add milling by hand
            dia = min(p.width, p.height)
            shape = "square" if p.shape == "rect" else ("long" if abs(p.width - p.height) > 0.05 else "round")
            if shape == "long" and p.height > p.width:
                rot = f"R{f((90 - p.orientation) % 360)}"
            sub(pkg, "pad", name=pname, x=f(x), y=f(y), drill=f(drill), diameter=f(dia),
                shape=shape, rot=rot)

    for t in fp.tracks + fp.rectangles:
        layer = FP_LAYERS.get(t.layers)
        if layer is None:
            continue
        for x1, y1, x2, y2 in zip(t.points_start_x, t.points_start_y, t.points_end_x, t.points_end_y):
            wire(pkg, x1, -y1, x2, -y2, t.stroke_width, layer)

    for c in fp.circles:
        layer = FP_LAYERS.get(c.layers)
        if layer:
            r = math.hypot(c.end_x - c.cx, c.end_y - c.cy)
            sub(pkg, "circle", x=f(c.cx), y=f(-c.cy), radius=f(r), width=f(c.stroke_width), layer=layer)

    for a in fp.arcs:  # KiCad legacy fp_arc: start=centre, end=start point, angle CW on screen
        layer = FP_LAYERS.get(a.layers)
        if layer is None:
            continue
        cx, cy, sx, sy = a.start_x, a.start_y, a.end_x, a.end_y
        t = math.radians(a.angle)
        ex = cx + (sx - cx) * math.cos(t) - (sy - cy) * math.sin(t)
        ey = cy + (sx - cx) * math.sin(t) + (sy - cy) * math.cos(t)
        wire(pkg, sx, -sy, ex, -ey, a.stroke_width, layer, curve=-a.angle)

    for h in fp.holes:
        sub(pkg, "hole", x=f(h.pos_x), y=f(-h.pos_y), drill=f(h.size))

    ys = [-p.pos_y for p in fp.pads] or [0]
    t = sub(pkg, "text", x="0", y=f(max(ys) + 1.5), size="1", layer=25, align="bottom-center")
    t.text = ">NAME"
    t = sub(pkg, "text", x="0", y=f(min(ys) - 1.5), size="1", layer=27, align="top-center")
    t.text = ">VALUE"
    return pkg, pads


# ---------------------------------------------------------------- symbol
def snap(v: float, grid: float = 1.27) -> float:
    return round(v / grid) * grid


def build_symbol(ks, name: str) -> tuple[ET.Element, dict[str, str]]:
    """Returns <symbol> and {eagle pin name: pin number}."""
    sym = ET.Element("symbol", name=name)
    pin_map: dict[str, str] = {}
    seen: dict[str, int] = {}

    for p in ks.pins:
        base = (p.name or p.number or "P").strip().replace(" ", "_")
        if base in ("~", ""):
            base = p.number
        seen[base] = seen.get(base, 0) + 1
        pname = base if seen[base] == 1 else f"{base}@{seen[base]}"
        pin_map[pname] = p.number
        length = min((0, "point"), (2.54, "short"), (5.08, "middle"), (7.62, "long"),
                     key=lambda lv: abs(lv[0] - p.length))[1]
        ptype = getattr(p.type, "name", str(p.type))
        sub(sym, "pin", name=pname, x=f(snap(p.pos_x)), y=f(snap(p.pos_y)), length=length,
            direction=PIN_DIR.get(ptype, "pas"), rot=f"R{(int(p.orientation) + 180) % 360}")

    for r in ks.rectangles:
        x0, y0, x1, y1 = r.pos_x0, r.pos_y0, r.pos_x1, r.pos_y1
        for a, b, c, d in ((x0, y0, x1, y0), (x1, y0, x1, y1), (x1, y1, x0, y1), (x0, y1, x0, y0)):
            wire(sym, a, b, c, d, 0.254, 94)

    for c in ks.circles:
        sub(sym, "circle", x=f(c.pos_x), y=f(c.pos_y), radius=f(c.radius),
            width="0" if c.background_filling else "0.254", layer=94)

    for a in ks.arcs:
        wire(sym, a.start_x, a.start_y, a.end_x, a.end_y, 0.254, 94,
             curve=arc_curve_3pt(a.start_x, a.start_y, a.middle_x, a.middle_y, a.end_x, a.end_y))

    # shortcut: bezier curves are drawn through their control points (approximate shape)
    for poly in ks.polygons + ks.beziers:
        pts = list(poly.points)
        if poly.is_closed and len(pts) > 2:
            pg = sub(sym, "polygon", width="0.254", layer=94)
            for x, y in pts:
                sub(pg, "vertex", x=f(x), y=f(y))
        else:
            for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
                wire(sym, x1, y1, x2, y2, 0.254, 94)

    xs = [p.pos_x for p in ks.pins] or [0]
    ys = [p.pos_y for p in ks.pins] or [0]
    t = sub(sym, "text", x=f(min(xs)), y=f(max(ys) + 2.54), size="1.778", layer=95)
    t.text = ">NAME"
    t = sub(sym, "text", x=f(min(xs)), y=f(min(ys) - 4.318), size="1.778", layer=96)
    t.text = ">VALUE"
    return sym, pin_map


# ---------------------------------------------------------------- library file
def load_or_create_lib(path: Path) -> ET.ElementTree:
    if path.exists():
        return ET.parse(path)
    root = ET.Element("eagle", version="9.6.2")
    drawing = sub(root, "drawing")
    sub(drawing, "settings")
    sub(drawing, "grid", distance="0.1", unitdist="inch", unit="inch", style="lines",
        multiple="1", display="no", altdistance="0.01", altunitdist="inch", altunit="inch")
    layers = sub(drawing, "layers")
    for num, name, color in EAGLE_LAYERS:
        sub(layers, "layer", number=num, name=name, color=color, fill=1, visible="yes", active="yes")
    lib = sub(drawing, "library")
    sub(lib, "description").text = "Parts imported from LCSC/EasyEDA by lcsc2fusion"
    for tag in ("packages", "symbols", "devicesets"):
        sub(lib, tag)
    return ET.ElementTree(root)


def canon(e) -> str:
    """Whitespace-insensitive XML text, for 'did anything change' checks."""
    if e is None:
        return ""
    e = ET.fromstring(ET.tostring(e))
    for x in e.iter():
        x.text = (x.text or "").strip() or None
        x.tail = None
    return ET.tostring(e, encoding="unicode")


def find_by_lcsc(lib: ET.Element, lcsc_id: str):
    for ds in lib.find("devicesets"):
        if ds.find(f".//attribute[@name='LCSC'][@value='{lcsc_id}']") is not None:
            return ds
    return None


def replace_child(parent: ET.Element, new: ET.Element) -> None:
    for old in parent.findall(new.tag):
        if old.get("name") == new.get("name"):
            parent.remove(old)
    parent.append(new)


def import_part(lcsc_id: str, out_dir: Path, api: EasyedaApi) -> dict:
    data = api.get_cad_data_of_component(lcsc_id=lcsc_id)
    if not data:
        raise RuntimeError(f"{lcsc_id}: not found on EasyEDA/LCSC (or no CAD data)")

    ee_sym = EasyedaSymbolImporter(easyeda_cp_cad_data=data).get_symbol()
    ks = convert_to_kicad(ee_sym)
    ee_fp = EasyedaFootprintImporter(easyeda_cp_cad_data=data).get_footprint()
    exporter = ExporterFootprintKicad(footprint=ee_fp)
    kf = exporter.get_ki_footprint()

    pkg_name = safe(kf.info.name)
    dev_name = safe(ks.info.name or lcsc_id)
    pkg, pads = build_package(kf, pkg_name)
    # multi-unit parts (FPGAs, quad op-amps) keep their pins in sub-symbols, often with an empty main unit
    units = [u for u in [ee_sym] + list(getattr(ee_sym, "sub_symbols", [])) if u.pins]
    units = units or [ee_sym]
    syms, gate_pins = [], []
    for k, unit in enumerate(units, 1):
        name = dev_name if len(units) == 1 else f"{dev_name}_{k}"
        sym_u, pins_u = build_symbol(convert_to_kicad(unit), name)
        syms.append(sym_u)
        gate_pins.append(pins_u)

    unmatched = [n for pm in gate_pins for n in pm.values() if n not in pads]
    if unmatched:
        raise RuntimeError(f"{lcsc_id}: symbol pins without pads: {unmatched}")

    ds = ET.Element("deviceset", name=dev_name, prefix=ks.info.prefix or "U",
                    uservalue="yes" if ks.info.prefix in ("R", "C", "L") else "no")
    sub(ds, "description").text = f"{ks.info.description}\nLCSC: {lcsc_id}\n{ks.info.datasheet}"
    gates = sub(ds, "gates")
    for k, sym_u in enumerate(syms, 1):
        # all units appear together on ADD, spaced 2 inch apart
        sub(gates, "gate", name=f"G${k}", symbol=sym_u.get("name"), x=f((k - 1) * 50.8), y="0",
            addlevel="always")
    devices = sub(ds, "devices")
    dev = sub(devices, "device", name="", package=pkg_name)
    connects = sub(dev, "connects")
    used = set()
    for k, pin_map in enumerate(gate_pins, 1):
        for pin, number in pin_map.items():
            if number in used:  # same pad on two units: Eagle allows one connect per pad
                continue
            used.add(number)
            sub(connects, "connect", gate=f"G${k}", pin=pin, pad=" ".join(pads[number]))
    techs = sub(dev, "technologies")
    tech = sub(techs, "technology", name="")
    for k, v in (("LCSC", lcsc_id), ("MPN", ks.info.mpn), ("MANUFACTURER", ks.info.manufacturer),
                 ("DATASHEET", ks.info.datasheet)):
        if v:
            sub(tech, "attribute", name=k, value=v)

    lib_path = out_dir / LIB_NAME
    tree = load_or_create_lib(lib_path)
    lib = tree.getroot().find("drawing/library")
    old = find_by_lcsc(lib, lcsc_id)
    if old is not None and old.get("name") != dev_name:
        lib.find("devicesets").remove(old)  # EasyEDA renamed the part: drop the stale entry
        old = None
    changed = old is None or any(
        canon(e) != canon(next((x for x in lib.find(sect) if x.get("name") == e.get("name")), None))
        for sect, e in [("packages", pkg), ("devicesets", ds)] + [("symbols", x) for x in syms])
    status = "new" if old is None else ("updated" if changed else "unchanged")
    if changed:
        replace_child(lib.find("packages"), pkg)
        for x in syms:
            replace_child(lib.find("symbols"), x)
        replace_child(lib.find("devicesets"), ds)
        ET.indent(tree)
        tree.write(lib_path, encoding="utf-8", xml_declaration=True)

    result = {"id": lcsc_id, "name": dev_name, "package": pkg_name, "status": status,
              "mpn": ks.info.mpn, "manufacturer": ks.info.manufacturer,
              "description": ks.info.description, "step": None}
    model = Easyeda3dModelImporter(easyeda_cp_cad_data=data, download_raw_3d_model=False).output
    if model and model.uuid:
        step = api.get_step_3d_model(uuid=model.uuid)
        if step:
            (out_dir / "3d").mkdir(exist_ok=True)
            (out_dir / "3d" / f"{pkg_name}.step").write_bytes(step)
            result["step"] = f"3d/{pkg_name}.step"
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("ids", nargs="*", help="LCSC numbers, e.g. C2040")
    ap.add_argument("-o", "--out", default=str(Path(__file__).parent / "library"))
    args = ap.parse_args()
    ids = args.ids or input("LCSC number(s), space separated: ").split()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    api = EasyedaApi()
    failed = 0
    for raw in ids:
        lcsc_id = raw.strip().upper()
        if not re.fullmatch(r"C\d+", lcsc_id):
            print(f"skip {raw!r}: LCSC number looks like C12345")
            failed += 1
            continue
        try:
            r = import_part(lcsc_id, out, api)
            print(f"{r['id']}: {r['name']} / {r['package']} - {r['status']}" + (f" + {r['step']}" if r['step'] else ""))
        except Exception as e:  # keep going with the other parts
            print(f"ERROR {e}")
            failed += 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())


def list_parts(out_dir: Path) -> list[dict]:
    """Parts already in the library, newest last."""
    path = out_dir / LIB_NAME
    if not path.exists():
        return []
    parts = []
    for ds in ET.parse(path).getroot().iterfind("drawing/library/devicesets/deviceset"):
        attrs = {a.get("name"): a.get("value") for a in ds.iterfind(".//attribute")}
        dev = ds.find("devices/device")
        pkg = dev.get("package") if dev is not None else ""
        parts.append({"id": attrs.get("LCSC", ""), "name": ds.get("name"), "package": pkg,
                      "mpn": attrs.get("MPN", ""), "manufacturer": attrs.get("MANUFACTURER", ""),
                      "step": (out_dir / "3d" / f"{pkg}.step").exists()})
    return parts


def single_package_lbr(out_dir: Path, pkg_name: str) -> Path:
    """Copy of the staging library holding only one package - input for Fusion's 3D package generator."""
    tree = ET.parse(out_dir / LIB_NAME)
    lib = tree.getroot().find("drawing/library")
    for sect in ("packages", "symbols", "devicesets"):
        node = lib.find(sect)
        for child in list(node):
            if sect != "packages" or child.get("name") != pkg_name:
                node.remove(child)
    if not len(lib.find("packages")):
        raise RuntimeError(f"package {pkg_name} not in {LIB_NAME}")
    path = out_dir / "tmp" / f"{pkg_name}.lbr"
    path.parent.mkdir(exist_ok=True)
    tree.write(path, encoding="utf-8", xml_declaration=True)
    return path
