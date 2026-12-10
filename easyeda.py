"""EasyEDA (standard edition) component data: download and parse.

Everything is returned in millimetres, Y axis pointing up (Eagle/Fusion convention),
relative to the part's origin as set in EasyEDA.
"""
from __future__ import annotations

import gzip
import json
import math
import re
import ssl
import urllib.request

COMPONENT_URL = "https://easyeda.com/api/products/{lcsc_id}/components?version=6.4.19.5"
SVG_URL = "https://easyeda.com/api/products/{lcsc_id}/svgs"
STEP_URL = "https://modules.easyeda.com/qAxj6KHrDKw4blvCG8QJPs7Y/{uuid}"
PX = 0.254  # one EasyEDA canvas unit = 10 mil

# EasyEDA footprint layer id -> Eagle layer number
LAYERS = {
    "1": 1, "2": 16, "3": 21, "4": 22, "5": 31, "6": 32, "7": 29, "8": 30,
    "10": 20, "12": 51, "13": 51, "14": 52, "15": 51, "99": 39, "100": 51, "101": 21,
}
# EasyEDA pin electric type -> Eagle pin direction
PIN_TYPES = {"1": "in", "2": "out", "3": "io", "4": "pwr"}


# ------------------------------------------------------------------ network
def _ssl_context():
    try:
        import certifi  # bundled: Fusion's Python may not see the Windows certificate store
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "fusion-lcsc-import", "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=30, context=_ssl_context()) as resp:
        body = resp.read()
        return gzip.decompress(body) if resp.headers.get("Content-Encoding") == "gzip" else body


def fetch_component(lcsc_id: str) -> dict:
    data = json.loads(_get(COMPONENT_URL.format(lcsc_id=lcsc_id)))
    if not data.get("success", True) or not data.get("result"):
        raise RuntimeError(f"{lcsc_id}: not found on EasyEDA/LCSC (or no CAD data)")
    return data["result"]


def fetch_svgs(lcsc_id: str) -> list[str]:
    """Rendered previews: symbol unit(s) first, footprint last."""
    data = json.loads(_get(SVG_URL.format(lcsc_id=lcsc_id)))
    return [e.get("svg", "") for e in (data.get("result") or []) if e.get("svg")]


def fetch_step(uuid: str) -> bytes | None:
    try:
        body = _get(STEP_URL.format(uuid=uuid))
    except OSError:
        return None
    return body if body.lstrip()[:3] in (b"ISO", b"\xef\xbb\xbf") or b"ISO-10303" in body[:200] else None


# ------------------------------------------------------------------ helpers
def _num(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


class _Frame:
    """EasyEDA canvas (px, Y down) -> mm, Y up, relative to origin."""

    def __init__(self, ox: float, oy: float):
        self.ox, self.oy = ox, oy

    def x(self, v) -> float:
        return (_num(v) - self.ox) * PX

    def y(self, v) -> float:
        return -(_num(v) - self.oy) * PX


def _points(s: str) -> list[tuple[float, float]]:
    vals = [float(v) for v in re.findall(r"-?\d+(?:\.\d+)?(?:e-?\d+)?", s)]
    return list(zip(vals[0::2], vals[1::2]))


def arc_center_curve(x1, y1, x2, y2, rx, ry, large, sweep):
    """SVG endpoint arc (in Y-down canvas) -> signed sweep in degrees as seen with Y up.

    shortcut: elliptical arcs are treated as circular (rx); fine for symbol/silk graphics.
    """
    r = abs(rx) or abs(ry)
    dx, dy = (x2 - x1) / 2, (y2 - y1) / 2
    d = math.hypot(dx, dy)
    if d < 1e-9 or r < 1e-9:
        return 0.0
    r = max(r, d)
    h = math.sqrt(max(r * r - d * d, 0.0))
    mx, my = (x1 + x2) / 2, (y1 + y2) / 2
    ux, uy = -dy / d, dx / d  # unit normal to the chord
    sign = 1 if large != sweep else -1
    cx, cy = mx + sign * h * ux, my + sign * h * uy
    a1 = math.atan2(y1 - cy, x1 - cx)
    a2 = math.atan2(y2 - cy, x2 - cx)
    delta = math.degrees(a2 - a1)
    # sweep=1 means increasing angle in Y-down coords (clockwise on screen)
    if sweep and delta < 0:
        delta += 360
    if not sweep and delta > 0:
        delta -= 360
    return -delta  # Y flip turns clockwise into counter-clockwise


def path_segments(path: str):
    """Minimal SVG path walker -> list of ('line', x1,y1,x2,y2) / ('arc', x1,y1,x2,y2,curve_deg)
    in canvas coordinates. Curves (C/Q) are flattened to their end points."""
    tokens = re.findall(r"[MmLlHhVvAaZzCcQqSsTt]|-?\d*\.?\d+(?:e-?\d+)?", path)
    segs, i = [], 0
    x = y = sx = sy = 0.0
    cmd = None

    def nums(n):
        nonlocal i
        out = [float(tokens[i + k]) for k in range(n)]
        i += n
        return out

    while i < len(tokens):
        t = tokens[i]
        if re.match(r"[A-Za-z]", t):
            cmd = t
            i += 1
            if cmd in "Zz":
                if (x, y) != (sx, sy):
                    segs.append(("line", x, y, sx, sy))
                x, y = sx, sy
            continue
        if cmd is None:
            i += 1
            continue
        rel = cmd.islower()
        c = cmd.upper()
        if c == "M":
            nx, ny = nums(2)
            x, y = (x + nx, y + ny) if rel else (nx, ny)
            sx, sy = x, y
            cmd = "l" if rel else "L"  # subsequent pairs are line-tos
        elif c == "L":
            nx, ny = nums(2)
            nx, ny = (x + nx, y + ny) if rel else (nx, ny)
            segs.append(("line", x, y, nx, ny))
            x, y = nx, ny
        elif c in "HV":
            (v,) = nums(1)
            nx, ny = (x + v if rel else v, y) if c == "H" else (x, y + v if rel else v)
            segs.append(("line", x, y, nx, ny))
            x, y = nx, ny
        elif c == "A":
            rx, ry, _rot, large, sweep, nx, ny = nums(7)
            nx, ny = (x + nx, y + ny) if rel else (nx, ny)
            segs.append(("arc", x, y, nx, ny, arc_center_curve(x, y, nx, ny, rx, ry, int(large), int(sweep))))
            x, y = nx, ny
        else:  # C S Q T: shortcut: drawn as a straight line to the end point
            n = {"C": 6, "S": 4, "Q": 4, "T": 2}[c]
            vals = nums(n)
            nx, ny = vals[-2:]
            nx, ny = (x + nx, y + ny) if rel else (nx, ny)
            segs.append(("line", x, y, nx, ny))
            x, y = nx, ny
    return segs


# ------------------------------------------------------------------ symbol
def parse_symbol(unit: dict) -> dict:
    """One symbol unit -> {'pins': [...], 'lines': [...], 'arcs': [...], 'circles': [...], 'polygons': [...]}."""
    ds = unit["dataStr"]
    head = ds["head"]
    fr = _Frame(_num(head.get("x")), _num(head.get("y")))
    out = {"pins": [], "lines": [], "arcs": [], "circles": [], "polygons": []}

    def add_path(p):
        for s in path_segments(p):
            if s[0] == "line":
                out["lines"].append((fr.x(s[1]), fr.y(s[2]), fr.x(s[3]), fr.y(s[4])))
            else:
                out["arcs"].append((fr.x(s[1]), fr.y(s[2]), fr.x(s[3]), fr.y(s[4]), s[5]))

    for shape in ds.get("shape", []):
        kind = shape.split("~", 1)[0]
        if kind == "P":
            parts = shape.split("^^")
            f0 = parts[0].split("~")
            # f0: P, display, electric, spicePin, x, y, rotation, id, locked
            px, py, rot = _num(f0[4]), _num(f0[5]), int(_num(f0[6])) % 360
            m = re.search(r"[hv]\s*(-?\d+(?:\.\d+)?)", parts[2]) if len(parts) > 2 else None
            length = abs(float(m.group(1))) * PX if m else 2.54
            name = parts[3].split("~")[4] if len(parts) > 3 and len(parts[3].split("~")) > 4 else ""
            number = parts[4].split("~")[4] if len(parts) > 4 and len(parts[4].split("~")) > 4 else f0[3]
            out["pins"].append({
                "name": name.strip(), "number": number.strip(),
                "x": fr.x(px), "y": fr.y(py),
                # EasyEDA rotation 0 = pin line runs left from the connection point toward the body
                # on the right... expressed as the Eagle rotation of the same pin:
                "rot": (rot + 180) % 360 if rot in (0, 180) else rot,
                "length": length, "dir": PIN_TYPES.get(f0[2], "pas"),
            })
        elif kind == "R":  # R~x~y~rx~ry~w~h~...
            f_ = shape.split("~")
            x0, y0, w, h = _num(f_[1]), _num(f_[2]), _num(f_[5]), _num(f_[6])
            pts = [(x0, y0), (x0 + w, y0), (x0 + w, y0 + h), (x0, y0 + h)]
            for (ax, ay), (bx, by) in zip(pts, pts[1:] + pts[:1]):
                out["lines"].append((fr.x(ax), fr.y(ay), fr.x(bx), fr.y(by)))
        elif kind == "E":  # E~cx~cy~rx~ry~stroke~width~style~fill~...
            f_ = shape.split("~")
            fill = len(f_) > 8 and f_[8] not in ("", "none")
            out["circles"].append((fr.x(f_[1]), fr.y(f_[2]), _num(f_[3]) * PX, fill))
        elif kind in ("PL", "PG"):  # PL~points~..., PG~points~...
            pts = [(fr.x(a), fr.y(b)) for a, b in _points(shape.split("~")[1])]
            if kind == "PG" and len(pts) > 2:
                out["polygons"].append(pts)
            else:
                out["lines"] += [(a[0], a[1], b[0], b[1]) for a, b in zip(pts, pts[1:])]
        elif kind in ("PT", "A"):  # PT~path~..., A~path~...
            add_path(shape.split("~")[1])
    return out


def symbol_units(comp: dict) -> list[dict]:
    """Main symbol plus sub-parts; units without pins are dropped (multi-unit parts often have an empty main)."""
    units = [comp] + list(comp.get("subparts") or [])
    parsed = [parse_symbol(u) for u in units]
    with_pins = [u for u in parsed if u["pins"]]
    return with_pins or parsed[:1]


# ------------------------------------------------------------------ footprint
def parse_footprint(comp: dict) -> dict:
    ds = comp["packageDetail"]["dataStr"]
    head = ds["head"]
    fr = _Frame(_num(head.get("x")), _num(head.get("y")))
    out = {"name": head.get("c_para", {}).get("package") or comp["packageDetail"].get("title", "PACKAGE"),
           "pads": [], "lines": [], "arcs": [], "circles": [], "holes": [], "model": None}

    for shape in ds.get("shape", []):
        f_ = shape.split("~")
        kind = f_[0]
        if kind == "PAD":
            # PAD~shape~cx~cy~w~h~layer~net~number~holeR~points~rot~id~holeLen~holePts~plated~locked
            shp, cx, cy, w, h, layer = f_[1], _num(f_[2]), _num(f_[3]), _num(f_[4]), _num(f_[5]), f_[6]
            hole_r = _num(f_[9])
            pad = {"number": f_[8].strip() or "~", "x": fr.x(cx), "y": fr.y(cy),
                   "w": w * PX, "h": h * PX, "rot": (-_num(f_[11])) % 360,
                   "shape": {"RECT": "rect", "ELLIPSE": "round", "OVAL": "oval"}.get(shp, "polygon"),
                   "drill": 2 * hole_r * PX, "layer": LAYERS.get(layer, 1)}
            if pad["shape"] == "polygon":
                pts = [(fr.x(a), fr.y(b)) for a, b in _points(f_[10])]
                if pts:  # shortcut: polygon pads become their bounding box; fix odd shapes by hand
                    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
                    pad.update(x=(max(xs) + min(xs)) / 2, y=(max(ys) + min(ys)) / 2,
                               w=max(max(xs) - min(xs), 0.1), h=max(max(ys) - min(ys), 0.1), rot=0)
                pad["shape"] = "rect"
            out["pads"].append(pad)
        elif kind == "TRACK":  # TRACK~width~layer~net~points~id~locked
            layer = LAYERS.get(f_[2])
            pts = _points(f_[4])
            if layer:
                out["lines"] += [(fr.x(a[0]), fr.y(a[1]), fr.x(b[0]), fr.y(b[1]), _num(f_[1]) * PX, layer)
                                 for a, b in zip(pts, pts[1:])]
        elif kind == "RECT":  # RECT~x~y~w~h~layer~id~locked~strokeWidth
            layer = LAYERS.get(f_[5])
            if layer:
                x0, y0, w, h = _num(f_[1]), _num(f_[2]), _num(f_[3]), _num(f_[4])
                sw = _num(f_[8], 0.5) * PX if len(f_) > 8 else 0.127
                pts = [(x0, y0), (x0 + w, y0), (x0 + w, y0 + h), (x0, y0 + h)]
                out["lines"] += [(fr.x(a[0]), fr.y(a[1]), fr.x(b[0]), fr.y(b[1]), sw, layer)
                                 for a, b in zip(pts, pts[1:] + pts[:1])]
        elif kind == "CIRCLE":  # CIRCLE~cx~cy~r~width~layer~id~locked
            layer = LAYERS.get(f_[5])
            if layer:
                out["circles"].append((fr.x(f_[1]), fr.y(f_[2]), _num(f_[3]) * PX, _num(f_[4]) * PX, layer))
        elif kind == "ARC":  # ARC~width~layer~net~path~helper~id~locked
            layer = LAYERS.get(f_[2])
            if layer:
                for s in path_segments(f_[4]):
                    curve = s[5] if s[0] == "arc" else 0.0
                    out["arcs"].append((fr.x(s[1]), fr.y(s[2]), fr.x(s[3]), fr.y(s[4]), curve,
                                        _num(f_[1]) * PX, layer))
        elif kind == "HOLE":  # HOLE~cx~cy~r~id~locked
            out["holes"].append((fr.x(f_[1]), fr.y(f_[2]), 2 * _num(f_[3]) * PX))
        elif kind == "SVGNODE":
            try:
                attrs = json.loads(shape.split("~", 1)[1])["attrs"]
            except (ValueError, KeyError, IndexError):
                continue
            if attrs.get("uuid"):
                out["model"] = {"uuid": attrs["uuid"], "name": attrs.get("title", "")}
    return out


def info(comp: dict) -> dict:
    """Part metadata from the symbol head."""
    c = comp["dataStr"]["head"].get("c_para", {})
    lcsc = comp.get("lcsc") or {}
    return {
        "name": c.get("name") or comp.get("title") or "",
        "prefix": (c.get("pre") or "U").replace("?", "").strip() or "U",
        "mpn": c.get("Manufacturer Part") or c.get("name") or "",
        "manufacturer": c.get("Manufacturer") or "",
        "description": comp.get("description") or comp.get("title") or "",
        "datasheet": (lcsc.get("url") or "") if isinstance(lcsc, dict) else "",
    }
