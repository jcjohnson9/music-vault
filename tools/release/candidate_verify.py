"""Check the locally built Windows 1.1 candidate against its source and vendor pins."""

from __future__ import annotations

import io
import json
import marshal
import sys
import tarfile
import zipfile
from collections import Counter
from pathlib import Path

from music_vault.core.acquisition_runtime import DENO_WINDOWS_SHA256
from .candidate_inventory import DENO, native_map
from .release_common import (
    PERSONAL_PATH_PATTERNS, ReleaseError, _scan_blocks, canonical_file_records,
    canonical_payload_hash, safe_files, scan_sensitive_bytes, sha256_bytes, sha256_file,
    validate_zip_name, violation_for_path,
)
from .verify_portable_release import _pe_version

# Normalized file records: all vendor binaries, translations, licenses, wheel
# headers, EJS and CA bundle. A dependency change requires a new review.
VENDOR_PAYLOAD = "48303df78c89da87f88429da745044593356840a62be106ef3cf68c390aa1796"
PYTHON_FILES = "f73c19705e7702a5432bbe5d7047bef5da3b65031462599a542ae3c6fc0e11e0"
PYZ_PACKAGES = {
    "Cryptodome", "PySide6", "_pyi_rth_utils", "brotli", "certifi", "charset_normalizer",
    "cffi", "cryptography", "pycparser", "segno",
    "idna", "music_vault", "musicbrainzngs", "mutagen", "requests", "shiboken6", "tools",
    "typing_extensions", "urllib3", "websockets", "winrt", "yt_dlp", "yt_dlp_ejs",
}
VENDOR_SIGNALS = "76bc10e33cd95bfb19f843983c9f51915f31b81b6a64ca53449246382b5dab67"


# Exact upstream build-machine records, not username or extension exclusions.
# The Rust module is extracted unchanged from the PyPI wheel documented in
# docs/CANDIDATE.md. A vendor update requires a fresh review.
CRYPTO_RUST = "_internal/cryptography/hazmat/bindings/_rust.pyd"
CRYPTO_RUST_SHA256 = "2ae1a27cbab160132751b03aea62b83a397ba1c050e17e786204c1061dc3468b"


def _vendor_runner_paths(path: Path, relative: str) -> bool:
    prefix = b"C:" + b"\\Users\\"
    runner = prefix + b"runneradmin"
    if relative == DENO:
        pinned = DENO_WINDOWS_SHA256
        expected = {runner: 2658, prefix + b"RUNNER~1": 113}
    elif relative == CRYPTO_RUST:
        pinned = CRYPTO_RUST_SHA256
        expected = {runner: 170}
    else:
        return False
    data = path.read_bytes()
    if sha256_bytes(data) != pinned:
        return False
    if relative == CRYPTO_RUST and data.count(runner + b"\\.cargo\\") != 170:
        return False
    matches = Counter(m[0] for rule in PERSONAL_PATH_PATTERNS for m in rule.finditer(data))
    return matches == expected


def scan_package(root: Path) -> None:
    for file in safe_files(root):
        relative = file.relative_to(root).as_posix()
        validate_zip_name(relative)
        if violation_for_path(relative):
            raise ReleaseError("Forbidden path in internal package.")
        problems = scan_sensitive_bytes(file)
        if problems == ["personal absolute path"] and _vendor_runner_paths(file, relative):
            continue
        if problems:
            raise ReleaseError("Internal package sensitive-data scan failed: " + problems[0])


def _compare(code, raw: bytes) -> None:
    if code != compile(raw, code.co_filename, "exec", dont_inherit=True):
        raise ReleaseError("Frozen Python module differs from the source snapshot.")


def _upstream_modules(pyz, sdist: Path) -> set[str]:
    # Only accept scanner signals from code verified against the pinned sdist,
    # never from the working environment or from a package name alone.
    expected = {n for n in pyz.toc if n.split(".")[0] == "yt_dlp"}
    matched = set()
    with tarfile.open(sdist, "r|gz") as archive:
        for member in archive:
            if not member.isfile() or not member.name.endswith(".py"):
                continue
            name = member.name.partition("/")[2][:-3].replace("/", ".").removesuffix(".__init__")
            if name in expected:
                _compare(pyz.extract(name), archive.extractfile(member).read())
                matched.add(name)
    if len(matched) != 1042 or matched != expected:
        raise ReleaseError("Incomplete pinned yt-dlp source match.")
    return matched


def _phone_modules(archive, pyz, pins: dict, archives: Path) -> dict[str, int]:
    """New dependency code must match its sources, including the runtime hook.

    This grants no scanner exceptions. Optional compiler modules must stay out.
    """
    counts = {"cryptography": 55, "cffi": 15, "pycparser": 5, "segno": 5}
    hook = "PyInstaller OpenSSL runtime hook"
    for package in [*counts, hook]:
        pin = pins[package]
        file = archives / pin["filename"]
        if sha256_file(file) != pin["sha256"]:
            raise ReleaseError("Unverified phone dependency source.")
        if package == hook:
            module = "pyi_rth_cryptography_openssl"
            path = pin["top_level"] + "/_pyinstaller_hooks_contrib/rthooks/" + module + ".py"
            with tarfile.open(file, "r:gz") as upstream:
                _compare(marshal.loads(archive.extract(module)), upstream.extractfile(path).read())
            continue
        expected = {n for n in pyz.toc if n.split(".")[0] == package}
        if len(expected) != counts[package]:
            raise ReleaseError("Changed phone dependency module count.")
        with tarfile.open(file, "r|gz") as upstream:
            for member in upstream:
                if not member.isfile() or not member.name.endswith(".py"):
                    continue
                name = member.name.partition("/")[2].removeprefix("src/")[:-3]
                name = name.replace("/", ".").removesuffix(".__init__")
                if name in expected:
                    _compare(pyz.extract(name), upstream.extractfile(member).read())
                    expected.remove(name)
        if expected:
            raise ReleaseError("Missing phone dependency source module.")
    return {**counts, hook: 1}


def check_embedded(exe: Path, source: Path, sdist: Path, pins: dict, archives: Path) -> dict:
    from PyInstaller.archive.readers import CArchiveReader

    archive = CArchiveReader(str(exe))
    boot = {
        "struct", "pyimod01_archive", "pyimod02_importers", "pyimod03_ctypes", "pyimod04_pywin32",
        "pyiboot01_bootstrap", "pyi_rth_inspect", "pyi_rth_pkgutil", "pyi_rth_multiprocessing",
        "pyi_rth_pyside6", "pyi_rth_cryptography_openssl", "run", "PYZ.pyz",
    }
    if set(archive.toc) != boot:
        raise ReleaseError("Unexpected executable payload.")
    for name in boot - {"PYZ.pyz"}:
        if _scan_blocks(io.BytesIO(archive.extract(name)), allow_qt_vendor_path=False):
            raise ReleaseError("Unexpected bootloader data.")
    _compare(marshal.loads(archive.extract("run")), (source / "run.py").read_bytes())
    pyz = archive.open_embedded_archive("PYZ.pyz")
    roots = {name.split(".")[0] for name in pyz.toc} - sys.stdlib_module_names
    if roots != PYZ_PACKAGES:
        raise ReleaseError("Unreviewed embedded Python package set.")
    matched = _upstream_modules(pyz, sdist)
    phone = _phone_modules(archive, pyz, pins, archives)
    checked = []
    signals = []
    for name in sorted(pyz.toc):
        raw = pyz.extract(name, raw=True)
        if raw is None:
            if name not in {"tools", "tools.dev", "winrt", "winrt.windows", "winrt.windows.storage"}:
                raise ReleaseError("Unexpected Python namespace.")
            continue
        if name.split(".")[0] in {"music_vault", "tools"}:
            file = source.joinpath(*name.split("."))
            file = file / "__init__.py" if file.is_dir() else file.with_suffix(".py")
            _compare(pyz.extract(name), file.read_bytes())
            checked.append(name)
        issues = _scan_blocks(io.BytesIO(raw), allow_qt_vendor_path=False)
        if issues:
            if name not in matched:
                raise ReleaseError("Unexpected sensitive-data finding in a frozen module.")
            signals.append([name, issues])
    if sha256_bytes(json.dumps(signals, separators=(",", ":")).encode()) != VENDOR_SIGNALS:
        raise ReleaseError("Unexpected upstream extractor signatures.")
    return {
        "python_modules": len(pyz.toc), "python_packages": sorted(roots),
        "upstream_modules_checked": len(matched), "vendor_only_signals": len(signals),
        "application_modules_checked": checked, "phone_dependency_modules_checked": phone,
    }


def _same_artwork(packaged: Path, original: Path) -> bool:
    # Windows git archive can export CRLF for SVGs checked out as LF.
    # Keep every other byte, including whitespace, significant.
    if packaged.suffix.casefold() == ".svg":
        return (packaged.read_bytes().replace(b"\r\n", b"\n")
                == original.read_bytes().replace(b"\r\n", b"\n"))
    return sha256_file(packaged) == sha256_file(original)


def verify_payload(root: Path, source: Path, inventory: dict, pins: dict, archives: Path) -> dict:
    records = canonical_file_records(root)
    vendor = [r for r in records if r["path"].startswith("_internal/")
              and not r["path"].startswith("_internal/assets/")
              and r["path"] != "_internal/base_library.zip"]
    if canonical_payload_hash(vendor) != VENDOR_PAYLOAD:
        raise ReleaseError("Unexpected vendor payload. Review exact binary, data and notice changes.")
    files = {r["path"] for r in records}
    assets = {"_internal/" + f.relative_to(source).as_posix() for f in safe_files(source / "assets/icons")}
    if (files != {"MusicVault.exe", "_internal/base_library.zip", *assets, *(v["path"] for v in vendor)}
            or any(not _same_artwork(root / path, source / path.removeprefix("_internal/"))
                   for path in assets)):
        raise ReleaseError("Unexpected archive entry or untracked artwork.")
    with zipfile.ZipFile(root / "_internal/base_library.zip") as base:
        if sha256_bytes("\n".join(sorted(base.namelist())).encode()) != PYTHON_FILES:
            raise ReleaseError("Unexpected base Python library.")
    exe = root / "MusicVault.exe"
    if _pe_version(exe)[:2] != ("1.1.0.0", "1.1.0.0"):
        raise ReleaseError("Stale official EXE version.")
    owners = native_map(inventory, files)
    if len(owners) != 139:
        raise ReleaseError("Native coverage changed.")
    sdist = archives / pins["yt-dlp"]["filename"]
    if sha256_file(sdist) != pins["yt-dlp"]["sha256"]:
        raise ReleaseError("Unverified extractor source.")
    return {
        "executable_sha256": sha256_file(exe), "vendor_hash": VENDOR_PAYLOAD,
        "native_owners": owners, **check_embedded(exe, source, sdist, pins, archives),
    }
