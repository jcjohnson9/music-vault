# Music Vault portable binary: third-party notices

This document describes the **v1.0.0** portable release. For the internal
1.1 build see [candidate scope and notices](docs/CANDIDATE.md). Its offline
rehearsal generates a separate inventory from the exact dependency set.

Music Vault's own source files remain licensed under the repository's MIT
License. The portable Windows application is a combined distribution that also
contains third-party software under other licenses. It is not an MIT-only binary.

The combined executable is distributed under GPL-3.0-or-later because it embeds
Mutagen (GPL-2.0-or-later), with the PyInstaller bootloader exception and the
separate terms of every other bundled component preserved. Qt/PySide and the
FFmpeg libraries used internally by Qt Multimedia are dynamically replaceable
one-folder components under LGPL terms. Music Vault does not bundle the
`ffmpeg.exe` or `ffprobe.exe` command-line tools.

Exact component versions, license identifiers, artifact mappings, license-text
locations, and source locations are recorded in
`tools/release/third_party_licenses.json`. The portable package includes the
applicable texts in its `licenses/` directory, and the companion source-
compliance archive contains the exact tagged Music Vault source, build materials,
license inventory, and hash-pinned unmodified corresponding-source archives.

The fail-closed inventory contains 74 exact component/version records. It covers
CPython and its native dependencies; PySide6/Qt/Shiboken; every binary/source-
proven embedded Qt algorithm, data set, header-derived component, image codec,
and multimedia dependency; Mutagen; yt-dlp; musicbrainzngs; Requests and its
bundled dependencies; PyInstaller's runtime; OpenSSL and SQLite; the Qt
Multimedia FFmpeg 7.1.3 libraries and their copied-code notices; and Microsoft
redistributable runtime files. The exact list is intentionally machine-readable
rather than duplicated incompletely here. Copyright and trademark rights remain
with their respective owners.

The companion compliance archive carries exact hash-pinned source for every
bundled FOSS runtime component. Microsoft runtime DLLs remain subject to their
redistribution terms and are treated as compiler/runtime System Libraries.

For the corrective v1.0.0 publication, corresponding-source retrieval remains
fail closed: every archive is constrained to declared authoritative HTTPS
origins, a pinned hash, response bounds, expected archive format, and safe
member/link structure. Component-specific internal checks are enforced where
the audited inventory declares them; the zlib 1.3.1 record additionally checks
its exact root, required implementation/header/license files, internal version,
and license identity. Cached archives undergo the same applicable validation.
The release manifest distinguishes the immutable tagged application source
from the later corrective release-tooling source.

This notice states the release's factual packaging and licensing basis; it is
not legal advice.

## Discogs catalogue service

Discogs is an optional network service and is not bundled with Music Vault.
Users supply their own personal token and remain responsible for complying with
the current Discogs API terms. Catalogue text returned through the API is made
available by Discogs under CC0; accepted fields are stored locally with source
provenance, confidence, provider reference, and fetch time.

Discogs images are governed separately and are not treated as CC0 catalogue
text. Music Vault may retain a validated front image only in private runtime
storage to fill a true artwork gap. It does not automatically replace valid
artwork, embed a Discogs image into an audio file, commit an image, or include
one in a public package. Provider-page attribution is preserved with accepted
Discogs metadata and artwork.

This application uses Discogs’ API but is not affiliated with, sponsored or
endorsed by Discogs. “Discogs” is a trademark of Zink Media, LLC.

## V1.1 development: Windows transport controls

The development EXE includes the six PyWinRT 3.2.1 runtime/projection packages
for Foundation, Foundation.Collections, Media, Media.Interop and Storage.Streams.
Their complete [MIT notice](licenses/PYWINRT-3.2.1-MIT.txt) is retained from
upstream commit `21cbd0fd7ff91422ed76b4e3611d3fb52716e017`, including the
Microsoft and David Lechner copyright notices. The dependency
`typing_extensions` 4.16.0 retains its complete
[license text](licenses/TYPING-EXTENSIONS-4.16.0-LICENSE.txt). Both texts are
included with the development EXE; Windows itself supplies the system media
and taskbar services. Music Vault's source license remains MIT.

These additions do not change the immutable v1.0.0 package or its corresponding
source. A public V1.1 package still requires a fresh complete binary inventory,
source-compliance review and release verification, including the newer
acquisition dependencies. Development build success is not publication approval.
