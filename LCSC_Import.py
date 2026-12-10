"""Fusion add-in: docked palette "LCSC Import" - type an LCSC number, press Import."""
import json
import os
import re
import sys
import traceback
from pathlib import Path

import adsk.core

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE / "lib"))  # vendored certifi
sys.path.insert(0, str(HERE))

PALETTE_ID = "lcsc2fusion_palette"
CMD_ID = "lcsc2fusion_show"
FINISH_EVENT = "lcsc2fusion_finish3d"
OUT_DIR = HERE / "library"
LOCAL_LIB = OUT_DIR / "LCSC_import.lbr"  # staging file; must not be named like the cloud library
CLOUD_LIB = "LCSC"  # fallback name; the real cloud library is remembered on save (cloud.json)
if (OUT_DIR / "LCSC.lbr").exists() and not LOCAL_LIB.exists():
    os.replace(OUT_DIR / "LCSC.lbr", LOCAL_LIB)

_handlers = []  # Fusion drops handlers that aren't referenced
_app_events = []  # app-level subscriptions, removed in stop() so a re-run doesn't double them
_pushed = set()  # pushed to the cloud this session: open designs can't see them yet (ADD crashes Fusion)
_user_closed = False  # palette stays up across workspace switches unless the user closed it


def _app():
    return adsk.core.Application.get()


def importlib_reload_easyeda():
    import importlib
    import easyeda
    importlib.reload(easyeda)


def _conv():
    import importlib
    import lcsc_convert as conv
    import easyeda
    importlib.reload(easyeda)  # Stop/Run keeps old modules cached in Fusion's Python
    importlib.reload(conv)
    return conv


def do_import(ids):
    conv = _conv()
    OUT_DIR.mkdir(exist_ok=True)
    results = []
    for raw in ids:
        lcsc_id = raw.strip().upper()
        if not lcsc_id:
            continue
        if not lcsc_id.startswith("C") or not lcsc_id[1:].isdigit():
            results.append({"id": raw, "error": "LCSC number must look like C12345"})
            continue
        try:
            results.append(conv.import_part(lcsc_id, OUT_DIR))
        except Exception as e:
            results.append({"id": lcsc_id, "error": str(e)})
    return results


def run_eagle(drawing, commands):
    """Runs Eagle script commands on the active electronics document. Returns (ok, message).
    Newer Fusion has executeCommands; older builds (e.g. 2705) only the Electron.run text command."""
    if hasattr(drawing, "createCommandInput"):
        cmd = drawing.createCommandInput()
        cmd.stopOnError = False
        cmd.rollbackOnError = False
        cmd.addRange(commands)
        res = drawing.executeCommands(cmd)
        return res.success, "; ".join(res.messages.item(k).text for k in range(res.messages.count))
    try:
        for c in commands:
            _app().executeTextCommand('Electron.run "' + c.replace('"', "'") + '"')
        return True, ""
    except Exception as e:
        return False, str(e)


def has_devset(lib, name):
    sets = lib.deviceSets  # older builds have no itemByName
    return any(sets.item(i).name == name for i in range(sets.count))


def place(dev, offset=0):
    """Places a device into the open schematic. Returns (ok, message)."""
    import adsk.electron

    sch = adsk.electron.Schematic.cast(_app().activeProduct)
    if not sch:
        return False, "Open a schematic to place parts"
    # shortcut: parts land side by side near the origin; user moves them afterwards
    xy = f"R0 ({offset * 0.5} 0)"
    local = [f"USE '{LOCAL_LIB.as_posix()}';", f"ADD '{dev}@{LOCAL_LIB.stem}' {xy};"]
    doc = cloud_lib_doc(activate=False)
    lib = doc and adsk.electron.LibraryDocument.cast(doc).library
    attempts = [local]
    if lib and has_devset(lib, dev) and dev not in _pushed:  # cloud copy carries the 3D model
        name = json.loads(CLOUD_CACHE.read_text()).get("name", CLOUD_LIB)
        attempts.insert(0, [f"ADD '{dev}@{name}' {xy};"])
    msg = ""
    for script in attempts:
        ok, msg = run_eagle(sch, script)
        if ok:
            if script is not local:
                return True, "Placed from cloud library"
            # the design can't see parts pushed to the cloud this session; place from the local file,
            # then swap the whole local library over to the cloud one (Eagle's "UPDATE old = new")
            if lib and has_devset(lib, dev):
                name = json.loads(CLOUD_CACHE.read_text()).get("name", CLOUD_LIB)
                ok2, msg2 = run_eagle(sch, ["SET CONFIRM YES;", f"UPDATE '{LOCAL_LIB.stem}' = '{name}';"])
                log3d(f"swap {LOCAL_LIB.stem} -> {name}: ok={ok2} {msg2}")
                if ok2:
                    return True, "Placed and switched to cloud library"
            return True, "Placed from local file (no 3D - use Swap Libraries)"
        log3d(f"place {script}: {msg}")
    return False, "Place failed: " + msg


CLOUD_CACHE = OUT_DIR / "cloud.json"


def _cached_cloud_ids():
    try:
        c = json.loads(CLOUD_CACHE.read_text())
        return c.get("ids") or [c["id"]]
    except Exception:
        return []


def remember_if_ours(doc):
    """Called on every save: a library holding our imported parts becomes 'the' cloud library."""
    import adsk.electron
    ldoc = adsk.electron.LibraryDocument.cast(doc)
    if not ldoc or not doc.dataFile:
        return
    ours = {p["name"] for p in _conv().list_parts(OUT_DIR)}
    sets = ldoc.library.deviceSets
    if any(sets.item(i).name in ours for i in range(sets.count)):
        df = doc.dataFile
        # library DataFiles report a local cache path as .id; keep every handle and try them in turn
        ids = [x for x in (getattr(df, "versionId", None), getattr(df, "id", None)) if x]
        CLOUD_CACHE.write_text(json.dumps({"id": ids[0], "ids": ids, "name": df.name}))


def cloud_lib_doc(activate):
    """The remembered cloud library, if it is open in Fusion. Never searches the cloud:
    Data API calls from a palette event block Fusion's UI thread (froze Fusion for minutes)."""
    import adsk.electron
    app = _app()
    ids = _cached_cloud_ids()
    if not ids:
        return None
    name = json.loads(CLOUD_CACHE.read_text()).get("name", CLOUD_LIB)
    for i in range(app.documents.count):
        d = app.documents.item(i)
        if not (d.isSaved and adsk.electron.LibraryDocument.cast(d)):
            continue
        df = d.dataFile
        if {getattr(df, "versionId", None), getattr(df, "id", None)} & set(ids) or df.name == name:
            if activate:
                d.activate()
            return d
    return None


def push_to_cloud(results):
    """Copy freshly imported devices from the staging .lbr into the cloud library and save it."""
    import adsk.electron
    app = _app()
    prev = app.activeDocument
    doc = cloud_lib_doc(activate=True)
    if not doc:
        return "Open your LCSC library in Fusion (Data panel), then import again"
    lib = adsk.electron.Library.cast(app.activeProduct)
    # parts already in the cloud are never overwritten: Fusion would ask to replace each one,
    # and the replaced device loses its 3D binding
    devices = [r["name"] for r in results if not has_devset(lib, r["name"])]
    if not devices:
        if prev and prev.isValid:
            prev.activate()
        return None
    ok, msgs = run_eagle(lib, ["SET CONFIRM YES;", f"USE '{LOCAL_LIB.as_posix()}';"] +
                         [f"COPY '{d}.dev@{LOCAL_LIB.stem}';" for d in devices])
    missing = [d for d in devices if not has_devset(lib, d)]
    ok = ok and not missing  # Electron.run reports no errors, so check the result itself
    if ok:
        _pushed.update(devices)
    log3d(f"push {devices}: ok={ok} msgs={msgs!r} missing={missing}")
    doc.save("LCSC Import: " + ", ".join(devices))
    if prev and prev.isValid:
        prev.activate()
    return None if ok else f"Copy to cloud library failed: {msgs or 'missing ' + ', '.join(missing)}"


def delete_part(name):
    """Remove a part from the staging file and, if the cloud library is open, from it too."""
    import adsk.electron
    _conv().remove_part(OUT_DIR, name)
    app = _app()
    prev = app.activeDocument
    doc = cloud_lib_doc(activate=False)
    if not doc or doc is True:
        return "Deleted locally (open the LCSC library to delete it there too)"
    doc.activate()
    lib = adsk.electron.Library.cast(app.activeProduct)
    if has_devset(lib, name):
        # shortcut: only the device is removed from the cloud; its footprint and 3D model stay
        # (another part may share them) - remove those in the library editor if unused
        ok, msg = run_eagle(lib, ["SET CONFIRM YES;", f"REMOVE '{name}.dev';"])
        if has_devset(lib, name):
            log3d(f"delete {name}: {msg}")
            if prev and prev.isValid:
                prev.activate()
            return f"Deleted locally, but not from the LCSC library: {msg or 'Fusion refused'}"
        doc.save("LCSC Import: removed " + name)
        _pushed.discard(name)
    if prev and prev.isValid:
        prev.activate()
    return "Deleted"


def log3d(msg):
    with open(OUT_DIR / "attach3d.log", "a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def attach_3d(pkg):
    """Experimental: Fusion 3D package generator + STEP import, then FINISH (Fusion asks where to save)."""
    import adsk.fusion

    app = _app()
    step = OUT_DIR / "3d" / f"{pkg}.step"
    if not step.exists():
        return False, "No STEP model for this package"
    import adsk.electron
    if not cloud_lib_doc(activate=True) and not _cached_cloud_ids():
        # no cloud library yet: open the staging file with EAGLE's OPEN command
        try:
            app.executeTextCommand(f"Electron.run \"OPEN '{LOCAL_LIB.as_posix()}'\"")
        except Exception as e:
            log3d(f"OPEN failed: {e}")
    if not adsk.electron.Library.cast(app.activeProduct):
        return False, "Open your LCSC library in Fusion (Data panel) and press 3D again"
    lbr = _conv().single_package_lbr(OUT_DIR, pkg)
    log3d(f"=== {pkg}  docs before: {[d.name for d in app.documents]}")
    arg = lbr.as_posix()
    out = app.executeTextCommand(f'Electron.Create3DPackage "{arg}"' if " " in arg else f"Electron.Create3DPackage {arg}")
    log3d(f"Create3DPackage -> {out!r}; active={app.activeDocument.name} product={type(app.activeProduct).__name__}")
    design = adsk.fusion.Design.cast(app.activeProduct)
    if not design:
        return False, "3D package generator did not open (see library/attach3d.log)"
    root = design.rootComponent
    im = app.importManager
    im.importToTarget(im.createSTEPImportOptions(str(step)), root)
    occ = root.occurrences.item(root.occurrences.count - 1)
    bb = occ.boundingBox
    ext = [bb.maxPoint.x - bb.minPoint.x, bb.maxPoint.y - bb.minPoint.y, bb.maxPoint.z - bb.minPoint.z]
    log3d(f"imported {occ.name}, extents cm={ext}")
    # shortcut: parts are flatter than wide, so if Y is the thinnest axis the STEP came in Y-up; rotate to Z-up.
    if ext[1] < ext[2] and ext[1] < ext[0]:
        m = adsk.core.Matrix3D.create()
        m.setToRotation(1.5707963, adsk.core.Vector3D.create(1, 0, 0), adsk.core.Point3D.create(0, 0, 0))
        occ.transform2 = m
        log3d("rotated +90 about X")
    # Data API calls made inside a palette callback can deadlock Fusion, so saving and FINISH run
    # from a custom event once this callback has returned
    app.fireCustomEvent(FINISH_EVENT, json.dumps({"package": pkg}))
    return True, "Saving 3D model to CAD folder…"


def finish_3d(pkg):
    """Save the generator design into <cloud library folder>/CAD, press FINISH, save the library."""
    app = _app()
    design_doc = app.activeDocument
    lib_doc = cloud_lib_doc(activate=False)
    saved = False
    try:
        folder = lib_doc.dataFile.parentFolder if lib_doc else None
        if folder:
            subs = folder.dataFolders
            cad = next((subs.item(i) for i in range(subs.count) if subs.item(i).name == "CAD"), None) or subs.add("CAD")
            saved = design_doc.saveAs(pkg, cad, "LCSC Import 3D model", "")
            log3d(f"saveAs {pkg} -> {folder.name}/CAD: {saved}")
    except Exception:
        log3d("saveAs failed: " + traceback.format_exc())
    stop = app.userInterface.commandDefinitions.itemById("Package3DStop")
    if not stop:
        return "3D model imported - press Finish manually"
    stop.execute()
    log3d(f"FINISH executed; docs after: {[d.name for d in app.documents]}")
    if lib_doc and lib_doc.isValid and lib_doc.isModified:
        lib_doc.save("LCSC Import: 3D model " + pkg)
        log3d("library saved after FINISH")
    return "3D model attached and saved" if saved else "3D model attached - save it into LCSC/CAD when Fusion asks"


class FinishHandler(adsk.core.CustomEventHandler):
    def notify(self, args):
        try:
            msg = finish_3d(json.loads(args.additionalInfo)["package"])
        except Exception:
            log3d(traceback.format_exc())
            msg = "3D finish failed, see library/attach3d.log"
        pal = _app().userInterface.palettes.itemById(PALETTE_ID)
        if pal:
            pal.sendInfoToHTML("toast", json.dumps({"msg": msg}))


def dump_api():
    """Writes what adsk.electron offers in this Fusion build (3D package API is preview and varies)."""
    import adsk.electron as el
    app = _app()
    out = [f"Fusion {app.version}", f"activeProduct: {type(app.activeProduct).__name__}"]
    for name in sorted(dir(el)):
        obj = getattr(el, name)
        if isinstance(obj, type):
            out.append(f"{name}: " + ", ".join(m for m in dir(obj) if not m.startswith("_")))
    for cmd in ("Electron.help", "TextCommands.List"):
        try:
            txt = app.executeTextCommand(cmd)
            out.append(f"--- {cmd}\n" + "\n".join(l for l in txt.splitlines() if "lectron" in l or "ecad" in l.lower() or "3d" in l.lower()))
        except Exception as e:
            out.append(f"--- {cmd}: {e}")
    path = OUT_DIR / "api_dump.txt"
    OUT_DIR.mkdir(exist_ok=True)
    path.write_text("\n".join(out), encoding="utf-8")
    return f"Saved {path.name}"


REPO = "Moertel95/fusion-lcsc-import"


def _version(manifest_text):
    v = json.loads(manifest_text)["version"]
    return tuple(int(x) for x in v.split("."))


def check_update():
    """(installed, latest) versions from the manifest here and on GitHub."""
    import easyeda  # reuses its HTTPS helper (bundled certificates)
    here = _version((HERE / "LCSC_Import.manifest").read_text(encoding="utf-8"))
    remote = easyeda._get(f"https://raw.githubusercontent.com/{REPO}/main/LCSC_Import.manifest").decode("utf-8")
    return here, _version(remote)


def install_update():
    """Download main.zip from GitHub and overwrite the add-in files; library/ (user data) is never touched."""
    import io
    import zipfile
    import easyeda
    data = easyeda._get(f"https://codeload.github.com/{REPO}/zip/refs/heads/main")
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        root = z.namelist()[0].split("/")[0] + "/"
        for name in z.namelist():
            rel = name[len(root):]
            if not rel or rel.endswith("/") or rel.startswith(("library/", ".git")):
                continue
            target = (HERE / rel).resolve()
            if HERE.resolve() not in target.parents:  # zip-slip guard
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(z.read(name))


def _attrs(part):
    """Part attributes (falls back to the device technology, where imported LCSC/MPN live)."""
    out = {}
    for coll in (getattr(part.device.technologies.item(0), "attributes", None) if part.device and part.device.technologies.count else None,
                 part.attributes):
        for i in range(coll.count if coll else 0):
            a = coll.item(i)
            out[a.name.upper()] = a.value
    return out


def _mm(v):
    # shortcut: older API builds report Eagle internal units (1/320000 inch); real boards are < 10 m
    return v * 25.4 / 320000 if abs(v) > 10000 else v


def export_jlc():
    """BOM (and CPL when a board exists) in JLCPCB's CSV format, written to library/exports/."""
    import csv
    import adsk.electron as el
    prod = _app().activeProduct
    sch = el.Schematic.cast(prod) or (el.Board.cast(prod).linkedSchematic if el.Board.cast(prod) else None)
    brd = el.Board.cast(prod) or (sch.linkedBoard if sch else None)
    if not sch:
        return "Open a schematic or board first"
    groups, missing = {}, []
    for i in range(sch.parts.count):
        p = sch.parts.item(i)
        pkg = p.device.package if p.device else None
        if not pkg:  # supply symbols, frames
            continue
        a = _attrs(p)
        lcsc = a.get("LCSC") or a.get("LCSC PART #") or a.get("JLCPCB PART #") or ""
        if not lcsc:
            missing.append(p.name)
        key = (p.value or a.get("MPN", ""), pkg.name, lcsc)
        groups.setdefault(key, []).append(p.name)
    out = OUT_DIR / "exports"
    out.mkdir(parents=True, exist_ok=True)
    base = re.sub(r"[^\w\-]+", "_", _app().activeDocument.name) or "design"
    with open(out / f"{base}_BOM.csv", "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(["Comment", "Designator", "Footprint", "LCSC Part #"])
        for (comment, fp, lcsc), names in sorted(groups.items()):
            w.writerow([comment, ",".join(sorted(names)), fp, lcsc])
    msg = f"BOM: {len(groups)} lines"
    if brd:
        with open(out / f"{base}_CPL.csv", "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.writer(fh)
            w.writerow(["Designator", "Mid X", "Mid Y", "Layer", "Rotation"])
            for i in range(brd.elements.count):
                e = brd.elements.item(i)
                w.writerow([e.name, f"{_mm(e.x):.4f}mm", f"{_mm(e.y):.4f}mm",
                            "Bottom" if e.mirror else "Top", f"{e.angle % 360:g}"])
                if i == 0:
                    log3d(f"CPL first element raw x={e.x} y={e.y} angle={e.angle}")
        msg += " + CPL"
    if missing:
        msg += f" · no LCSC number: {', '.join(missing[:8])}{'…' if len(missing) > 8 else ''}"
    open_folder(out)
    return msg


def open_folder(path):
    path.mkdir(exist_ok=True)
    os.startfile(str(path)) if sys.platform == "win32" else os.system(f'open "{path}"')


class PaletteHandler(adsk.core.HTMLEventHandler):
    def notify(self, args):
        try:
            data = json.loads(args.data or "{}")
            if args.action == "import":
                results = do_import(data.get("ids", "").replace(",", " ").split())
                ok = [r for r in results if "error" not in r]
                if ok and _cached_cloud_ids():
                    try:
                        err = push_to_cloud(ok)
                    except Exception:
                        err = traceback.format_exc()
                    for r in ok:
                        r["cloud"], r["cloudMsg"] = err is None, err
                if data.get("place"):
                    for i, r in enumerate(x for x in results if "error" not in x):
                        r["placed"], r["placeMsg"] = place(r["name"], i)
                args.returnData = json.dumps({"results": results})
            elif args.action == "place":
                ok, msg = place(data["name"])
                args.returnData = json.dumps({"ok": ok, "msg": msg})
            elif args.action == "list":
                args.returnData = json.dumps({"parts": _conv().list_parts(OUT_DIR)})
            elif args.action == "attach3d":
                try:
                    ok, msg = attach_3d(data["package"])
                except Exception:
                    log3d(traceback.format_exc())
                    ok, msg = False, "Attach failed, see library/attach3d.log"
                args.returnData = json.dumps({"ok": ok, "msg": msg})
            elif args.action == "export_jlc":
                args.returnData = json.dumps({"msg": export_jlc()})
            elif args.action == "preview":
                import easyeda
                importlib_reload_easyeda()
                lcsc_id = data["id"].strip().upper()
                comp = easyeda.fetch_component(lcsc_id)
                args.returnData = json.dumps({"id": lcsc_id, "info": easyeda.info(comp),
                                              "package": easyeda.parse_footprint(comp)["name"],
                                              "svgs": easyeda.fetch_svgs(lcsc_id)})
            elif args.action == "diag":
                args.returnData = json.dumps({"msg": dump_api()})
            elif args.action == "delete":
                args.returnData = json.dumps({"msg": delete_part(data["name"])})
            elif args.action == "check_update":
                here, latest = check_update()
                args.returnData = json.dumps({"installed": ".".join(map(str, here)),
                                              "latest": ".".join(map(str, latest)),
                                              "available": latest > here})
            elif args.action == "install_update":
                install_update()
                args.returnData = json.dumps({"msg": "Updated - restart the add-in (Shift+S > Stop > Run)"})
            elif args.action == "open_folder":
                open_folder(OUT_DIR)
                args.returnData = "{}"
            elif args.action == "open_url":
                import webbrowser
                webbrowser.open(data["url"])
                args.returnData = "{}"
        except Exception:
            args.returnData = json.dumps({"error": traceback.format_exc()})


class ClosedHandler(adsk.core.UserInterfaceGeneralEventHandler):
    def notify(self, args):
        global _user_closed
        _user_closed = True


class WorkspaceHandler(adsk.core.WorkspaceEventHandler):
    def notify(self, args):
        if not _user_closed:
            show_palette()


class DocumentHandler(adsk.core.DocumentEventHandler):
    def notify(self, args):
        if not _user_closed:
            show_palette()


class SavedHandler(adsk.core.DocumentEventHandler):
    def notify(self, args):
        try:
            remember_if_ours(args.document)
            # a 3D package was just saved: the library now references it, so save the library too
            lib_doc = cloud_lib_doc(activate=False)
            if lib_doc and lib_doc is not True and lib_doc.isModified and args.document.name != lib_doc.name:
                lib_doc.save("LCSC Import: 3D model " + args.document.name)
                log3d(f"auto-saved library after {args.document.name}")
        except Exception:
            log3d("remember: " + traceback.format_exc())


class ShowHandler(adsk.core.CommandCreatedEventHandler):
    def notify(self, args):
        global _user_closed
        _user_closed = False
        show_palette()


def show_palette():
    ui = _app().userInterface
    pal = ui.palettes.itemById(PALETTE_ID)
    if not pal:
        url = (HERE / "palette.html").as_uri()
        pal = ui.palettes.add(PALETTE_ID, "LCSC Import", url, True, True, True, 340, 600)
        pal.dockingState = adsk.core.PaletteDockingStates.PaletteDockStateRight
        for event, h in ((pal.incomingFromHTML, PaletteHandler()), (pal.closed, ClosedHandler())):
            event.add(h)
            _handlers.append(h)
    pal.isVisible = True


def run(context):
    try:
        app = _app()
        ui = app.userInterface
        cmd = ui.commandDefinitions.itemById(CMD_ID) or ui.commandDefinitions.addButtonDefinition(
            CMD_ID, "LCSC Import", "Import an LCSC part: symbol, footprint, 3D model")
        h = ShowHandler()
        cmd.commandCreated.add(h)
        _handlers.append(h)
        # button in Utilities > Add-Ins panel so the palette can be reopened after closing
        panel = ui.allToolbarPanels.itemById("SolidScriptsAddinsPanel")
        if panel and not panel.controls.itemById(CMD_ID):
            panel.controls.addCommand(cmd)
        app.unregisterCustomEvent(FINISH_EVENT)
        for event, h in ((ui.workspaceActivated, WorkspaceHandler()), (app.documentActivated, DocumentHandler()),
                         (app.documentSaved, SavedHandler()),
                         (app.registerCustomEvent(FINISH_EVENT), FinishHandler())):
            event.add(h)
            _app_events.append((event, h))
        show_palette()
    except Exception:
        _app().userInterface.messageBox("LCSC Import:\n" + traceback.format_exc())


def stop(context):
    ui = _app().userInterface
    pal = ui.palettes.itemById(PALETTE_ID)
    if pal:
        pal.deleteMe()
    panel = ui.allToolbarPanels.itemById("SolidScriptsAddinsPanel")
    ctrl = panel and panel.controls.itemById(CMD_ID)
    if ctrl:
        ctrl.deleteMe()
    cmd = ui.commandDefinitions.itemById(CMD_ID)
    if cmd:
        cmd.deleteMe()
    for event, h in _app_events:
        event.remove(h)
    _app_events.clear()
    _handlers.clear()
    _app().unregisterCustomEvent(FINISH_EVENT)
