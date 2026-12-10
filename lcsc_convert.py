"""LCSC -> Autodesk Fusion Electronics.

Usage:  python lcsc_convert.py C2040 [C25804 ...] [-o OUTPUT_DIR]
        (no arguments -> asks for numbers interactively)

Downloads symbol + footprint + STEP from EasyEDA/LCSC and writes/updates
OUTPUT_DIR/LCSC_import.lbr (Eagle library format, opens in Fusion) and
OUTPUT_DIR/3d/<package>.step.
"""
from __future__ import annotations

import argparse
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import easyeda

LIB_NAME = "LCSC_import.lbr"  # local staging lib; "LCSC" is the cloud library in Fusion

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
    s = f"{v:.4f}".rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.\-+]", "_", name).strip("_") or "PART"


def sub(parent: ET.Element, tag: str, **attrs) -> ET.Element:
    return ET.SubElement(parent, tag, {k.rstrip("_"): str(v) for k, v in attrs.items()})


def wire(parent, x1, y1, x2, y2, width, layer, curve=0.0):
    w = sub(parent, "wire", x1=f(x1), y1=f(y1), x2=f(x2), y2=f(y2), width=f(width), layer=layer)
    if abs(curve) > 0.01:
        w.set("curve", f(curve))


# ---------------------------------------------------------------- package
def build_package(fp: dict, name: str) -> tuple[ET.Element, dict[str, list[str]]]:
    """Returns <package> and {pad_number: [eagle pad names]}."""
    pkg = ET.Element("package", name=name)
    sub(pkg, "description").text = fp["name"]
    pads: dict[str, list[str]] = {}

    for p in fp["pads"]:
        num = p["number"]
        pname = num if num not in pads else f"{num}_{len(pads[num]) + 1}"
        pads.setdefault(num, []).append(pname)
        rot = f"R{f(p['rot'])}"
        if p["drill"] <= 0:
            sub(pkg, "smd", name=pname, x=f(p["x"]), y=f(p["y"]), dx=f(p["w"]), dy=f(p["h"]),
                layer=p["layer"] if p["layer"] in (1, 16) else 1,
                roundness=0 if p["shape"] == "rect" else 100, rot=rot)
        else:
            # shortcut: slotted holes are drilled round (narrow side); add milling by hand
            w, h = p["w"], p["h"]
            shape = "square" if p["shape"] == "rect" else ("long" if abs(w - h) > 0.05 else "round")
            if shape == "long" and h > w:
                rot = f"R{f((p['rot'] + 90) % 360)}"
            sub(pkg, "pad", name=pname, x=f(p["x"]), y=f(p["y"]), drill=f(p["drill"]),
                diameter=f(min(w, h)), shape=shape, rot=rot)

    for x1, y1, x2, y2, w, layer in fp["lines"]:
        wire(pkg, x1, y1, x2, y2, w, layer)
    for x1, y1, x2, y2, curve, w, layer in fp["arcs"]:
        wire(pkg, x1, y1, x2, y2, w, layer, curve)
    for x, y, r, w, layer in fp["circles"]:
        sub(pkg, "circle", x=f(x), y=f(y), radius=f(r), width=f(w), layer=layer)
    for x, y, d in fp["holes"]:
        sub(pkg, "hole", x=f(x), y=f(y), drill=f(d))

    ys = [p["y"] for p in fp["pads"]] or [0]
    t = sub(pkg, "text", x="0", y=f(max(ys) + 1.5), size="1", layer=25, align="bottom-center")
    t.text = ">NAME"
    t = sub(pkg, "text", x="0", y=f(min(ys) - 1.5), size="1", layer=27, align="top-center")
    t.text = ">VALUE"
    return pkg, pads


# ---------------------------------------------------------------- symbol
def snap(v: float, grid: float = 1.27) -> float:
    return round(v / grid) * grid


def build_symbol(unit: dict, name: str) -> tuple[ET.Element, dict[str, str]]:
    """Returns <symbol> and {eagle pin name: pin number}."""
    sym = ET.Element("symbol", name=name)
    pin_map: dict[str, str] = {}
    seen: dict[str, int] = {}

    for p in unit["pins"]:
        base = p["name"].replace(" ", "_")
        if base in ("~", ""):
            base = p["number"] or "P"
        seen[base] = seen.get(base, 0) + 1
        pname = base if seen[base] == 1 else f"{base}@{seen[base]}"
        pin_map[pname] = p["number"]
        length = min((0, "point"), (2.54, "short"), (5.08, "middle"), (7.62, "long"),
                     key=lambda lv: abs(lv[0] - p["length"]))[1]
        sub(sym, "pin", name=pname, x=f(snap(p["x"])), y=f(snap(p["y"])), length=length,
            direction=p["dir"], rot=f"R{p['rot']}")

    for x1, y1, x2, y2 in unit["lines"]:
        wire(sym, x1, y1, x2, y2, 0.254, 94)
    for x1, y1, x2, y2, curve in unit["arcs"]:
        wire(sym, x1, y1, x2, y2, 0.254, 94, curve)
    for x, y, r, filled in unit["circles"]:
        sub(sym, "circle", x=f(x), y=f(y), radius=f(r), width="0" if filled else "0.254", layer=94)
    for pts in unit["polygons"]:
        pg = sub(sym, "polygon", width="0.254", layer=94)
        for x, y in pts:
            sub(pg, "vertex", x=f(x), y=f(y))

    xs = [p["x"] for p in unit["pins"]] or [0]
    ys = [p["y"] for p in unit["pins"]] or [0]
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


def import_part(lcsc_id: str, out_dir: Path, fetch=easyeda.fetch_component, fetch_step=easyeda.fetch_step) -> dict:
    comp = fetch(lcsc_id)
    meta = easyeda.info(comp)
    fp = easyeda.parse_footprint(comp)

    pkg_name = safe(fp["name"])
    dev_name = safe(meta["name"] or lcsc_id)
    pkg, pads = build_package(fp, pkg_name)
    units = easyeda.symbol_units(comp)
    syms, gate_pins = [], []
    for k, unit in enumerate(units, 1):
        name = dev_name if len(units) == 1 else f"{dev_name}_{k}"
        sym_u, pins_u = build_symbol(unit, name)
        syms.append(sym_u)
        gate_pins.append(pins_u)

    unmatched = [n for pm in gate_pins for n in pm.values() if n not in pads]
    if unmatched:
        raise RuntimeError(f"{lcsc_id}: symbol pins without pads: {unmatched}")

    ds = ET.Element("deviceset", name=dev_name, prefix=meta["prefix"],
                    uservalue="yes" if meta["prefix"] in ("R", "C", "L") else "no")
    sub(ds, "description").text = f"{meta['description']}\nLCSC: {lcsc_id}\n{meta['datasheet']}"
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
    for k, v in (("LCSC", lcsc_id), ("MPN", meta["mpn"]), ("MANUFACTURER", meta["manufacturer"]),
                 ("DATASHEET", meta["datasheet"])):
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
              "mpn": meta["mpn"], "manufacturer": meta["manufacturer"],
              "description": meta["description"], "step": None}
    if fp["model"]:
        step = fetch_step(fp["model"]["uuid"])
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
    failed = 0
    for raw in ids:
        lcsc_id = raw.strip().upper()
        if not re.fullmatch(r"C\d+", lcsc_id):
            print(f"skip {raw!r}: LCSC number looks like C12345")
            failed += 1
            continue
        try:
            r = import_part(lcsc_id, out)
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


def remove_part(out_dir: Path, name: str) -> str | None:
    """Delete a device set from the staging library, plus its symbols/package when nothing else uses them.
    Returns the removed package name (its STEP file is deleted too), or None."""
    path = out_dir / LIB_NAME
    tree = ET.parse(path)
    lib = tree.getroot().find("drawing/library")
    sets = lib.find("devicesets")
    ds = next((d for d in sets if d.get("name") == name), None)
    if ds is None:
        raise RuntimeError(f"{name} is not in {LIB_NAME}")
    sets.remove(ds)
    used_syms = {g.get("symbol") for g in sets.iter("gate")}
    used_pkgs = {d.get("package") for d in sets.iter("device")}
    for g in ds.iter("gate"):
        for sym in [x for x in lib.find("symbols") if x.get("name") == g.get("symbol")]:
            if sym.get("name") not in used_syms:
                lib.find("symbols").remove(sym)
    removed_pkg = None
    for dev in ds.iter("device"):
        pkg = dev.get("package")
        if pkg and pkg not in used_pkgs:
            for x in [x for x in lib.find("packages") if x.get("name") == pkg]:
                lib.find("packages").remove(x)
            (out_dir / "3d" / f"{pkg}.step").unlink(missing_ok=True)
            removed_pkg = pkg
    ET.indent(tree)
    tree.write(path, encoding="utf-8", xml_declaration=True)
    return removed_pkg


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
    # Electron.Create3DPackage takes the path unquoted: keep it free of spaces (e.g. "OneDrive/Рабочий стол")
    import tempfile
    path = Path(tempfile.gettempdir()) / "lcsc_import" / f"{pkg_name}.lbr"
    path.parent.mkdir(exist_ok=True)
    tree.write(path, encoding="utf-8", xml_declaration=True)
    return path
