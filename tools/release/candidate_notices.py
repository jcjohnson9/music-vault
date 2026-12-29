"""Offline notices for the exact desktop candidate, never for the v1.0 release."""

from __future__ import annotations

import json
import shutil
import tarfile
import tomllib
from pathlib import Path

from .generate_qt_attributions import QT_ARCHIVES, emit_notices
from .release_common import (
    ReleaseError, is_reparse_or_link, sha256_bytes, sha256_file, write_json,
)

# cargo-about 0.9.3, Deno 2.9.10, Windows MSVC target, locked runtime graph.
CARGO_PROJECTION = "2fa8d75ea21ca887d292984e82a21b85a2749a8ea4cdbbde8db604e7f8cb17c5"
FFMPEG_HEADERS = {
    "libavformat/aadec.c", "libavcodec/faandct.c", "libavcodec/interplayacm.c",
    "libavcodec/zerocodec.c", "libavutil/x86/x86inc.asm",
}


def cargo_projection(report: dict) -> tuple[list, list]:
    # Drop all workstation metadata. The only permitted output is the exact
    # reviewed coordinate list, license expressions and upstream notices.
    def coord(package: dict) -> str:
        return package["name"] + "@" + package["version"]

    crates = sorted((coord(row["package"]), row["license"]) for row in report["crates"])
    notices = sorted(
        (row["id"], sorted({coord(item["crate"]) for item in row["used_by"]}),
         row["text"].replace("\r\n", "\n"))
        for row in report["licenses"]
    )
    projection = json.dumps([crates, notices], separators=(",", ":")).encode()
    if sha256_bytes(projection) != CARGO_PROJECTION:
        raise ReleaseError("Unreviewed Cargo graph or notice text.")
    return crates, notices


def cargo_materials(
    lock: bytes, report: Path, registry: Path, licenses: Path, sources: Path,
) -> dict:
    crates, notices = cargo_projection(json.loads(report.read_bytes()))
    packages = {
        item["name"] + "@" + item["version"]: item
        for item in tomllib.loads(lock.decode("utf-8"))["package"]
    }
    sources.mkdir()
    covered = {key for _, keys, _ in notices for key in keys}
    rows = []
    for key, expression in crates:
        if key not in packages or key not in covered:
            raise ReleaseError("Cargo declaration does not match upstream lockfile.")
        if expression == "Unknown":
            # Missing manifest field. The distribution includes upstream MIT
            # notices from the libuv headers, identified by cargo-about.
            if key != "libuv-sys-lite@1.48.4" or {
                identifier for identifier, keys, _ in notices if key in keys
            } != {"MIT"}:
                raise ReleaseError("Unresolved Cargo license.")
            expression = "MIT (source notices; no manifest expression)"
        item = packages[key]
        row = {"coordinate": key, "license": expression, "source": "Deno workspace"}
        if item.get("source"):
            if not item["source"].startswith("registry+") or not item.get("checksum"):
                raise ReleaseError("Unreviewed Cargo source.")
            filename = key.replace("@", "-") + ".crate"
            original = registry / filename
            if not original.is_file() or is_reparse_or_link(original):
                raise ReleaseError("Missing locked Cargo source: " + filename)
            path = sources / filename
            shutil.copyfile(original, path)
            if sha256_file(path) != item["checksum"]:
                raise ReleaseError("Cargo source SHA-256 mismatch: " + filename)
            row.update(source=filename, sha256=item["checksum"])
        rows.append(row)

    if len(rows) != 844 or sum("sha256" in r for r in rows) != 785:
        raise ReleaseError("Incomplete Deno dependency coverage.")
    write_json(licenses / "DENO-CRATES.json", rows)
    with (licenses / "DENO-CRATES.txt").open("x", encoding="utf-8", newline="\n") as out:
        for identifier, keys, text in notices:
            out.write(identifier + " | " + ", ".join(keys) + "\n\n" + text + "\n\n")
    return {"packages": len(rows), "notices": len(notices), "projection_sha256": CARGO_PROJECTION}


def _crypto_sources(lock: bytes, registry: Path, licenses: Path, dest: Path) -> dict:
    """Preserve the entire locked registry set, including build-only crates.

    These are a conservative superset, not a claim that every build helper
    is linked. Each digest comes from the pinned upstream sdist.
    """
    packages = tomllib.loads(lock.decode("utf-8"))["package"]
    dest.mkdir()
    rows = []
    with (licenses / "CRYPTOGRAPHY-CRATES.txt").open("xb") as notices:
        for package in packages:
            if "source" not in package:
                continue
            if package["source"] != "registry+https://github.com/rust-lang/crates.io-index":
                raise ReleaseError("Unexpected cryptography crate registry.")
            name = package["name"] + "-" + package["version"]
            filename = name + ".crate"
            if "/" in filename or "\\" in filename or ":" in filename:
                raise ReleaseError("Invalid crate name.")
            original = registry / filename
            if not original.is_file() or is_reparse_or_link(original):
                raise ReleaseError("Missing cryptography source: " + filename)
            target = dest / filename
            if target.exists():
                raise ReleaseError("Duplicate cryptography source.")
            shutil.copyfile(original, target)
            if sha256_file(target) != package["checksum"]:
                raise ReleaseError("Cryptography crate hash mismatch: " + filename)
            with tarfile.open(target) as archive:
                meta = tomllib.loads(archive.extractfile(name + "/Cargo.toml").read().decode())["package"]
                if (meta["name"], meta["version"]) != (package["name"], package["version"]):
                    raise ReleaseError("Crate coordinate mismatch.")
                texts = sorted(
                    f.name for f in archive if f.isfile() and f.name.startswith(name + "/")
                    and f.name.count("/") == 1 and f.name.split("/")[1].upper().startswith(
                        ("COPY", "LICENSE", "LICENCE", "NOTICE")
                    )
                )
                if not texts or not meta.get("license"):
                    raise ReleaseError("Missing crate notices.")
                for path in texts:
                    text = archive.extractfile(path).read(500_001)
                    if not text.strip() or len(text) > 500_000 or b"\0" in text:
                        raise ReleaseError("Malformed crate notice.")
                    notices.write(path.encode() + b"\n\n" + text + b"\n\n")
                rows.append({"source": filename, "sha256": package["checksum"],
                             "license": meta["license"], "notices": texts})
    if len(rows) != 33:
        raise ReleaseError("Cryptography dependency coverage changed.")
    write_json(licenses / "CRYPTOGRAPHY-CRATES.json", rows)
    return {"locked_registry_sources": len(rows), "notices": sum(len(r["notices"]) for r in rows)}


def _selected(filename: str, name: str) -> bool:
    if filename == "PyInstaller OpenSSL runtime hook":
        return name in {"LICENSE", "_pyinstaller_hooks_contrib/rthooks/pyi_rth_cryptography_openssl.py"}
    if filename == "cryptography":
        return name == "Cargo.lock"
    if filename == "cffi":
        return name.startswith("src/c/libffi_x86_x64/") and name.split("/")[-1] in {
            "ffi.c", "ffi.h", "ffitarget.h", "prep_cif.c", "types.c", "win32.c",
        }
    if filename == "Deno":
        return name in {
            "LICENSE.md", "Cargo.lock", "cli/tsc/dts/node/LICENSE",
            "cli/tsc/dts/node/undici/LICENSE", "ext/webgpu/LICENSE.md",
        }
    if filename == "V8":
        return ("/" not in name or name.startswith("third_party/")) and (
            name.rsplit("/", 1)[-1].upper().startswith("LICENSE")
        )
    if filename == "ffmpeg":
        return name in FFMPEG_HEADERS or name == "LICENSE.md"
    if filename == "typescript":
        return name in {"LICENSE.txt", "ThirdPartyNoticeText.txt"}
    return name in {"LICENSE", "LICENSE.txt"}


def _notices(source: Path, row: dict) -> dict[str, bytes]:
    # No extractall, symlinks, source-derived destinations or local paths.
    result = {}
    with tarfile.open(source / row["filename"], mode="r|*") as archive:
        for member in archive:
            name = member.name.removeprefix(row["top_level"] + "/")
            if not member.isfile() or not _selected(row["component"], name):
                continue
            if name in result or not 0 < member.size <= 4_000_000:
                raise ReleaseError("Invalid candidate attribution.")
            value = archive.extractfile(member).read()
            if name in FFMPEG_HEADERS or row["component"] == "cffi":
                end = value.find(b"%ifndef") if name.endswith(".asm") else value.find(b"*/") + 2
                if end < 300 or b"Copyright" not in value[:end]:
                    raise ReleaseError("Vendor notice boundary changed.")
                value = value[:end]
            result[name] = value
    return result


def emit_candidate_notices(
    sources: Path, pins: dict, licenses: Path, report: Path, registry: Path,
) -> dict:
    licenses.mkdir()
    qt = emit_notices(
        sources, licenses / "qt-attrib",
        {name: file.replace("6.11.1", "6.12.1") for name, file in QT_ARCHIVES.items()},
        "6.12.1",
    )
    if qt != {"archive_count": 5, "attribution_count": 107}:
        raise ReleaseError("Qt attribution coverage changed.")
    details = {"qt": qt}
    details["cryptography"] = _crypto_sources(
        _notices(sources, pins["cryptography"])["Cargo.lock"],
        registry, licenses, sources / "cryptography-crates",
    )
    for name, required in (
        ("OpenSSL for cryptography", 1), ("cffi", 6), ("PyInstaller OpenSSL runtime hook", 2),
        ("certifi", 1), ("urllib3", 1), ("ffmpeg", 6), ("Deno", 5), ("V8", 20), ("typescript", 2),
    ):
        items = _notices(sources, pins[name])
        if len(items) < required:
            raise ReleaseError("Incomplete third-party notices: " + name)
        if name == "Deno":
            details["cargo"] = cargo_materials(
                items.pop("Cargo.lock"), report, registry, licenses, sources / "crates",
            )
        with (licenses / (name + ".txt")).open("xb") as out:
            for file, value in sorted(items.items()):
                out.write(file.encode() + b"\n\n" + value + b"\n\n")
        details[name] = len(items)
    return details
