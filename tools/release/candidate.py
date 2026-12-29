"""Offline Windows rehearsal only. No tag, dispatch, upload or stable build override."""

from __future__ import annotations

import argparse
import json
import shutil
import tempfile
from pathlib import Path

from .build_portable_release import _export_git_commit, _verified_build_environment
from .candidate_inventory import candidate_inventory, reviewed_sources
from .candidate_notices import emit_candidate_notices
from .candidate_verify import scan_package, verify_payload
from .fetch_compliance_sources import _validate_cached_source
from .release_common import (
    APP_VERSION, PORTABLE_MARKER, PRODUCT_NAME, PROJECT_ROOT, RELEASE_CHANNEL,
    ReleaseError, canonical_file_records, canonical_payload_hash, deterministic_zip,
    git_tree_entries_at, git_value, is_reparse_or_link, safe_files, sha256_file, write_json,
)
from .verify_portable_release import (
    safe_extract, verify_external_zip_checksum, verify_tagged_source_snapshot,
)

IDENTITY = "MusicVault-1.1.0-Internal"
DIST = PROJECT_ROOT / "dist/MusicVault"
LEGACY_CACHE = PROJECT_ROOT / "release_artifacts/.source-cache"


def _snapshot() -> str:
    if APP_VERSION != "1.1.0" or RELEASE_CHANNEL != "development":
        raise ReleaseError("This rehearsal is limited to the 1.1.0 development line.")
    if git_value("status", "--porcelain", "--untracked-files=normal"):
        raise ReleaseError("A clean committed source snapshot is required.")
    return git_value("rev-parse", "HEAD")


def _copy_sources(cache: Path, dest: Path) -> tuple[dict, dict]:
    changes, rows = reviewed_sources()
    pins = {r["component"]: r for r in changes["corresponding_source_archives"]}
    current = {p["filename"] for p in pins.values()}
    dest.mkdir()
    digests = {}
    for row in rows:
        name = row["filename"]
        original = (cache if name in current else LEGACY_CACHE) / name
        if not original.is_file() or is_reparse_or_link(original):
            raise ReleaseError("Missing or unsafe cached source: " + name)
        # Validate the exact bytes that will be packaged, not a previous check
        # of a mutable cache entry. No offline->network fallback.
        shutil.copyfile(original, dest / name)
        _validate_cached_source(dest / name, row)
        digests[name] = row["sha256"]
    return pins, digests


def _documents(root: Path, source: Path, inventory: dict) -> None:
    for document in ["LICENSE", "docs/AUTHORIZED_USE.md", "docs/CANDIDATE.md"]:
        shutil.copyfile(source / document, root / Path(document).name)
    for component in inventory["components"]:
        for notice in component["license_source"].split("; "):
            if notice == "https://visualstudio.microsoft.com/license-terms/":
                continue
            target = root / notice
            if not target.exists() and notice.startswith("licenses/") and (source / notice).is_file():
                shutil.copyfile(source / notice, target)
            if not target.is_file() or not target.stat().st_size:
                raise ReleaseError("Unresolved notice: " + notice)
    write_json(root / "third-party-inventory.json", inventory)
    lines = [
        "# Music Vault 1.1.0 — internal candidate only",
        "",
        "Do not redistribute. See CANDIDATE.md, GPL-3.0 and the individual terms below.",
        "The matching source package includes the exact application tree, corresponding",
        "source archives, Cargo checksums and the Qt module notice index.",
        "",
    ]
    for row in inventory["components"]:
        lines.append(f"- {row['component']} {row['version']} — {row['license_identifier']}: {row['license_source']}")
    (root / "THIRD_PARTY_NOTICES.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _pack_verified(root: Path, output: Path, expected: list[dict]) -> dict:
    target = output / (root.name + ".zip")
    deterministic_zip(root, target, prefix=root.name)
    digest = sha256_file(target)
    target.with_suffix(".zip.sha256").write_text(digest + "  " + target.name + "\n", encoding="ascii")
    verify_external_zip_checksum(target)
    extracted = safe_extract(target, output / ("verified-" + root.name))
    if extracted.name != root.name or canonical_file_records(extracted) != expected:
        raise ReleaseError("ZIP did not round-trip exactly: " + target.name)
    return {"filename": target.name, "sha256": digest, "bytes": target.stat().st_size,
            "files": len(expected), "payload_sha256": canonical_payload_hash(expected)}


def rehearse(cache: Path, report: Path, registry: Path) -> Path:
    commit = _snapshot()
    environment = _verified_build_environment()
    # A new, exclusive location each time. Never overwrite dist, a portable
    # installation, a source cache or any user-specified destination.
    temp = Path(tempfile.gettempdir()).resolve()
    if temp.is_relative_to(PROJECT_ROOT.resolve()):
        raise ReleaseError("The rehearsal needs an isolated temporary directory.")
    output = Path(tempfile.mkdtemp(prefix="MV11_", dir=temp))
    print("Internal candidate workspace:", output.name, flush=True)
    portable = output / (IDENTITY + "-Windows")
    compliance = output / (IDENTITY + "-Sources")
    compliance.mkdir()
    source = compliance / "application"
    _export_git_commit(source, commit)
    if (len(safe_files(source)) != len(git_tree_entries_at(PROJECT_ROOT, commit))
            or verify_tagged_source_snapshot(source, commit)):
        raise ReleaseError("Source archive is not the exact committed snapshot.")
    archive_dir = compliance / "upstream"
    pins, checks = _copy_sources(cache, archive_dir)
    print("Verified source archives:", len(checks), flush=True)
    inventory = candidate_inventory()
    portable.mkdir()
    for file in safe_files(DIST):
        destination = portable / file.relative_to(DIST)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(file, destination)
    proof = verify_payload(portable, source, inventory, pins, archive_dir)
    notices = emit_candidate_notices(archive_dir, pins, portable / "licenses", report, registry)
    _documents(portable, source, inventory)
    write_json(portable / PORTABLE_MARKER, {
        "schema_version": 1, "product": PRODUCT_NAME, "version": APP_VERSION,
        "portable": True, "data_directory": "data",
    })
    write_json(portable / "candidate.json", {
        "application_version": APP_VERSION, "channel": RELEASE_CHANNEL,
        "application_commit": commit, "tooling_commit": commit,
        "public_distribution_approved": False, "environment": environment,
        "source_archives": checks, "attributions": notices, "frozen": proof,
    })
    scan_package(portable)
    for name in ("candidate.json", "third-party-inventory.json", "THIRD_PARTY_NOTICES.md", "CANDIDATE.md"):
        shutil.copyfile(portable / name, compliance / name)
    shutil.copytree(portable / "licenses", compliance / "licenses")
    portable_records = canonical_file_records(portable)
    write_json(compliance / "portable-payload.json", portable_records)
    print("Verified frozen, notices, privacy and source mapping.", flush=True)
    packages = [_pack_verified(portable, output, portable_records),
                _pack_verified(compliance, output, canonical_file_records(compliance))]
    if _snapshot() != commit or sha256_file(DIST / "MusicVault.exe") != proof["executable_sha256"]:
        raise ReleaseError("Build or source changed during acceptance.")
    write_json(output / "rehearsal.json", {
        "commit": commit, "packages": packages, "public_distribution_approved": False,
    })
    print(json.dumps(packages, indent=2))
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sources", required=True, type=Path)
    parser.add_argument("--cargo-about", required=True, type=Path)
    parser.add_argument("--crate-cache", required=True, type=Path)
    args = parser.parse_args()
    rehearse(args.sources, args.cargo_about, args.crate_cache)
