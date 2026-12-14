#!/usr/bin/env python3
"""Builds the RustGIS plugin registry: registry.json, the package index and new packages.

    python scripts/build.py            # build what changed, write dist/
    python scripts/build.py --check    # also fail on any problem (CI)
    python scripts/build.py --no-cache # ignore the published index (rebuild or reuse from R2)
    python scripts/build.py --inspect <checkout> <out> registry/<id>.json...
                                       # unpack the packages these entries point at, for review

Each plugin has an entry in registry/<id>.json:

- a plugin names its published package: {"id": ..., "source": {"url": "https://...rgplugin",
  "sha256": "..."}}; it is downloaded and checked against the hash. A process plugin
  ("runtime": "process", a program such as a Python script, not sandboxed) is listed this way
  only: its package holds its files, which are checked in place of a module.
- a process plugin that ships a program for each platform can name one package per platform:
  {"id": ..., "source": {"windows": {"url": ..., "sha256": ...}, "macos": {...}, "linux": {...}}}.
  Each is downloaded and checked like any other; they must be the same plugin (one plugin.json,
  but for `run`), and RustGIS downloads the one for the platform it runs on.
- the plugins in LEGACY_PATHS still name their folder here, {"id": ..., "path": "plugins/<dir>"},
  and are built from source with cargo, until they move to a repository of their own. No other
  plugin may: plugin source belongs in its own repository, and only registry entries here.

Packages are served from packages.rustgis.app (a Cloudflare R2 bucket) at <id>/<id>-<version>.rgplugin
(<id>/<id>-<version>-<platform>.rgplugin for a package per platform) and never change once published. So the build is incremental: the previous deploy's package
index (plugins.rustgis.app/packages.json) says what is published, and only plugins whose version
(or source) changed are built or downloaded. An in-repository plugin whose files changed without
a version bump is a problem. Without the index, packages already in the bucket are reused rather
than rebuilt. Output goes to dist/:

    dist/registry.json      what RustGIS lists (every plugin, with its package URL and SHA-256)
    dist/packages.json      the package index: each plugin's package, manifest and source hash
    dist/packages/<id>/...  the packages built or downloaded by this run (to upload)
    dist/new.txt            their paths, relative to dist/packages

Everything users see (name, version, description, permissions...) comes from the package's
plugin.json, so it can't disagree with what is installed.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
import zlib
from collections import Counter
from pathlib import Path

if sys.version_info < (3, 11):
    sys.exit("scripts/build.py needs Python 3.11 or later (for tomllib)")
import tomllib

ROOT = Path(__file__).resolve().parent.parent
# Where packages are served (the R2 bucket's domain), and the previous deploy's package index.
PACKAGES_URL = "https://packages.rustgis.app"
INDEX_URL = "https://plugins.rustgis.app/packages.json"
DIST = ROOT / "dist"
TARGET = ROOT / "target" / "wasm32-unknown-unknown" / "release"
# Plugins still built from a folder in plugins/. None is left: every plugin is listed by 'source',
# from a release of its own repository, and nothing is added here.
LEGACY_PATHS: set[str] = set()

ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
# Versions name objects in the bucket, so only safe characters: 1.2.3, 1.2.3-beta.1, 1.2.3+build.5.
VERSION_RE = re.compile(r"^\d+(\.\d+){0,2}([-+][0-9A-Za-z]+(\.[0-9A-Za-z]+)*)*$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
PERMISSIONS = {"edit", "files", "network"}
PARAM_KINDS = {"layer", "vectorLayer", "polygonLayer", "pointLayer", "field", "numericField", "number", "text", "choice", "bool", "file", "folder"}
# RustGIS's (crates/plugins/src/panel.rs, KINDS): a form since #1539, a pick since #1643.
PANEL_KINDS = {"text", "checkbox", "slider", "button", "tree", "form", "choice", "tabs", "date", "range", "pick"}
# A tab row is a dropdown drawn as tabs (panel.rs: options, default and value as a choice's).
CHOICE_KINDS = {"choice", "tabs"}
# What a pick asks for on the map: a point (when unset) or a box.
PICK_SHAPES = {"point", "box"}
# A dropdown's (choice's) most options, and the longest option id.
PANEL_CHOICES = 1_000
# The largest plugin.json RustGIS reads.
MANIFEST_MAX = 512 * 1024
PANEL_OPTION_ID = 200
# RustGIS's panel limits (crates/plugins/src/panel.rs).
PANEL_TITLE = 48
PANEL_DECLARED = 2_000
SLIDER_LIMIT = 1_000_000_000
EXTENSION_RE = re.compile(r"[A-Za-z0-9]{1,16}")
CATEGORIES = {
    "Analysis", "Basemaps", "Cartography", "Data", "Editing", "Example", "Hydrology", "Imagery",
    "Raster", "Sampling", "Terrain", "Utilities", "Vector", "Visualization",
}
MAX_PACKAGE = 64 * 1024 * 1024
# What RustGIS takes in a process plugin's package: files, unpacked size, `run` arguments.
MAX_ENTRIES = 4096
MAX_UNPACKED = 1024 * 1024 * 1024
MAX_RUN_ARGS = 64
MAX_TEXT = 2000
RUN_PLATFORMS = ("windows", "macos", "linux", "default")
# The platforms an entry can name a package for (RustGIS's registry.rs PLATFORMS).
PACKAGE_PLATFORMS = ("windows", "macos", "linux")
PYTHON_VERSION_RE = re.compile(r"3\.\d{1,3}(\.\d{1,3})?", re.ASCII)
# The programs RustGIS swaps for the plugin's own environment's interpreter.
PYTHONS = {"python", "python3", "python.exe"}
# RustGIS's own tabs: a plugin's tab can't take their names.
RESERVED_TABS = {
    "project", "map", "insert", "analysis", "view", "edit", "imagery", "share", "plugins", "help",
    "feature layer", "labeling", "data", "raster layer", "raster data", "layout",
}
# A fixed timestamp keeps packages byte-for-byte reproducible.
ZIP_TIME = (2026, 1, 1, 0, 0, 0)

problems: list[str] = []


def listing_i18n(manifest: dict) -> dict:
    """The translations of a plugin's name and description, for its registry entry.

    The Plugin Manager lists plugins in the interface language before they're installed, so
    the entry carries these two strings from the manifest's `i18n`. Keep it in step with
    `preview.py`'s copy: CI checks the two scripts build the same entry.

    Args:
        manifest: The package's plugin.json.

    Returns:
        `{lang: {english: translation}}` for the languages that translate either string.
    """
    tables = manifest.get("i18n")
    out: dict = {}
    for lang, table in sorted(tables.items()) if isinstance(tables, dict) else []:
        if not isinstance(table, dict):
            continue
        keep = {k: v for k in (manifest.get("name"), manifest.get("description")) if isinstance(k, str) and isinstance(v := table.get(k), str) and v.strip()}
        if keep:
            out[lang] = keep
    return out


def runtime_fields(manifest: dict) -> dict:
    """What a registry entry says about how the plugin runs: nothing for a WebAssembly plugin.

    A process plugin's entry says `"runtime": "process"` (not sandboxed; the desktop and the
    command line only), and `"python": "<version>"` when RustGIS makes it a Python environment.
    Keep it in step with `preview.py`'s copy: CI checks the two scripts build the same entry.

    Args:
        manifest: The package's plugin.json.

    Returns:
        The fields to add to the entry.
    """
    if manifest.get("runtime") != "process":
        return {}
    out: dict = {"runtime": "process"}
    py = manifest.get("python")
    if isinstance(py, dict):
        out["python"] = str(py.get("version", "3.12"))
    return out


def problem(msg: str) -> None:
    problems.append(msg)
    print(f"error: {msg}", file=sys.stderr)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------------------------
# WebAssembly checks: the exports RustGIS needs, and no imports it doesn't provide.


def leb(data: bytes, i: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        b = data[i]
        i += 1
        result |= (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            return result, i


def wasm_interface(data: bytes) -> tuple[set[str], list[str]]:
    """Returns (exports, imports as 'module.name') of a WebAssembly module."""
    if data[:4] != b"\0asm":
        raise ValueError("not a WebAssembly module")
    i, exports, imports = 8, set(), []

    def name(i: int) -> tuple[str, int]:
        n, i = leb(data, i)
        return data[i : i + n].decode("utf-8", "replace"), i + n

    while i < len(data):
        sid = data[i]
        size, i = leb(data, i + 1)
        end = i + size
        if sid == 2:  # imports
            count, j = leb(data, i)
            for _ in range(count):
                mod, j = name(j)
                nm, j = name(j)
                kind = data[j]
                j += 1
                imports.append(f"{mod}.{nm}")
                if kind == 0:  # function: type index
                    _, j = leb(data, j)
                elif kind == 1:  # table: reftype + limits
                    j += 1
                    flags, j = leb(data, j)
                    _, j = leb(data, j)
                    if flags & 1:
                        _, j = leb(data, j)
                elif kind == 2:  # memory: limits
                    flags, j = leb(data, j)
                    _, j = leb(data, j)
                    if flags & 1:
                        _, j = leb(data, j)
                elif kind == 3:  # global: type + mutability
                    j += 2
                else:
                    break
        elif sid == 7:  # exports
            count, j = leb(data, i)
            for _ in range(count):
                nm, j = name(j)
                j += 1
                _, j = leb(data, j)
                exports.add(nm)
        i = end
    return exports, imports


def wasm_data(data: bytes) -> bytes:
    """Returns the bytes of a WebAssembly module's data segments (its string literals), joined."""
    if data[:4] != b"\0asm":
        raise ValueError("not a WebAssembly module")
    i, out = 8, []
    while i < len(data):
        sid = data[i]
        size, i = leb(data, i + 1)
        end = i + size
        if sid == 11:  # data
            count, j = leb(data, i)
            for _ in range(count):
                flags, j = leb(data, j)
                if flags == 2:  # explicit memory index
                    _, j = leb(data, j)
                if flags in (0, 2):  # offset expression: constants, globals and arithmetic, then end
                    while data[j] != 0x0B:
                        op = data[j]
                        j += 1
                        if op in (0x23, 0x41, 0x42):  # global.get, i32.const, i64.const
                            _, j = leb(data, j)
                        elif op not in (0x6A, 0x6B, 0x6C, 0x7C, 0x7D, 0x7E):  # i32/i64 add, sub, mul
                            raise ValueError(f"unsupported data segment offset instruction 0x{op:02x}")
                    j += 1
                elif flags != 1:
                    raise ValueError(f"unknown data segment kind {flags}")
                n, j = leb(data, j)
                out.append(data[j : j + n])
                j += n
        i = end
    return b"\0".join(out)


COMMANDS = ROOT / "scripts" / "rustgis-commands.txt"
URL_RE = re.compile(rb"https?://[!#-~]{3,}")


MAX_URLS = 100


def module_strings(data: bytes, known: list[str]) -> tuple[list[str], list[str], int]:
    """Returns (the RustGIS command ids, the URLs, how many URLs in all) a module's data segments
    name. Rust packs its string literals end to end with no separator, so an id counts where no
    longer known id starts at the same place (`layer.addData` hides `layer.add` there), and a URL
    may run into the string after it."""
    seg = wasm_data(data)
    longer = {cid: [k.encode() for k in known if k != cid and k.startswith(cid)] for cid in known}
    found = set()
    for cid in known:
        # Bounded, so a module repeating a longer id can't make the scan crawl; one that hits the
        # bound counts as naming the id, so the repeats can't hide it either.
        at, tries = seg.find(cid.encode()), 0
        while at != -1:
            if tries == 1000 or not any(seg.startswith(k, at) for k in longer[cid]):
                found.add(cid)
                break
            at, tries = seg.find(cid.encode(), at + 1), tries + 1
    urls = sorted({m.group().decode("ascii")[:200] for m in URL_RE.finditer(seg)})
    return sorted(found), urls[:MAX_URLS], len(urls)


def known_commands() -> list[str]:
    try:
        lines = COMMANDS.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    # A one-word id (`identify`) matches ordinary text too often to say anything.
    stripped = (ln.strip() for ln in lines)
    return [ln for ln in stripped if "." in ln and not ln.startswith("#")]


# --------------------------------------------------------------------------------------------
# Manifests and packages


def check_manifest(m: dict, where: str) -> None:
    for key in ("id", "name", "version"):
        if not isinstance(m.get(key), str) or not m[key].strip():
            problem(f"{where}: plugin.json needs '{key}'")
    if not ID_RE.match(m.get("id", "")):
        problem(f"{where}: id must be lower-case letters, digits and hyphens")
    if not VERSION_RE.match(m.get("version", "")):
        problem(f"{where}: version must look like 1.0.0")
    if m.get("abi", 1) != 1:
        problem(f"{where}: abi must be 1")
    for p in m.get("permissions", []):
        if p not in PERMISSIONS:
            problem(f"{where}: unknown permission '{p}'")
    if m.get("homepage") and not str(m["homepage"]).startswith("https://"):
        problem(f"{where}: homepage must be an https:// address")
    if not m.get("commands") and not m.get("tools"):
        problem(f"{where}: the plugin adds no commands and no tools")
    runtime = m.get("runtime", "wasm")
    if runtime not in ("wasm", "process"):
        problem(f"{where}: runtime must be 'wasm' (the default) or 'process'")
    if runtime != "process" and ("run" in m or "python" in m):
        problem(f"{where}: 'run' and 'python' are for process plugins (\"runtime\": \"process\")")
    if runtime == "process" and "entry" in m:
        problem(f"{where}: a process plugin has no 'entry' (it names its program in 'run')")
    for c in m.get("commands", []):
        if not ID_RE.match(c.get("id", "")) or not c.get("label"):
            problem(f"{where}: command {c.get('id')!r} needs a valid id and a label")
    for t in m.get("tools", []):
        if not ID_RE.match(t.get("id", "")) or not t.get("name"):
            problem(f"{where}: tool {t.get('id')!r} needs a valid id and a name")
        for p in t.get("params", []):
            if p.get("kind") not in PARAM_KINDS:
                problem(f"{where}: tool {t.get('id')}: parameter {p.get('name')!r} has unknown kind {p.get('kind')!r}")
            # Match RustGIS 0.11's process-only folder picker and files permission.
            kind = p.get("kind")
            if kind in ("file", "folder") and "files" not in m.get("permissions", []):
                problem(f"{where}: tool {t.get('id')}: {kind} parameter {p.get('name')!r} needs the 'files' permission")
            if kind == "folder" and (runtime != "process" or p.get("mode", "contents") != "contents"):
                problem(f"{where}: tool {t.get('id')}: folder parameter {p.get('name')!r} requires a process plugin and no file mode")
            exts = p.get("extensions", [])
            if not isinstance(exts, list) or len(exts) > 16 or not all(isinstance(e, str) and EXTENSION_RE.fullmatch(e) for e in exts):
                problem(f"{where}: tool {t.get('id')}: parameter {p.get('name')!r} has invalid extensions (letters and digits, no dot)")


def check_tab(m: dict, where: str) -> None:
    """Checks a manifest's own ribbon tab: its label and that every item names a command or tool.

    Args:
        m: The manifest.
        where: Where it came from, for messages.
    """
    tab = m.get("tab")
    if tab is None:
        return
    if not isinstance(tab, dict):
        problem(f"{where}: tab must be an object")
        return
    label = str(tab.get("label", "")).strip()
    if not label or len(label) > 32 or "\n" in label:
        problem(f"{where}: the tab's label must be one line of 1 to 32 characters")
    if label.lower() in RESERVED_TABS:
        problem(f"{where}: the tab can't be called '{label}', the name of one of RustGIS's tabs")
    commands = {c.get("id") for c in m.get("commands", [])}
    tools = {t.get("id") for t in m.get("tools", [])}

    def entry(e: object) -> None:
        ok = isinstance(e, str) and (
            e[5:] in tools if e.startswith("tool:") else e in commands or (e == "panel" and isinstance(m.get("panel"), dict))
        )
        if not ok:
            problem(f"{where}: the tab names {e!r}, which isn't one of the plugin's commands or tools (tool:<id>) or its panel")

    groups = tab.get("groups") or []
    if not 1 <= len(groups) <= 8:
        problem(f"{where}: the tab needs 1 to 8 groups")
    for g in groups:
        items = g.get("items") or []
        if not g.get("label") or not 1 <= len(items) <= 16:
            problem(f"{where}: tab group {g.get('label')!r} needs a label and 1 to 16 items")
        for item in items:
            if isinstance(item, dict):
                if not item.get("menu") or not 1 <= len(item.get("items") or []) <= 32:
                    problem(f"{where}: menu {item.get('menu')!r} needs a label and 1 to 32 items")
                for e in item.get("items") or []:
                    entry(e)
            else:
                entry(item)


def check_panel(m: dict, where: str) -> None:
    """Checks a manifest's panel as RustGIS does when it loads the plugin (`PanelDecl::validate`):
    its title, its widgets' kinds, ids, fields and slider ranges, and that the widgets and the
    state name the plugin's own commands.

    Args:
        m: The manifest.
        where: Where it came from, for messages.
    """
    panel = m.get("panel")
    if panel is None:
        return
    if not isinstance(panel, dict):
        problem(f"{where}: panel must be an object")
        return
    title = panel.get("title")
    if not isinstance(title, str) or not 1 <= len(title.strip()) <= PANEL_TITLE or "\n" in title.strip():
        problem(f"{where}: the panel's title must be one line of 1 to {PANEL_TITLE} characters")
    for key in ("help", "icon"):
        if not isinstance(panel.get(key, ""), str) or len(panel.get(key, "")) > PANEL_DECLARED:
            problem(f"{where}: the panel's {key} must be text of at most {PANEL_DECLARED} characters")
    listed = m.get("commands", [])
    commands = {c.get("id") for c in listed if isinstance(c, dict)} if isinstance(listed, list) else set()
    if "panel" in commands:
        problem(f"{where}: a plugin with a panel can't have a command called 'panel'")
    if "state" in panel and not (isinstance(panel["state"], str) and panel["state"] in commands):
        problem(f"{where}: the panel's state {panel['state']!r} isn't one of the plugin's commands")
    items = panel.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= 32:
        problem(f"{where}: the panel needs 1 to 32 items")
        return
    seen: set[str] = set()
    for item in items:
        kind = item.get("kind") if isinstance(item, dict) else None
        if not isinstance(kind, str) or kind not in PANEL_KINDS:
            problem(f"{where}: panel item {item!r} has unknown kind {kind!r}")
            continue
        command = item.get("command")
        if (kind == "button" or command is not None) and not (isinstance(command, str) and (command in commands or (kind == "form" and command == ""))):
            problem(f"{where}: panel {kind} {item.get('id', command)!r} runs {command!r}, which isn't one of the plugin's commands")
            continue
        widget = item.get("id", command if kind == "button" else None)
        if not isinstance(widget, str) or not (ID_RE.fullmatch(widget) if kind == "form" else ID_RE.match(widget)):
            problem(f"{where}: panel {kind} {widget!r} needs a valid id")
        elif widget in seen:
            problem(f"{where}: two panel widgets have the id {widget!r} (a button's id is its command's unless it has one of its own)")
        else:
            seen.add(widget)
        check_panel_item(item, kind, f"{where}: panel {kind} {widget!r}")


def whole(v: object) -> int | None:
    """A whole number from an integer or a float with no fraction, as RustGIS reads one."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v.is_integer() and abs(v) <= SLIDER_LIMIT:
        return int(v)
    return None


def panel_date(s: object) -> bool:
    """Whether `s` is a real date written YYYY-MM-DD (years 1 to 9999), as RustGIS reads one."""
    # ASCII digits only: `\d` would take other scripts' digits, which RustGIS refuses.
    if not isinstance(s, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", s):
        return False
    y, m, d = int(s[:4]), int(s[5:7]), int(s[8:])
    if y < 1 or not 1 <= m <= 12:
        return False
    leap = (y % 4 == 0 and y % 100 != 0) or y % 400 == 0
    days = [31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]
    return 1 <= d <= days


def check_panel_item(item: dict, kind: str, where: str) -> None:
    """Checks a panel widget's fields: which kinds take which, a slider's or a range's ends and
    default, a dropdown's options, a date's default, a tree's search and a pick's shape.

    Args:
        item: The widget, an object with a known `kind`.
        kind: Its kind.
        where: The widget, for messages.
    """
    for key in ("label", "help", "text"):
        if not isinstance(item.get(key, ""), str) or len(item.get(key, "")) > PANEL_DECLARED:
            problem(f"{where}: {key} must be text of at most {PANEL_DECLARED} characters")
            return
    if kind == "form" and (not isinstance(item.get("shape", ""), str) or item.get("shape", "")):
        problem(f"{where}: shape is for picks")
    if kind == "form":
        # Forms declare no static fields or defaults; fields arrive in command replies.
        if "command" in item and not isinstance(item["command"], str):
            problem(f"{where}: command must be text")
        for key in ("min", "max"):
            if type(item.get(key, 0)) is not int or item.get(key, 0) != 0:
                problem(f"{where}: {key} must be zero for a form")
        for key in ("steps", "search"):
            if item.get(key, False) is not False:
                problem(f"{where}: {key} must be false for a form")
        if item.get("options", []) != [] or not isinstance(item.get("options", []), list):
            problem(f"{where}: options are for dropdowns (choice)")
        if item.get("default") is not None:
            problem(f"{where}: a form has no declared default")
        if item.get("text", ""):
            problem(f"{where}: text is for texts")
        return
    if kind == "text" and item.get("command"):
        problem(f"{where}: a text runs no command")
    if kind == "checkbox" and not item.get("label", "").strip():
        problem(f"{where}: a checkbox needs a label")
    if kind == "pick" and not item.get("label", "").strip() and not item.get("command"):
        problem(f"{where}: a pick needs a label or a command")
    shape = item.get("shape", "")
    if not isinstance(shape, str):
        problem(f"{where}: shape is text, a pick's point or box")
    elif kind == "pick" and shape and shape not in PICK_SHAPES:
        problem(f"{where}: a pick's shape {shape!r} isn't point or box")
    elif kind != "pick" and shape:
        problem(f"{where}: shape is for picks")
    if kind != "text" and item.get("text"):
        problem(f"{where}: text is for texts")
    if not isinstance(item.get("search", False), bool):
        problem(f"{where}: search is true or false")
    elif kind != "tree" and item.get("search", False):
        problem(f"{where}: search is for trees")
    options = item.get("options", [])
    if kind not in CHOICE_KINDS and "options" in item:
        problem(f"{where}: options are for dropdowns and tab rows (choice, tabs)")
    ids: list[str] = []
    if kind in CHOICE_KINDS:
        if not isinstance(options, list) or len(options) > PANEL_CHOICES:
            problem(f"{where}: a dropdown's options are a list of at most {PANEL_CHOICES:,}")
            return
        for o in options:
            oid = o.get("id") if isinstance(o, dict) else None
            if not isinstance(oid, str) or not 1 <= len(oid) <= PANEL_OPTION_ID or oid in ids:
                problem(f"{where}: each option is an object with a unique id of 1 to {PANEL_OPTION_ID} characters")
                return
            if not isinstance(o.get("label", ""), (str, type(None))):
                problem(f"{where}: an option's label is text")
            ids.append(oid)
    lo, hi = item.get("min", 0), item.get("max", 0)
    if kind not in ("slider", "range"):
        if lo != 0 or hi != 0 or item.get("steps", False):
            problem(f"{where}: min, max and steps are for sliders and ranges")
        if "default" not in item:
            return
        default = item["default"]
        if kind == "checkbox" and not isinstance(default, bool):
            problem(f"{where}: a checkbox's default is true or false")
        elif kind in CHOICE_KINDS and default not in ids:
            problem(f"{where}: a dropdown's default is the id of one of its options")
        elif kind == "date" and not panel_date(default):
            problem(f"{where}: a date's default is a date written YYYY-MM-DD")
        elif kind not in ("checkbox", "date") and kind not in CHOICE_KINDS:
            problem(f"{where}: only checkboxes, sliders, ranges, dropdowns and dates have a default")
        return
    if not isinstance(item.get("steps", False), bool):
        problem(f"{where}: steps is true or false")
    if isinstance(lo, bool) or isinstance(hi, bool) or not isinstance(lo, int) or not isinstance(hi, int):
        problem(f"{where}: a slider's or a range's min and max are whole numbers")
        return
    if lo > hi or lo < -SLIDER_LIMIT or hi > SLIDER_LIMIT:
        problem(f"{where}: a slider's or a range's min must not be above its max, both within ±{SLIDER_LIMIT:,}")
    if "default" in item and kind == "slider":
        v = whole(item["default"])
        if v is None or not lo <= v <= hi:
            problem(f"{where}: a slider's default is a whole number from min to max")
    elif "default" in item:
        d = item["default"]
        pair = [whole(v) for v in d] if isinstance(d, list) and len(d) == 2 else None
        if pair is None or None in pair or not lo <= pair[0] <= pair[1] <= hi:
            problem(f"{where}: a range's default is [low, high], whole numbers from min to max, low first")


def check_module(wasm: bytes, where: str) -> None:
    try:
        exports, imports = wasm_interface(wasm)
    except (ValueError, IndexError) as e:
        problem(f"{where}: unreadable module: {e}")
        return
    for e in ("memory", "rustgis_alloc", "rustgis_call"):
        if e not in exports:
            problem(f"{where}: the module doesn't export '{e}' (build it with the rustgis-plugin SDK)")
    for imp in imports:
        if imp not in ("rustgis.call", "rustgis.result", "rustgis.log"):
            problem(f"{where}: the module imports '{imp}', which RustGIS doesn't provide")


def package(manifest_path: Path, wasm: bytes) -> bytes:
    """A reproducible .rgplugin: plugin.json, the module and the README, in a fixed order."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        files = [("plugin.json", manifest_path.read_bytes())]
        manifest = json.loads(files[0][1])
        files.append((manifest.get("entry", "plugin.wasm"), wasm))
        readme = manifest_path.parent / "README.md"
        if readme.is_file():
            files.append(("README.md", readme.read_bytes()))
        for name, data in files:
            info = zipfile.ZipInfo(name, ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            z.writestr(info, data)
    return buf.getvalue()


def read_package(data: bytes, where: str) -> tuple[dict, bytes] | None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = z.namelist()
            root = "" if "plugin.json" in names else next((n[: -len("plugin.json")] for n in names if n.endswith("/plugin.json")), None)
            if root is None:
                problem(f"{where}: the package has no plugin.json")
                return None
            # RustGIS reads at most 512 KiB of plugin.json (a dropdown's options can grow it).
            if z.getinfo(root + "plugin.json").file_size > MANIFEST_MAX:
                problem(f"{where}: plugin.json is larger than {MANIFEST_MAX // 1024} KiB, which RustGIS refuses")
                return None
            manifest = json.loads(z.read(root + "plugin.json"))
            # A process plugin has no module: its files are checked by check_process().
            if isinstance(manifest, dict) and manifest.get("runtime") == "process":
                return manifest, b""
            wasm = z.read(root + manifest.get("entry", "plugin.wasm"))
            return manifest, wasm
    except (zipfile.BadZipFile, KeyError, json.JSONDecodeError) as e:
        problem(f"{where}: unreadable package: {e}")
        return None


def valid_path(s: object) -> bool:
    """Whether `s` is a path inside a package as RustGIS takes one: relative, forward slashes, no `..`.

    Args:
        s: The path, from a manifest.

    Returns:
        True when it is one.
    """
    return (
        isinstance(s, str)
        and 0 < len(s) <= 256
        and not s.startswith("/")
        and "\\" not in s
        and ":" not in s
        and all(seg not in ("", ".", "..") for seg in s.split("/"))
    )


def executable(info: zipfile.ZipInfo) -> bool:
    """Whether a package file is executable once unpacked (RustGIS keeps Unix file modes).

    Args:
        info: The file's entry in the package.

    Returns:
        True when it was packed from Unix with an execute bit.
    """
    return info.create_system == 3 and bool((info.external_attr >> 16) & 0o111)


def python_script(args: list[str]) -> str | None:
    """The script a Python interpreter is given in `args` (its arguments), if any.

    Args:
        args: The interpreter's arguments, from `run`.

    Returns:
        The first argument that isn't an option, or None when there is none or the interpreter
        runs a module or a command instead (`-m`, `-c`, also in a cluster of short options).
    """
    skip = False
    for a in args:
        if skip:
            skip = False
        elif a.startswith(("-W", "-X")) or a == "--check-hash-based-pycs":
            # An option with a value, attached (`-Wignore`, `-Xutf8`) or next (`-W ignore`).
            skip = a in ("-W", "-X", "--check-hash-based-pycs")
        elif a.startswith("-") and not a.startswith("--") and ("m" in a or "c" in a):
            # A module or a command (`-m pkg`, `-um pkg`, `-c code`), or a short option cluster
            # that may hold one: nothing to check. (Long options, `--check-hash-based-pycs`, are
            # skipped below.)
            return None
        elif a == "-" or not a.startswith("-"):
            return None if a == "-" else a
    return None


def check_process(data: bytes, m: dict, where: str) -> None:
    """Checks a process plugin's package: its files, its `run` and its `python` environment.

    RustGIS unpacks the package and starts `run` in that folder, so a program named by a
    relative path (and the script a Python interpreter is given) must be in the package, and
    the requirements file of `python` too.

    Args:
        data: The package's bytes.
        m: Its plugin.json.
        where: Where it came from, for messages.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            infos = z.infolist()
    except zipfile.BadZipFile as e:
        problem(f"{where}: unreadable package: {e}")
        return
    if len(infos) > MAX_ENTRIES:
        problem(f"{where}: the package has more than {MAX_ENTRIES} files")
    if sum(i.file_size for i in infos) > MAX_UNPACKED:
        problem(f"{where}: the package unpacks to more than {MAX_UNPACKED >> 20} MB")
    for i in infos:
        n = i.filename
        if n.startswith("/") or re.match(r"^[A-Za-z]:", n) or ".." in n.replace("\\", "/").split("/"):
            problem(f"{where}: the package has an unsafe path: {n}")
    names = [i.filename for i in infos]
    root = "" if "plugin.json" in names else next((n[: -len("plugin.json")] for n in names if n.endswith("/plugin.json")), "")
    files = {i.filename[len(root) :]: i for i in infos if i.filename.startswith(root) and not i.is_dir()}
    # Two entries by one name: which one RustGIS unpacks last isn't what a reviewer reads.
    for n in sorted(n for n, k in Counter(names).items() if k > 1):
        problem(f"{where}: the package holds {n} more than once")

    run = m.get("run")
    if isinstance(run, list):
        argvs = {"": run}
    elif isinstance(run, dict) and run and set(run) <= set(RUN_PLATFORMS):
        argvs = dict(run)
    else:
        problem(f"{where}: a process plugin needs 'run': its program and arguments (a list of strings), or an object of them by platform ({', '.join(RUN_PLATFORMS)})")
        argvs = {}
    for platform, argv in argvs.items():
        key = f"run.{platform}" if platform else "run"
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv) or not argv[0].strip():
            problem(f"{where}: '{key}' must be a program and its arguments, a list of strings")
            continue
        if len(argv) > MAX_RUN_ARGS or any(len(a) > MAX_TEXT or "\0" in a for a in argv):
            problem(f"{where}: '{key}' must be a program and at most {MAX_RUN_ARGS - 1} arguments of at most {MAX_TEXT} characters")
        prog = argv[0]
        if prog.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", prog):
            problem(f"{where}: '{key}' names '{prog}': a listed plugin runs a program in its package or one on PATH, not a full path")
        elif "/" in prog or "\\" in prog:
            # Relative to the plugin's folder, where RustGIS starts it: `./run.sh` is `run.sh`.
            prog = prog.removeprefix("./")
            if not valid_path(prog):
                problem(f"{where}: '{key}' names '{prog}': a program in the package needs forward slashes and no '..'")
            elif prog not in files:
                problem(f"{where}: '{key}' runs {prog}, which isn't in the package")
            elif platform != "windows" and not prog.lower().endswith((".exe", ".bat", ".cmd")) and not executable(files[prog]):
                problem(f"{where}: {prog} isn't executable in the package (pack it with its Unix file mode, as zip does on Linux and macOS)")
        elif prog in PYTHONS and (script := python_script(argv[1:])) is not None:
            # The script the interpreter runs, in the plugin's folder.
            if not valid_path(script.removeprefix("./")) or script.removeprefix("./") not in files:
                problem(f"{where}: '{key}' runs {script}, which isn't in the package")

    py = m.get("python")
    if py is None:
        return
    if not isinstance(py, dict):
        problem(f"{where}: python must be an object: {{\"version\": \"3.12\", \"requirements\": \"requirements.txt\"}}")
        return
    version = py.get("version", "3.12")
    if not isinstance(version, str) or not PYTHON_VERSION_RE.fullmatch(version):
        problem(f"{where}: python.version must look like 3.12 or 3.12.4")
    req = py.get("requirements", "")
    if not isinstance(req, str):
        problem(f"{where}: python.requirements must be the name of a requirements file in the package")
    elif req and (not valid_path(req) or req not in files):
        problem(f"{where}: python.requirements names {req!r}, which isn't a file in the package")
    # RustGIS runs the environment's interpreter in place of `python` in `run`, and only there.
    if argvs and not any(isinstance(a, list) and a and a[0] in PYTHONS for a in argvs.values()):
        problem(f"{where}: the plugin declares a Python environment but 'run' doesn't start python, its interpreter")


def package_file(pid: str, version: str, platform: str | None = None) -> str:
    """A package's file name in the bucket.

    Args:
        pid: The plugin's id.
        version: Its version.
        platform: The platform the package is for, or None for a plugin's only package.

    Returns:
        `<id>-<version>.rgplugin`, or `<id>-<version>-<platform>.rgplugin`.
    """
    return f"{pid}-{version}-{platform}.rgplugin" if platform else f"{pid}-{version}.rgplugin"


def runs_on(manifest: dict, platform: str) -> bool:
    """Whether a process plugin's `run` gives a program for a platform.

    Args:
        manifest: The package's plugin.json.
        platform: One of PACKAGE_PLATFORMS.

    Returns:
        True when `run` is one program for every platform, or names this one (or `default`).
    """
    run = manifest.get("run")
    return isinstance(run, list) or (isinstance(run, dict) and bool(run.get(platform) or run.get("default")))


def package_name(folder: Path) -> str:
    """The cargo package name of an in-repository plugin (for `cargo build -p`)."""
    return tomllib.loads((folder / "Cargo.toml").read_text(encoding="utf-8"))["package"]["name"]


def crate_name(folder: Path) -> str:
    """The plugin's crate name, which names its .wasm file."""
    return package_name(folder).replace("-", "_")


def download(url: str) -> bytes:
    if not url.startswith("https://"):
        raise ValueError("source urls must be https://")
    req = urllib.request.Request(url, headers={"User-Agent": "rustgis-plugins-registry"})
    with urllib.request.urlopen(req, timeout=120) as r:
        data = r.read(MAX_PACKAGE + 1)
    if len(data) > MAX_PACKAGE:
        raise ValueError("the package is larger than 64 MB")
    return data


# --------------------------------------------------------------------------------------------


def tree_hash(folder: Path) -> str:
    """Hashes an in-repository plugin's files (its source, manifest and README), so a change
    without a version bump can be caught. Only the plugin's own folder counts: a change to the
    shared SDK, the workspace lockfile or the toolchain doesn't republish existing versions.

    Args:
        folder: The plugin's folder.

    Returns:
        The lower-case hex SHA-256 over every file's relative path and contents.
    """
    h = hashlib.sha256()
    # The files git tracks (no build output, editor backups or links to elsewhere); every file
    # when this isn't a git checkout.
    try:
        out = subprocess.run(["git", "ls-files", "-z", "--", "."], cwd=folder, capture_output=True, check=True).stdout
        files = sorted(folder / f for f in out.decode().split("\0") if f)
    except (OSError, subprocess.CalledProcessError):
        files = sorted(p for p in folder.rglob("*") if p.is_file() and p.relative_to(folder).parts[0] != "target")
    for f in files:
        if not f.is_file() or f.is_symlink():
            continue
        h.update(f.relative_to(folder).as_posix().encode() + b"\0")
        h.update(hashlib.sha256(f.read_bytes()).digest())
    return h.hexdigest()


MAX_INDEX = 256 * 1024 * 1024


def load_index(source: str | None) -> dict:
    """Reads the previous deploy's package index.

    Only a missing index (404: the first deploy) means "no index". Any other failure (network,
    timeout, a truncated or malformed file) is a problem, because without the index the check
    that in-repository plugins bumped their version can't run.

    Args:
        source: A URL or a file path, or None for no index.

    Returns:
        The index's plugins by id (empty when there is none or it can't be read).
    """
    if not source:
        return {}
    try:
        if source.startswith("https://"):
            req = urllib.request.Request(f"{source}?{time.time_ns()}", headers={"User-Agent": "rustgis-plugins-registry", "Cache-Control": "no-cache"})
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read(MAX_INDEX + 1)
        else:
            raw = Path(source).read_bytes()
        if len(raw) > MAX_INDEX:
            raise ValueError(f"larger than {MAX_INDEX // (1024 * 1024)} MB")
        data = json.loads(raw)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            print("note: no package index yet (first deploy); reusing packages already in the bucket", file=sys.stderr)
            return {}
        problem(f"the package index {source} couldn't be read ({e}); rerun once it is reachable")
        return {}
    except Exception as e:  # noqa: BLE001 - any other failure stops a checked build
        problem(f"the package index {source} couldn't be read ({e}); rerun once it is reachable")
        return {}
    return {p["id"]: p for p in data.get("plugins", []) if valid_cached(p)}


def valid_cached(p: object) -> bool:
    """Whether a package index entry has what reusing it needs; anything else is rebuilt.

    Args:
        p: An entry from the index.

    Returns:
        True when it can be reused.
    """
    if not isinstance(p, dict):
        return False
    m = p.get("manifest")

    def package(v: object) -> bool:
        return isinstance(v, dict) and SHA_RE.match(str(v.get("sha256", ""))) is not None and isinstance(v.get("size"), int)

    # One package, or one per platform.
    platforms = p.get("platforms")
    if platforms is None:
        packaged = package(p)
    else:
        packaged = isinstance(platforms, dict) and bool(platforms) and set(platforms) <= set(PACKAGE_PLATFORMS) and all(map(package, platforms.values()))
    return (
        isinstance(p.get("id"), str)
        and isinstance(p.get("version"), str)
        and packaged
        and isinstance(p.get("origin"), dict)
        and isinstance(m, dict)
        and m.get("id") == p["id"]
        and m.get("version") == p["version"]
    )


def published(url: str) -> bytes | None:
    """Downloads a package already in the bucket (bypassing caches, so a cached 404 isn't
    believed).

    Args:
        url: The package's URL.

    Returns:
        Its bytes, or None when it isn't there.

    Raises:
        Exception: when the bucket can't be asked (anything but a 404).
    """
    try:
        return download(f"{url}?{time.time_ns()}")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


# What --inspect unpacks of a process plugin for review: its text files, up to these sizes.
MAX_REVIEW_FILE = 1024 * 1024
MAX_REVIEW = 16 * 1024 * 1024


def cell(value: object) -> str:
    """Package text for a cell of the review report's table: one line, with `|` escaped.

    Args:
        value: Text from a manifest.

    Returns:
        The cell's text.
    """
    return " ".join(str(value).split()).replace("|", "\\|")


def unpack_for_review(data: bytes, dest: Path) -> list[str]:
    """Writes a process plugin's text files (its code) under `dest`, for review; never runs them.

    Only files under the package's plugin.json, by paths inside the package (no `..`, nothing
    absolute), that are UTF-8 text, at most MAX_REVIEW_FILE each and MAX_REVIEW in all. Every
    file is listed (the first MAX_ENTRIES), with its size and whether it is executable, so
    binaries show up too. At most twice MAX_REVIEW is decompressed, whatever the headers say.

    Args:
        data: The package's bytes.
        dest: The folder to write to (`<out>/plugins/<id>/files`).

    Returns:
        The listing: one line per file in the package.
    """
    lines, total = [], 0
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        infos = [i for i in z.infolist() if not i.is_dir()]
        names = [i.filename for i in infos]
        root = "" if "plugin.json" in names else next((n[: -len("plugin.json")] for n in names if n.endswith("/plugin.json")), "")
        seen: set[str] = set()
        spent = 0  # bytes decompressed, kept or not
        if len(infos) > MAX_ENTRIES:
            lines.append(f"(the package holds {len(infos):,} files; only the first {MAX_ENTRIES:,} are listed)")
            infos = infos[:MAX_ENTRIES]
        for i in infos:
            rel = i.filename[len(root) :] if i.filename.startswith(root) else None
            # Names are the package's say-so: quoted, so one can't pass for lines of its own.
            name = json.dumps(rel if rel is not None else i.filename, ensure_ascii=False)
            link = i.create_system == 3 and (i.external_attr >> 16) & 0o170000 == 0o120000
            how = ("a symbolic link in the zip (RustGIS unpacks it as a file holding its target), " if link else "")
            how += ("executable, " if executable(i) else "") + f"{i.file_size:,} B"
            if i.filename in seen:
                lines.append(f"{name} ({how}): not unpacked (the package holds this name more than once)")
                continue
            seen.add(i.filename)
            if rel is None or not valid_path(rel):
                lines.append(f"{name} ({how}): not unpacked (outside the plugin's folder, or an unsafe path)")
                continue
            if i.file_size > MAX_REVIEW_FILE or total + i.file_size > MAX_REVIEW or spent >= 2 * MAX_REVIEW:
                lines.append(f"{name} ({how}): not unpacked (too large to review here)")
                continue
            # The header's size is the package's say-so: read at most what it claims.
            try:
                with z.open(i) as f:
                    body = f.read(MAX_REVIEW_FILE + 1)
                spent += len(body)
            except (RuntimeError, NotImplementedError, zipfile.BadZipFile, zlib.error, OSError, EOFError) as e:
                # Encrypted, an unknown compression, or corrupt.
                lines.append(f"{name} ({how}): not unpacked (unreadable: {cell(e)})")
                continue
            try:
                if len(body) > MAX_REVIEW_FILE or "\0" in (text := body.decode("utf-8")):
                    raise ValueError
            except ValueError:
                lines.append(f"{name} ({how}): binary, not unpacked")
                continue
            target = dest / rel
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
            except OSError as e:
                lines.append(f"{name} ({how}): not unpacked ({e})")
                continue
            total += len(body)
            lines.append(f"{name} ({how})")
    return lines


def inspect_package(rid: str, platform: str | None, src: dict, out: Path, known: list[str], rows: list[str], notes: list[str]) -> None:
    """Inspects one package a registry entry points at (see `inspect`).

    Args:
        rid: The entry's plugin id.
        platform: The platform the package is for, or None for the plugin's only package.
        src: The package's `url` and `sha256`.
        out: The folder the review reads.
        known: RustGIS's command ids.
        rows: The report's table rows, added to.
        notes: The report's notes, added to.
    """
    # Named with its platform in the report; unpacked beside the other platforms' packages.
    pid = f"{rid} ({platform})" if platform else rid
    try:
        data = download(str(src.get("url", "")))
    except Exception as e:  # noqa: BLE001 - reported as a finding
        notes.append(f"- `{pid}`: could not be downloaded ({e}); not inspected")
        return
    got = sha256(data)
    if got != src.get("sha256"):
        notes.append(f"- `{pid}`: SHA-256 mismatch (registry {src.get('sha256')}, download {got}); not inspected")
        return
    read = read_package(data, pid)
    if read is None:
        notes.append(f"- `{pid}`: not a readable package; not inspected")
        return
    manifest, wasm = read
    dest = out / "plugins" / rid / platform if platform else out / "plugins" / rid
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "plugin.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = z.namelist()
        readme = next((n for n in names if n.rsplit("/", 1)[-1].lower() == "readme.md"), None)
        if readme:
            (dest / "README.md").write_bytes(z.read(readme)[:512 * 1024])
    # The manifest's text goes into a table: one line, no cell breaks.
    version = cell(manifest.get("version"))
    listed = manifest.get("permissions", [])
    perms = cell(", ".join(map(str, listed)) or "none") if isinstance(listed, list) else f"not a list: {cell(json.dumps(listed))}"
    if manifest.get("runtime") == "process":
        # Not sandboxed, and its code is readable: unpack it for review.
        listing = unpack_for_review(data, dest / "files")
        (dest / "files.txt").write_text("\n".join(listing) + "\n", encoding="utf-8")
        py = manifest.get("python")
        runtime = "process (not sandboxed)" + (f", Python {cell(py.get('version', '3.12'))}" if isinstance(py, dict) else "")
        run = cell(json.dumps(manifest.get("run"), ensure_ascii=False)).replace("`", "'")
        rows.append(f"| `{pid}` | {version} | {runtime} | {len(data):,} B | {sum(not n.endswith("/") for n in names):,} files | {perms} | runs `{run}` | n/a: read its code |")
        return
    try:
        exports, imports = wasm_interface(wasm)
    except (ValueError, IndexError) as e:
        exports, imports = set(), [f"unreadable: {e}"]
    try:
        commands, urls, n_urls = module_strings(wasm, known)
        named = ", ".join(commands) or "none"
        listed = ", ".join(f"`{c}`" for c in commands) or "none"
        if not known:
            named = listed = f"unknown: the command list {COMMANDS.name} is missing or empty"
    except (ValueError, IndexError) as e:
        urls, n_urls = [], 0
        named = f"(the module's strings could not be read: {e})"
        listed = "**strings unreadable**"
        notes.append(f"- `{pid}`: the module's strings could not be read ({e}), so the commands and URLs it names are unknown")
    if n_urls > len(urls):
        urls.append(f"({n_urls - len(urls)} more not shown)")
    # The module itself, for the workflow to disassemble (wasm2wat) when it is small enough.
    (dest / "module.wasm").write_bytes(wasm)
    (dest / "module.txt").write_text(
        "exports: " + ", ".join(sorted(exports)) + "\nimports: " + ", ".join(imports) + "\nfiles: " + ", ".join(names) + "\n"
        + "commands named in strings (not those built at run time): " + named + "\n"
        + "URLs named:\n" + "".join(f"  {u}\n" for u in urls),
        encoding="utf-8",
    )
    rows.append(
        f"| `{pid}` | {version} | wasm | {len(data):,} B | {len(wasm):,} B | {perms} | {', '.join(imports) or 'none'} | {listed} |"
    )


def inspect(checkout: Path, out: Path, files: list[str]) -> int:
    """For code review: downloads the package each changed registry entry with a `source` points
    at, checks its SHA-256, and writes what it holds to <out>/plugins/<id>/ (plugin.json, README,
    and the module interface, the commands and URLs its strings name and the module itself, or a
    process plugin's files) and a summary to <out>/report.md. Packages are read as data, never
    run."""
    out.mkdir(parents=True, exist_ok=True)
    rows, notes = [], []
    known = known_commands()
    for f in files:
        try:
            reg = json.loads((checkout / f).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            notes.append(f"- `{f}`: unreadable ({e})")
            continue
        source = reg.get("source")
        if not isinstance(source, dict):
            continue
        rid = str(reg.get("id", ""))
        if not ID_RE.match(rid):
            notes.append(f"- `{f}`: invalid id, not inspected")
            continue
        # One package, or one per platform: each is a program of its own to read. Anything the
        # review isn't shown is said.
        if "url" in source or "sha256" in source:
            sources = [(None, source)]
            if extra := sorted(set(source) - {"url", "sha256"}):
                notes.append(f"- `{rid}`: source has a package of its own and also '{cell(extra[0])}': a source is one package or packages by platform; only the one package was inspected")
        elif not source:
            sources = []
            notes.append(f"- `{rid}`: source names no package; nothing inspected")
        else:
            sources = [(k, v) for k, v in sorted(source.items()) if k in PACKAGE_PLATFORMS and isinstance(v, dict)]
            for k in sorted(set(source) - {k for k, _ in sources}):
                notes.append(f"- `{rid}`: source.{cell(str(k))} isn't a platform's package ({', '.join(PACKAGE_PLATFORMS)}, each with a url and sha256); not inspected")
        for platform, src in sources:
            inspect_package(rid, platform, src, out, known, rows, notes)
    report = ["# Packages this PR points at", ""]
    if rows:
        report += [
            "| id | version | runtime | package | module | permissions | module imports | commands named in strings |",
            "|---|---|---|---|---|---|---|---|",
            *rows,
            "",
        ]
    report += notes or ["All changed entries with a source were inspected."]
    (out / "report.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print("\n".join(report))
    return 0


def obtain(reg: dict, where: str, how: str, what: object, platform: str | None, args: argparse.Namespace) -> tuple | None:
    """Builds or downloads one package of a registry entry and checks it.

    Args:
        reg: The registry entry.
        where: Where it is, for messages.
        how: "build" (from the folder `what`) or "download" (from the source `what`).
        what: The plugin's folder, or the package's `url` and `sha256`.
        platform: The platform the package is for, or None for the plugin's only package.
        args: The command line's options.

    Returns:
        The package's manifest, SHA-256, size and, when it isn't in the bucket yet, its bytes
        (None when it is); or None when it has a problem, which is reported.
    """
    if how == "build":
        wasm_path = TARGET / f"{crate_name(what)}.wasm"
        if not wasm_path.is_file():
            problem(f"{where}: {wasm_path.relative_to(ROOT)} wasn't built")
            return None
        data = package(what / "plugin.json", wasm_path.read_bytes())
    else:
        try:
            data = download(str(what.get("url", "")))
        except Exception as e:  # noqa: BLE001 - any download failure is a registry problem
            problem(f"{where}: can't download {what.get('url')}: {e}")
            return None
        if sha256(data) != what["sha256"]:
            problem(f"{where}: {what.get('url')} doesn't match source.sha256 (it is {sha256(data)})")
            return None
    read = read_package(data, where)
    if read is None:
        return None
    manifest, wasm = read
    check_manifest(manifest, where)
    check_tab(manifest, where)
    check_panel(manifest, where)
    if manifest.get("runtime") == "process":
        check_process(data, manifest, where)
    else:
        check_module(wasm, where)
    if manifest.get("id") != reg["id"]:
        problem(f"{where}: the package's id is '{manifest.get('id')}'")
        return None
    if platform is not None:
        # A module is the same on every platform; a program isn't.
        if manifest.get("runtime") != "process":
            problem(f"{where}: a package per platform is for process plugins; a WebAssembly plugin has one package, listed by 'source.url'")
            return None
        if not runs_on(manifest, platform):
            problem(f"{where}: the package's 'run' has no program for {platform}")
            return None
    # A version already in the bucket is never replaced: reuse it (a rebuild needn't be
    # byte-identical), unless it's a different plugin under that name.
    url = f"{PACKAGES_URL}/{manifest['id']}/{package_file(manifest['id'], manifest['version'], platform)}"
    try:
        existing = None if args.no_bucket else published(url)
    except Exception as e:  # noqa: BLE001 - reported like the other downloads
        problem(f"{where}: can't check {url}: {e}")
        return None
    if existing is not None and how == "download" and sha256(existing) != sha256(data):
        problem(f"{where}: {manifest['id']} {manifest['version']} is already published with different contents; bump the version")
        return None
    if existing is not None and how == "build":
        # A rebuild needn't be byte-identical, but what it declares must match what is
        # published under this version: otherwise the version wasn't bumped.
        old = read_package(existing, f"{url} (published)")
        if old is None or old[0] != manifest:
            problem(f"{where}: plugin.json differs from the published {manifest['id']} {manifest['version']}; bump the version")
            return None
        if old[1] != wasm:
            print(
                f"warning: {where}: the rebuilt module differs from the published {manifest['id']} {manifest['version']}"
                " (a different toolchain, or code changed without a version bump); the published one is kept",
                file=sys.stderr,
            )
    data = existing if existing is not None else data
    return manifest, sha256(data), len(data), data if existing is None else None


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "--inspect":
        if len(sys.argv) < 4:
            print("usage: build.py --inspect <checkout> <out> registry/<id>.json...", file=sys.stderr)
            return 2
        return inspect(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4:])
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="exit with an error on any problem")
    ap.add_argument("--no-cargo", action="store_true", help="don't run cargo; use the modules already built")
    ap.add_argument("--index", default=INDEX_URL, help="the previous package index (URL or file)")
    ap.add_argument("--no-cache", action="store_true", help="ignore the package index")
    ap.add_argument("--no-bucket", action="store_true", help="don't look for packages in the bucket (offline)")
    args = ap.parse_args()

    index = {} if args.no_cache else load_index(args.index)
    if DIST.exists():
        shutil.rmtree(DIST)
    (DIST / "packages").mkdir(parents=True)

    # What each entry needs: reuse the published package, build it, or download it.
    plans = []
    for path in sorted((ROOT / "registry").glob("*.json")):
        where = f"registry/{path.name}"
        try:
            reg = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            problem(f"{where}: {e}")
            continue
        if reg.get("id") != path.stem or not ID_RE.match(path.stem):
            problem(f"{where}: the file name must be the plugin id")
            continue
        for c in reg.get("categories", []):
            if c not in CATEGORIES:
                problem(f"{where}: unknown category '{c}' (one of {', '.join(sorted(CATEGORIES))})")
        cached = index.get(reg["id"])
        if "path" in reg and reg["id"] not in LEGACY_PATHS:
            problem(
                f"{where}: 'path' isn't allowed: plugin source doesn't live in this repository. Keep it in a repository of its own,"
                " release its .rgplugin there and list it by 'source' (see https://plugins.rustgis.app/registry/)"
            )
            continue
        if "path" in reg:
            folder = ROOT / reg["path"]
            manifest_path = folder / "plugin.json"
            if not manifest_path.is_file():
                problem(f"{where}: {reg['path']}/plugin.json is missing")
                continue
            try:
                local = json.loads(manifest_path.read_text(encoding="utf-8"))
                if not isinstance(local, dict):
                    raise ValueError("not a JSON object")
                version = str(local.get("version", ""))
            except (OSError, ValueError) as e:
                problem(f"{where}: {reg['path']}/plugin.json: {e}")
                continue
            if local.get("runtime") == "process":
                problem(f"{where}: plugins in this repository are WebAssembly; publish a process plugin as a package elsewhere and list it by 'source'")
                continue
            tree = tree_hash(folder)
            origin = {"path": reg["path"], "tree": tree}
            if cached and cached.get("version") == version and cached.get("origin", {}).get("path"):
                if cached["origin"].get("tree") != tree:
                    problem(f"{where}: {reg['path']} changed but its version is still {version}: published packages never change, so bump the version")
                    continue
                plans.append((reg, where, "reuse", cached, origin))
            else:
                plans.append((reg, where, "build", folder, origin))
        elif isinstance(reg.get("source"), dict) and reg["source"] and not {"url", "sha256"} & set(reg["source"]):
            # A package per platform.
            srcs = reg["source"]
            if unknown := sorted(set(srcs) - set(PACKAGE_PLATFORMS)):
                problem(f"{where}: source.{unknown[0]} isn't a platform: a package per platform is listed under {', '.join(PACKAGE_PLATFORMS)}")
                continue
            if bad := [k for k in sorted(srcs) if not isinstance(srcs[k], dict) or not SHA_RE.match(str(srcs[k].get("sha256", "")))]:
                problem(f"{where}: source.{bad[0]}.sha256 must be the package's lower-case hex SHA-256")
                continue
            origin = {"platforms": {k: {"source": str(srcs[k].get("url", "")), "sha256": srcs[k]["sha256"]} for k in sorted(srcs)}}
            was = cached.get("origin", {}).get("platforms") if cached else None
            if isinstance(was, dict) and {k: v.get("sha256") for k, v in was.items() if isinstance(v, dict)} == {k: v["sha256"] for k, v in origin["platforms"].items()}:
                plans.append((reg, where, "reuse", cached, origin))
            else:
                plans.append((reg, where, "platforms", srcs, origin))
        elif "source" in reg:
            src = reg["source"]
            if not isinstance(src, dict) or not SHA_RE.match(str(src.get("sha256", ""))):
                problem(f"{where}: source.sha256 must be the package's lower-case hex SHA-256")
                continue
            origin = {"source": src.get("url", ""), "sha256": src["sha256"]}
            if cached and cached.get("origin", {}).get("sha256") == src["sha256"]:
                plans.append((reg, where, "reuse", cached, origin))
            else:
                plans.append((reg, where, "download", src, origin))
        else:
            problem(f"{where}: needs a 'source': the url and sha256 of the plugin's published .rgplugin")

    # Build only the plugins that need it.
    to_build = [package_name(p[3]) for p in plans if p[2] == "build"]
    if to_build and not args.no_cargo:
        cmd = ["cargo", "build", "--release", "--target", "wasm32-unknown-unknown"]
        for c in to_build:
            cmd += ["-p", c]
        subprocess.run(cmd, cwd=ROOT, check=True)

    entries, packages, new = [], [], []
    for reg, where, how, what, origin in plans:
        # The plugin's packages: its only one (under None), or one per platform. Each is its
        # hash, its size and, when this run made or downloaded it, its bytes.
        parts: dict = {}
        if how == "reuse":
            manifest = what["manifest"]
            if "platforms" in what:
                parts = {k: (v["sha256"], v["size"], None) for k, v in sorted(what["platforms"].items())}
            else:
                parts = {None: (what["sha256"], what["size"], None)}
            # Rules added since it was published apply to it too.
            check_manifest(manifest, where)
            check_tab(manifest, where)
            check_panel(manifest, where)
        elif how == "platforms":
            got = {k: obtain(reg, f"{where} ({k})", "download", what[k], k, args) for k in sorted(what)}
            if any(v is None for v in got.values()):
                continue
            # One plugin, whatever the platform: what users are shown before installing (name,
            # version, permissions, commands) is the same in each package. Only `run` differs.
            first = next(iter(got))
            manifest = got[first][0]
            same = True
            for k, v in got.items():
                # A field one package has and another lacks differs too, whatever its value.
                differ = sorted(f for f in set(manifest) | set(v[0]) if f != "run" and ((f in manifest) != (f in v[0]) or manifest.get(f) != v[0].get(f)))
                if differ:
                    problem(f"{where}: the {k} package's plugin.json differs from the {first} one in '{differ[0]}': the packages of a plugin differ only in 'run'")
                    same = False
            if not same:
                continue
            parts = {k: v[1:] for k, v in got.items()}
        else:
            one = obtain(reg, where, how, what, None, args)
            if one is None:
                continue
            manifest = one[0]
            parts = {None: one[1:]}
        for platform, (_, _, fresh) in parts.items():
            if fresh is not None:
                name = package_file(manifest["id"], manifest["version"], platform)
                out = DIST / "packages" / manifest["id"] / name
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(fresh)
                new.append(f"{manifest['id']}/{name}")

        def listed(platform: str | None, part: tuple, manifest: dict = manifest) -> dict:
            return {"package": f"{PACKAGES_URL}/{manifest['id']}/{package_file(manifest['id'], manifest['version'], platform)}", "sha256": part[0], "size": part[1]}

        indexed = {"id": manifest["id"], "version": manifest["version"]}
        if None in parts:
            indexed |= {"sha256": parts[None][0], "size": parts[None][1]}
            where_from = listed(None, parts[None])
        else:
            indexed["platforms"] = {k: {"sha256": v[0], "size": v[1]} for k, v in parts.items()}
            # RustGIS downloads the one for its platform (and an older RustGIS skips the entry).
            where_from = {"packages": {k: listed(k, v) for k, v in parts.items()}}
        packages.append(indexed | {"origin": origin, "manifest": manifest})
        # scripts/preview.py's entry_for() makes the same entry from a manifest (CI checks they agree).
        entries.append(
            {
                "id": manifest["id"],
                "name": manifest["name"],
                "version": manifest["version"],
                "description": manifest.get("description", ""),
                "author": manifest.get("author", ""),
                "homepage": manifest.get("homepage", ""),
                "license": manifest.get("license", ""),
                "categories": reg.get("categories", []),
                **where_from,
                "minRustgisVersion": manifest.get("minRustgisVersion", ""),
                "permissions": manifest.get("permissions", []),
                "commands": [c.get("label", "").replace("\n", " ") for c in manifest.get("commands", [])],
                "tools": [t.get("name", "") for t in manifest.get("tools", [])],
                "tab": (manifest.get("tab") or {}).get("label", ""),
                "i18n": listing_i18n(manifest),
                **runtime_fields(manifest),
            }
        )
    print(f"{len(new)} new packages, {sum(len(p.get('platforms', [0])) for p in packages) - len(new)} already published")

    blocklist = json.loads((ROOT / "blocklist.json").read_text(encoding="utf-8"))
    for b in blocklist.get("blocked", []):
        if not ID_RE.match(b.get("id", "")) or ("sha256" in b and not SHA_RE.match(b["sha256"])):
            problem(f"blocklist.json: bad entry {b}")
        listed = next((e for e in entries if e["id"] == b.get("id")), None)
        hashes = {listed.get("sha256"), *(v["sha256"] for v in listed.get("packages", {}).values())} if listed else set()
        if listed and ("sha256" not in b or b["sha256"] in hashes):
            problem(f"blocklist.json: {b['id']} is blocked but still listed in registry/")

    entries.sort(key=lambda e: e["name"].lower())
    (DIST / "registry.json").write_text(json.dumps({"version": 1, "plugins": entries}, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    (DIST / "blocklist.json").write_text(json.dumps(blocklist, indent=2) + "\n", encoding="utf-8")
    packages.sort(key=lambda p: p["id"])
    (DIST / "packages.json").write_text(json.dumps({"version": 1, "plugins": packages}, ensure_ascii=False) + "\n", encoding="utf-8")
    (DIST / "new.txt").write_text("".join(f"{n}\n" for n in new), encoding="utf-8")
    print(f"{len(entries)} plugins -> {DIST.relative_to(ROOT)}/registry.json")
    if args.check and problems:
        print(f"{len(problems)} problems", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
