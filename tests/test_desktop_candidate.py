from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from tools.release import candidate as rc
from tools.release import candidate_inventory as inventory
from tools.release import candidate_notices as notices
from tools.release import candidate_verify as verify
from tools.release import frozen_metadata as metadata
from tools.release.release_common import (
    ReleaseError, canonical_file_records, load_license_inventory, sha256_file,
)
from tools.release.verify_portable_release import verify_external_zip_checksum


def test_desktop_overlay_is_complete_and_has_no_release_authority():
    base = load_license_inventory()
    changes, rows = inventory.reviewed_sources()
    current = inventory.candidate_inventory()
    assert len(rows) == 44
    assert len(current["components"]) == 98
    assert changes["public_distribution_approved"] is current["public_distribution_approved"] is False
    components = {item["component"]: item for item in current["components"]}
    assert components[inventory.FFMPEG]["version"] == "9.0.2"
    assert components[inventory.QT_LIBS]["version"] == "6.12.1"
    assert components["V8"]["source_archive"] == "deno-v8-15.8.62.23.tar.gz"
    assert components["astring"]["source_archive"] == "astring-1.9.0.tar.gz"
    assert components["meriyah"]["source_archive"] == "meriyah-7.4.2.tar.gz"
    assert components["XSVG arc-handling code in Qt GUI"]["embedded_in_artifacts"] == [
        "_internal/PySide6/Qt6Gui.dll",
    ]
    assert sum(map(len, changes["additional_native_paths"].values())) == 54
    assert components["OpenSSL for cryptography"]["version"] == "4.1.1"
    assert components["OpenSSL for cryptography"]["embedded_in_artifacts"] == components["cryptography"]["artifact_patterns"]
    assert components["segno"]["version"] == "1.6.6"
    assert components["PyInstaller OpenSSL runtime hook"]["license_identifier"] == "Apache-2.0"
    assert {"cffi", "cryptography", "pycparser", "segno"} <= verify.PYZ_PACKAGES
    assert {"pkg_resources", "setuptools", "_distutils_hack"}.isdisjoint(verify.PYZ_PACKAGES)
    assert all(c["license_identifier"] and c["license_source"] for c in components.values())
    assert "6.11.1" not in json.dumps(current)
    assert "7.1.3" not in json.dumps(current)
    assert base == load_license_inventory()
    assert len(base["components"]) == 74


def test_overlay_and_cargo_change_fail_closed(monkeypatch, tmp_path):
    path = tmp_path / "candidate.json"
    altered = json.loads(inventory.OVERLAY.read_bytes())
    altered["public_distribution_approved"] = True
    path.write_text(json.dumps(altered))
    monkeypatch.setattr(inventory, "OVERLAY", path)
    with pytest.raises(ReleaseError, match="inventory changed"):
        inventory.reviewed_sources()
    with pytest.raises(ReleaseError, match="Cargo"):
        notices.cargo_projection({"crates": [], "licenses": []})


def test_missing_multiple_and_unmapped_native_owners():
    item = {"component": "A", "artifact_patterns": ["_internal/foo*.dll"]}
    data = {"components": [item]}
    files = {"_internal/FOO.dll"}
    assert inventory.native_map(data, files) == {"_internal/FOO.dll": "A"}
    with pytest.raises(ReleaseError, match="Uncovered"):
        inventory.native_map(data, files | {"extra.pyd"})
    with pytest.raises(ReleaseError, match="ambiguous"):
        inventory.native_map({"components": [item, item]}, files)
    item["embedded_in_artifacts"] = ["_internal/other.dll"]
    with pytest.raises(ReleaseError, match="Missing"):
        inventory.native_map(data, files)


def test_dist_info_preserves_discovery_and_notices_but_never_local_installer_records(tmp_path):
    wheel = tmp_path / "sample-1.dist-info"
    wheel.mkdir()
    raw = "Name: sample\r\nVersion: 1\r\n\r\nuntrusted long description"
    files = {"METADATA": raw, "WHEEL": "headers", "licenses/NOTICE.txt": "notice",
             "LICENSE.rst": "terms", "direct_url.json": "local source", "RECORD": "file list",
             "INSTALLER": "installer", "REQUESTED": "", "entry_points.txt": "hooks"}
    for name, value in files.items():
        path = wheel / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(value.encode())
    work = tmp_path / "work"
    collected = metadata.frozen_metadata([(str(wheel), wheel.name)], work)
    assert {Path(p).name for p, _ in collected} == {
        "METADATA", "WHEEL", "NOTICE.txt", "LICENSE.rst", "entry_points.txt",
    }
    raw_hook = [(str(Path(wheel.name) / name), str(wheel / name), "DATA") for name in files]
    hook = {Path(k).name: Path(p) for k, p, _ in metadata.clean_collected_metadata(raw_hook, work)}
    assert set(hook) == {Path(p).name for p, _ in collected}
    assert hook["METADATA"].read_bytes() == b"Name: sample\nVersion: 1\n\n"
    assert hook["NOTICE.txt"].read_bytes() == b"notice"
    assert (wheel / "METADATA").read_bytes() == raw.encode()
    (wheel / "METADATA").write_bytes(b"Version: 1")
    with pytest.raises(ValueError, match="identity"):
        metadata.frozen_metadata([(str(wheel), wheel.name)], work)


@pytest.mark.parametrize("name", ["ffprobe.exe", "ffmpeg.exe", "user.sqlite3", "song.flac",
                                  "data/settings", "extra.zip", "youtube_api_key.txt"])
def test_portable_scan_has_no_candidate_exemptions_for_private_content(tmp_path, name):
    path = tmp_path / name
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"fixture")
    with pytest.raises(ReleaseError, match="Forbidden"):
        verify.scan_package(tmp_path)


def test_vendor_filename_does_not_grant_a_path_exception(tmp_path):
    exe = tmp_path / inventory.DENO
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ" + b"C:" + b"\\Users\\" + b"runneradmin\\path")
    with pytest.raises(ReleaseError, match="sensitive"):
        verify.scan_package(tmp_path)


def test_crypto_runner_evidence_is_pinned_to_exact_bytes_and_location(tmp_path, monkeypatch):
    path = tmp_path / verify.CRYPTO_RUST
    path.parent.mkdir(parents=True)
    prefix = b"C:" + b"\\Users\\"
    record = prefix + b"runneradmin\\.cargo\\registry\\"
    data = b"MZ" + record * 170
    path.write_bytes(data)
    with pytest.raises(ReleaseError, match="sensitive"):
        verify.scan_package(tmp_path)
    monkeypatch.setattr(verify, "CRYPTO_RUST_SHA256", sha256_file(path))
    verify.scan_package(tmp_path)
    path.write_bytes(data + b"changed")
    with pytest.raises(ReleaseError, match="sensitive"):
        verify.scan_package(tmp_path)
    path.write_bytes(data)
    path.rename(path.with_name("different.pyd"))
    with pytest.raises(ReleaseError, match="sensitive"):
        verify.scan_package(tmp_path)


@pytest.mark.parametrize("change", ["count", "directory", "extra-profile", "other-finding"])
def test_unexpected_runner_or_secret_signal_fails_even_with_matching_digest(tmp_path, monkeypatch, change):
    path = tmp_path / verify.CRYPTO_RUST
    path.parent.mkdir(parents=True)
    prefix = b"C:" + b"\\Users\\"
    record = prefix + b"runneradmin\\.cargo\\registry\\"
    data = b"MZ" + record * 170
    path.write_bytes({
        "count": data + record,
        "directory": data.replace(b".cargo", b"desktop", 1),
        "extra-profile": data + prefix + b"unexpected\\path",
        "other-finding": data + b"Bearer " + b"x" * 32,
    }[change])
    monkeypatch.setattr(verify, "CRYPTO_RUST_SHA256", sha256_file(path))
    with pytest.raises(ReleaseError, match="sensitive"):
        verify.scan_package(tmp_path)


def test_only_svg_line_endings_can_differ_in_exported_artwork(tmp_path):
    original = tmp_path / "original"
    original.write_bytes(b"icon\r\n")
    for ext in ("svg", "png", "ico"):
        copy = tmp_path / ("art." + ext)
        copy.write_bytes(b"icon\n")
        assert verify._same_artwork(copy, original) is (ext == "svg")
        copy.write_bytes(b"modified\r\n")
        assert not verify._same_artwork(copy, original)


def test_phone_dependency_source_mismatch_stops_before_import(tmp_path):
    archive = tmp_path / "source.tar.gz"
    archive.write_bytes(b"not the pinned archive")
    pins = {"cryptography": {"filename": archive.name, "sha256": "0" * 64}}
    with pytest.raises(ReleaseError, match="Unverified phone dependency"):
        verify._phone_modules(None, None, pins, tmp_path)


def test_candidate_rejects_stale_module_and_dirty_tree(monkeypatch):
    code = compile("answer = 1", "example.py", "exec")
    with pytest.raises(ReleaseError, match="differs"):
        verify._compare(code, b"answer = 2")
    monkeypatch.setattr(rc, "git_value", lambda *args: " M tracked")
    with pytest.raises(ReleaseError, match="clean committed"):
        rc._snapshot()


def test_internal_zip_verification_checks_actual_contents_and_checksum(tmp_path):
    tree = tmp_path / "fixture"
    tree.mkdir()
    (tree / "notes").write_bytes(b"One")
    expected = canonical_file_records(tree)
    meta = rc._pack_verified(tree, tmp_path, expected)
    path = tmp_path / meta["filename"]
    assert sha256_file(path) == meta["sha256"]
    with zipfile.ZipFile(path) as archive:
        assert archive.namelist() == ["fixture/notes"]
    with path.open("ab") as f:
        f.write(b"modified")
    with pytest.raises(ReleaseError, match="checksum"):
        verify_external_zip_checksum(path)
    other = tmp_path / "new-attempt"
    other.mkdir()
    (tree / "notes").write_bytes(b"Two")
    with pytest.raises(ReleaseError, match="round-trip"):
        rc._pack_verified(tree, other, expected)
