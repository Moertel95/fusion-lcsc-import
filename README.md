# LCSC Import for Autodesk Fusion

**English** | [Русский](README.ru.md)

A Fusion add-in that imports parts from [LCSC](https://www.lcsc.com) / EasyEDA by part number:
schematic symbol, footprint and 3D model, straight into a Fusion Electronics library.

Type `C2040`, press **Import**, and the part is in your library and (optionally) placed in the open schematic.

## Features
- Symbol, footprint and STEP model from LCSC/EasyEDA in one click
- Multi-unit symbols (FPGAs, multi-gate parts)
- Re-importing a part only updates it if something changed (`NEW` / `UPDATED` / `UNCHANGED`)
- One-click 3D: imports the STEP into Fusion's 3D package generator and attaches it to the footprint
- Docked palette that stays open while you switch between schematic and board
- Preview of symbol and footprint before importing (👁 button)
- **JLC BOM** export: BOM + CPL in JLCPCB's assembly format
- 3D models are saved automatically into `LCSC / CAD`
- Attributes for BOM: `LCSC`, `MPN`, `MANUFACTURER`, `DATASHEET`

## Install
1. Download or clone this repository: `git clone https://github.com/Moertel95/fusion-lcsc-import LCSC_Import` 
   Fusion requires the folder name to match the add-in, so if you download the ZIP, rename the extracted folder to `LCSC_Import`.
2. In Fusion press **Shift+S** → **Add-Ins** tab → **+** → *Script or add-in from device* → select the `LCSC_Import` folder.
3. Select **LCSC_Import** → **Run**, and tick **Run on Startup**.

The **LCSC Import** palette docks on the right. If you close it, reopen it from **Utilities → Add-Ins → LCSC Import**.
No Python install is needed; dependencies are bundled in `lib/`.

## Updates
The palette checks GitHub on start. When a new version is out, a green **Update** button appears next to the title:
click it, then restart the add-in (**Shift+S** → Stop → Run). Your `library/` folder is never touched.

## One-time setup: the LCSC library in Fusion
The add-in keeps all parts in one cloud library named **LCSC**. Fusion stores 3D models in the cloud,
so this library has to live in your Fusion project.

1. Open the **Data Panel** and go to **Default Project**.
2. Click **New Folder** and name it **`LCSC`**.
3. Inside the `LCSC` folder create another folder named **`CAD`**. All 3D models will be saved here.
4. In the palette import any part (e.g. `C2040`). The add-in creates `library/LCSC_import.lbr` on your disk.
5. Press **3D** on the part's card. Fusion opens the library (an *Untitled* tab) and the 3D package generator.
6. Save:
   - the **3D model** → into `Default Project / LCSC / CAD`;
   - the **library** (the *Untitled* tab) → **Save** into `Default Project / LCSC` with the name **`LCSC`**.

Final layout:
```
Default Project
└── LCSC
    ├── LCSC        ← the library (symbols, footprints, links to 3D models)
    └── CAD
        ├── LQFN-56_L7.0-W7.0-P0.4-EP
        ├── CONN-TH_XT30PW-M
        └── ...     ← one 3D model per package
```
The add-in remembers this library after you save it once and uses it from then on.

## Daily use
1. **Open the `LCSC` library** from the Data Panel (keep it open in a tab while you work).
2. Type one or more LCSC numbers (`C2040 C25804`) → **Import**.
   The part is added to the `LCSC` library automatically.
3. **3D** button on a card: attach the 3D model. The model is saved into `LCSC / CAD`
   and the library is saved for you.
4. **Place** button: put the part into the open schematic.
5. **✕** button (Library tab): delete a part. Click twice to confirm. It is removed from the local file and from the open `LCSC` library.

### JLCPCB assembly files
Open the schematic or board and click **JLC BOM**. `BOM.csv` and `CPL.csv` are written to `library/exports/`
(parts are grouped by value + footprint + LCSC number; parts without an LCSC number are listed in the message).

### Parts placed before their library update
A schematic only sees the version of the `LCSC` library it loaded. A part imported in the same session
is placed from the local file `LCSC_import` and has no 3D model on the board. To fix:
**Swap Libraries** → `LCSC_import` → `LCSC`.

## Files
| Path | What it is |
|---|---|
| `LCSC_Import.py` | the add-in (palette, Fusion integration) |
| `easyeda.py` | downloads and parses EasyEDA part data |
| `lcsc_convert.py` | EasyEDA → Eagle `.lbr` converter (also usable from the command line) |
| `palette.html` | the palette UI |
| `library/` | created at runtime: local staging library, downloaded STEP files, logs |
| `lib/` | bundled `certifi` (HTTPS certificates) |

## Known limitations
- Polygon SMD pads are imported as their bounding rectangle.
- Slotted holes are drilled round; add milling by hand.
- Bezier curves in symbols are approximated with straight lines.
- If a 3D model sits wrong on the footprint, fix it in the 3D package editor.

## License
[MIT](LICENSE). Bundles [certifi](https://github.com/certifi/python-certifi) (MPL-2.0) in `lib/` for HTTPS certificates.
LCSC and EasyEDA are trademarks of their respective owners; part data is downloaded from their public service.
