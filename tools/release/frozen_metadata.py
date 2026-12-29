"""Keep distribution discovery and license notices, not installer records."""

from __future__ import annotations

from email.parser import BytesHeaderParser
from pathlib import Path


def frozen_metadata(entries, build_dir: Path) -> list[tuple[str, str]]:
    """Handle PyInstaller copy_metadata directories before and after hooks.

    Keep the original email headers. The long PyPI description below the
    first blank line isn't metadata used by the app; it can contain examples
    of user paths. Never ship a wheel's local download URL or file list.
    """
    result = []
    for origin, target in entries:
        folder = Path(origin)
        if (not folder.is_dir() or folder.name != target
                or not target.endswith(".dist-info") or folder.is_symlink()):
            raise ValueError("Expected a standard wheel metadata directory")
        raw = (folder / "METADATA").read_bytes().replace(b"\r\n", b"\n")
        headers = raw.partition(b"\n\n")[0]
        parsed = BytesHeaderParser().parsebytes(headers)
        if not parsed.get("Name") or not parsed.get("Version"):
            raise ValueError("Missing wheel identity")
        compact = build_dir / "wheel-info" / target / "METADATA"
        compact.parent.mkdir(parents=True, exist_ok=True)
        compact.write_bytes(headers + b"\n\n")
        result.append((str(compact), target))
        for path in sorted(folder.rglob("*")):
            if path.is_symlink():
                raise ValueError("Unexpected wheel metadata link")
            if path.is_file() and keep_metadata(path.relative_to(folder)) and path.name != "METADATA":
                result.append((str(path), str(Path(target) / path.relative_to(folder).parent)))
    return result


def keep_metadata(relative: Path) -> bool:
    parts = relative.parts
    return (
        bool(parts) and parts[0].casefold() == "licenses"
        or len(parts) == 1 and (
            relative.name in {"METADATA", "entry_points.txt", "top_level.txt", "WHEEL"}
            or relative.name.upper().startswith(("LICENSE", "COPYING", "NOTICE", "COPYRIGHT"))
        )
    )


def clean_collected_metadata(datas, build_dir: Path):
    """A PyInstaller dependency hook may also have requested the entire wheel."""
    for target, source, kind in datas:
        path = Path(target)
        if not any(part.endswith(".dist-info") for part in path.parts):
            yield target, source, kind
            continue
        if not path.parts[0].endswith(".dist-info") or not keep_metadata(Path(*path.parts[1:])):
            continue
        if path.name == "METADATA":
            compact = build_dir / "wheel-info" / path
            if not compact.exists():
                frozen_metadata([(str(Path(source).parent), path.parts[0])], build_dir)
            source = str(compact)
        yield target, source, kind
