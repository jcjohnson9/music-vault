"""Versioned desktop candidate delta. Never change the immutable v1.0 inventory."""

from __future__ import annotations

import fnmatch
import json
from pathlib import Path

from .fetch_compliance_sources import _source_rows
from .release_common import (
    PROJECT_ROOT, RELEASE_LICENSE_INVENTORY_PATH, ReleaseError,
    load_license_inventory, sha256_bytes,
)

BASE = PROJECT_ROOT / RELEASE_LICENSE_INVENTORY_PATH
OVERLAY = Path(__file__).with_name("candidate_1_1.json")
BASE_SHA256 = "c2194a847841bfb9f2cc7e004b9deb4c5f9441065c79cde9d18a651d97e4e08f"
OVERLAY_SHA256 = "0df39278aed7f6a022f0c5d68c52466d93171cc4b74adc57717ffc533851ae7a"
QTDIR = "licenses/qt-attrib/"
QT_INDEX = QTDIR + "INDEX.md"
QT_LIBS = "Qt libraries and plugins"
PYSIDE = "PySide6, PySide6 Essentials/Addons, and Shiboken6"
FFMPEG = "FFmpeg shared libraries used by Qt Multimedia"
NEW_CRT = "Microsoft Visual C++ runtime for PyWinRT"
SUPERSEDED = {QT_LIBS, PYSIDE, FFMPEG, "Certifi", "urllib3", "yt-dlp"}
DENO = "_internal/acquisition/deno.exe"
SOLVER = "_internal/yt_dlp_ejs/yt/solver/lib.min.js"


def _pin(path: Path, digest: str) -> None:
    if sha256_bytes(path.read_bytes().replace(b"\r\n", b"\n")) != digest:
        raise ReleaseError("Candidate inventory changed: " + path.name)


def reviewed_sources() -> tuple[dict, list[dict]]:
    _pin(BASE, BASE_SHA256)
    _pin(OVERLAY, OVERLAY_SHA256)
    changes = json.loads(OVERLAY.read_bytes())
    rows = [row for row in _source_rows() if row["component"] not in SUPERSEDED]
    rows.extend(_source_rows(OVERLAY))
    if (changes.get("public_distribution_approved") is not False
            or changes.get("application_version") != "1.1.0"
            or len(rows) != 44 or len({row["filename"].casefold() for row in rows}) != 44):
        raise ReleaseError("Unexpected candidate scope or missing sources.")
    return changes, rows


def _added_components(changes: dict, pins: dict) -> list[dict]:
    rows = []
    native = changes["additional_native_paths"]

    def add(name: str, version: str, license_id: str, notices: str, *,
            source: str = "", parent: str = "") -> None:
        source_key = source or name
        row = {
            "component": name, "version": version, "license_identifier": license_id,
            "license_source": notices, "source_url": pins[source_key]["url"],
            "source_archive": pins[source_key]["filename"],
            "license_text_required": True, "source_or_offer_required": True,
            "replacement_or_relinking_relevant": False, "bundled": True,
            "artifact_patterns": native.get(name, []),
        }
        if parent:
            row["embedded_in_artifacts"] = [parent]
        rows.append(row)

    add("brotli", "1.2.1", "MIT", "_internal/brotli-1.2.1.dist-info/licenses/LICENSE")
    crypto = "_internal/cryptography-51.0.1.dist-info/licenses/"
    add("cryptography", "51.0.1", "Apache-2.0 OR BSD-3-Clause",
        crypto + "LICENSE; " + crypto + "LICENSE.APACHE; " + crypto + "LICENSE.BSD; "
        "licenses/CRYPTOGRAPHY-CRATES.txt; licenses/CRYPTOGRAPHY-CRATES.json")
    add("OpenSSL for cryptography", "4.1.1", "Apache-2.0", "licenses/OpenSSL for cryptography.txt",
        parent=native["cryptography"][0])
    add("cffi", "2.1.1", "MIT-0 AND MIT", "_internal/cffi-2.1.1.dist-info/licenses/LICENSE; licenses/cffi.txt")
    add("pycparser", "3.12", "BSD-3-Clause", "_internal/pycparser-3.12.dist-info/licenses/LICENSE",
        parent="MusicVault.exe")
    add("segno", "1.6.6", "BSD-3-Clause", "_internal/segno-1.6.6.dist-info/licenses/LICENSE",
        parent="MusicVault.exe")
    add("PyInstaller OpenSSL runtime hook", "2026.6", "Apache-2.0",
        "licenses/PyInstaller OpenSSL runtime hook.txt", parent="MusicVault.exe")
    add("pycryptodomex", "3.23.0", "BSD-2-Clause AND LicenseRef-Public-Domain",
        "_internal/pycryptodomex-3.23.0.dist-info/LICENSE.rst")
    add("websockets", "17.1", "BSD-3-Clause", "_internal/websockets-17.1.dist-info/licenses/LICENSE")
    add("typing-extensions", "4.16.0", "Python-2.0",
        "_internal/licenses/TYPING-EXTENSIONS-4.16.0-LICENSE.txt", parent="MusicVault.exe")
    for key in native:
        if key.startswith("winrt-"):
            add(key, "3.2.1", "MIT", "_internal/licenses/PYWINRT-3.2.1-MIT.txt")
    add("Deno", "2.9.10", "MIT AND LicenseRef-Deno-Third-Party",
        "_internal/deno-2.9.10.dist-info/licenses/LICENSE; licenses/Deno.txt; "
        "licenses/DENO-CRATES.txt; licenses/DENO-CRATES.json")
    add("V8", "15.8.62.23", "BSD-3-Clause AND LicenseRef-V8-Third-Party",
        "licenses/V8.txt", parent=DENO)
    add("typescript", "6.0.3", "Apache-2.0 AND LicenseRef-TypeScript-Third-Party",
        "licenses/typescript.txt", parent=DENO)
    add("yt-dlp-ejs", "0.9.0", "Unlicense AND MIT AND ISC",
        "_internal/yt_dlp_ejs-0.9.0.dist-info/licenses/LICENSE; " + SOLVER,
        parent="MusicVault.exe")
    add("astring", "1.9.0", "MIT", SOLVER, parent=SOLVER)
    add("meriyah", "7.4.2", "ISC", SOLVER, parent=SOLVER)
    add("zlib in Qt Core", "1.4", "Zlib", QT_INDEX + "; " + QTDIR + "qtbase/a/31738474132a6882.json",
        source="qtbase", parent="_internal/PySide6/Qt6Core.dll")
    return rows


def candidate_inventory() -> dict:
    changes, _ = reviewed_sources()
    inventory = load_license_inventory(BASE)
    rows = inventory["components"]
    pins = {r["component"]: r for r in changes["corresponding_source_archives"]}
    retained = [row for row in inventory["corresponding_source_archives"]
                if row["component"] not in SUPERSEDED]
    owners = {key: r["filename"] for r in retained for key in
              [r["component"], *r.get("covers_components", [])]}
    for row in rows:
        name = row["component"]
        source = ""
        if name in {QT_LIBS, PYSIDE}:
            source = "qtbase" if name == QT_LIBS else "pyside"
            row.update(version="6.12.1", license_source="licenses/LGPL-3.0.txt; licenses/GPL-3.0.txt; " + QT_INDEX)
            if name == QT_LIBS:
                row["additional_sources"] = [pins[k]["filename"] for k in ("qtsvg", "qtimageformats", "qtmultimedia")]
        elif name in changes["qt_component_notices"]:
            version, notice = changes["qt_component_notices"][name]
            source = notice.split("/")[0]
            row.update(version=version, license_source=QT_INDEX + "; " + QTDIR + notice)
            if name.startswith("XSVG "):
                row.update(component="XSVG arc-handling code in Qt GUI",
                           embedded_in_artifacts=["_internal/PySide6/Qt6Gui.dll"],
                           artifact_patterns=["embedded code in Qt GUI"])
            if name == FFMPEG or name.endswith(" in FFmpeg"):
                source = "ffmpeg"
                row["license_source"] += "; licenses/ffmpeg.txt"
                if name == FFMPEG:
                    row["license_source"] += "; licenses/LGPL-2.1.txt; licenses/MPL-2.0.txt"
        elif name.startswith("zlib 1.3.2 "):
            row.update(component="zlib 1.3.2 used by PyInstaller", embedded_in_artifacts=["MusicVault.exe"],
                       license_source="licenses/ZLIB-1.3.2.txt", source_url=row["source_url"].split(";")[0])
        elif name == "Certifi":
            source = "certifi"
            row.update(version="2026.11.20", license_source="licenses/certifi.txt; licenses/MPL-2.0.txt")
        elif name == "urllib3":
            source = name
            row.update(version="2.8.1", license_source="licenses/urllib3.txt")
        elif name == "yt-dlp":
            source = name
            row.update(version="2026.12.12", license_source="_internal/yt_dlp-2026.12.12.dist-info/licenses/LICENSE")
        if source:
            row.update(source_url=pins[source]["url"], source_archive=pins[source]["filename"])
        elif name in owners:
            row["source_archive"] = owners[name]

    crt = next(row for row in rows if row["component"] == "Microsoft Visual C++ runtime for CPython")
    rows.append(dict(crt, component=NEW_CRT, version="14.29.30157.0",
                     artifact_patterns=changes["additional_native_paths"][NEW_CRT]))
    rows.extend(_added_components(changes, pins))
    archives = [{key: r[key] for key in ("filename", "url", "sha256")} for r in [*retained, *pins.values()]]
    covered = {r["filename"] for r in archives}
    if (len({r["component"] for r in rows}) != len(rows) or any(
        row["source_or_offer_required"] and row.get("source_archive") not in covered for row in rows
    )):
        raise ReleaseError("Missing or duplicate component in corresponding-source graph.")
    inventory.update(inventory_version="1.1.0-internal", public_distribution_approved=False,
                     corresponding_source_archives=archives)
    return inventory


def native_map(inventory: dict, files: set[str]) -> dict[str, str]:
    def matches(relative: str, pattern: str) -> bool:
        return fnmatch.fnmatchcase(relative.casefold(), pattern.casefold())

    components = inventory["components"]
    result = {}
    for file in sorted(files):
        if not file.lower().endswith((".dll", ".pyd", ".exe")):
            continue
        owners = [r["component"] for r in components if any(
            matches(file, pat) for pat in r["artifact_patterns"]
        )]
        if len(owners) != 1:
            raise ReleaseError("Uncovered or ambiguous native component: " + file)
        result[file] = owners[0]
    for row in components:
        for pattern in row.get("embedded_in_artifacts", []):
            if not any(matches(file, pattern) for file in files):
                raise ReleaseError("Missing embedded component host: " + pattern)
    return result
