# Music Vault 1.1 desktop candidate

Workflow class: **milestone or release-candidate batch**. This is an internal,
unpublished Windows rehearsal. The application remains on the development
channel. Do not create a release, change a tag or treat this report as
permission to distribute a binary. The published v1.0.0 overlay stays separate.

Acceptance covers the integrated listening interface, responsive search,
Windows controls, motion, offline acquisition capability, non-destructive
discovery, backup safety, and an actual portable first and second launch.
Measure packaged startup and library scale. Check the exact dependency set,
native and embedded inventory, private-content boundaries, corresponding
sources, notices, and reproducibility against the candidate tree.

Use disposable synthetic libraries. No real synchronization, credential
access, personal playback or bulk edits. A live schema 10 to 11 upgrade needs
separate, explicit consent. Existing rollback material is not scratch space.

## Rehearsal and distribution boundary

The clean development checkout and its official one-folder build are inputs.
The legacy public pipeline and its inventory are not candidate builders. This
offline tool writes only to a **new temporary directory**. It will not fetch
anything, tag a revision, upload files, sign a binary or approve distribution.

```powershell
.\.venv\Scripts\python.exe -B -m tools.release.candidate --sources <reviewed-cache> --cargo-about <private-report.json> --crate-cache <crate-cache>
```

Use Python 3.11.9 and `requirements-release.txt`. Provide the exact 31 new
source archives in `tools/release/candidate_1_1.json`; the other 13 come from
the existing ignored v1.0.0 source cache. The source ZIP includes the exact
Git snapshot and the archives checked against their pinned digests and
internal versions. Both ZIPs are extracted and compared file by file, not
just opened. Check `rehearsal.json` in the temporary output for the hashes.
Compare payload hashes between runs on the same build. A new EXE build is
not claimed to be byte-identical.

Use cargo-about 0.9.3 offline with Deno's locked Windows MSVC runtime graph,
excluding build and development dependencies. Never include its raw report:
it contains local paths. Only the reviewed package/version/license projection
and upstream notices are accepted. All 785 Deno registry sources are checked
against Deno's Cargo.lock; workspace sources are in the Deno tarball. The
inventory is a notice superset, not a claim that every optional code path
is linked. The EJS parser and generator sources match its npm lockfile.
The V8 revision follows rusty_v8 158.0.0. Changing a dependency requires
reviewing its sources and terms, rather than just updating an expected hash.

The Windows sender uses Segno for local QR rendering and cryptography for
ephemeral X.509 certificates. Include the latter's 33 locked registry sources
in the same crate cache. Their own checksums, manifests and notices are
checked separately from Deno's. The candidate also includes the matching
OpenSSL 4.1.1 source for that Windows wheel, distinct from CPython's SSL,
and cffi's bundled x86/x64 libffi notices. The Apache-2.0 OpenSSL runtime
hook is from pyinstaller-hooks-contrib 2026.6. The optional C compiler shim
and setuptools are not part of this executable. The Android application source
is part of the Git snapshot, but **no APK**, keystore, pairing material,
phone library or public Android distribution is included in this rehearsal.

The candidate checks executable resources, all native mappings, vendor files,
the base Python archive, the packaged application modules and the bootloader
inventory. The only accepted upstream scan signals are the reviewed extractor
signatures in code matching the verified yt-dlp sources and exact Windows
build-runner records in two unmodified, hash-pinned upstream binaries: Deno
and the cryptography Rust extension. This does not change the public scanner.

For independent verification, the [PyPI 51.0.1 wheel](https://pypi.org/project/cryptography/51.0.1/#files)
`cryptography-51.0.1-cp311-abi3-win_amd64.whl` has SHA-256
`4cff43c6fde29acf0466adca952a9be5832e08fc4486d2e2bc500578b15c4854`.
Its `cryptography/hazmat/bindings/_rust.pyd` has SHA-256
`2ae1a27cbab160132751b03aea62b83a397ba1c050e17e786204c1061dc3468b`
and exactly 170 upstream runner Cargo paths. An altered binary, different
location, additional profile or separate sensitive-data finding still fails.

## Internal portable use

Extract the entire folder into an empty writable location. The marker keeps
private data beside the EXE. First use creates and verifies the blank library
in a single transaction, avoiding a separate disk flush per table or index.
An interrupted setup can be retried without a partial schema. This does not
change existing libraries. Check first and second launch from elsewhere,
in an isolated profile with no providers or secrets. No media, API credentials
or external FFmpeg command-line executables are included. For normal source
use, read `docs/ACQUISITION.md` and `docs/AUTHORIZED_USE.md`.

The application source is MIT. Retain the GPL-3.0-or-later composite terms
for the binary with Mutagen, the PyInstaller exception, and the individual
notices in `third-party-inventory.json`. Qt 6.12.1, PySide and Shiboken are
replaceable under the LGPL option. FFmpeg 9.0.2 is a set of separate shared
libraries used by Qt Multimedia. No restriction is placed on replacement
or reverse engineering for debugging modifications to those libraries.
See `licenses/qt-attrib/INDEX.md` for the full Qt notice set, including
additional multimedia sources. See the Deno, V8 and TypeScript notices for
the acquisition runtime. Before **any** public distribution, separately
review the toolchain and corresponding-source obligations, redistributable
terms, signed release provenance and complete public release pipeline.
The development artifacts do not satisfy a public release authorization.
