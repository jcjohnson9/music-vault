# Music Vault · Android offline companion

Workflow class: **ordinary implementation batch**. Scope: the explicitly
requested Android companion and its local desktop transfer surface. Not a
release, a cloud service, a new provider login or a whole-library mirror.

- The PC is authoritative. Offer only chosen local playlists and downloaded
  items from selected source playlists. Preserve memberships, shared track
  identity, playlist order, local artwork and original audio bytes.
- The PC listens only during an explicitly opened, revocable home-network
  session. A fresh QR binds the exact session certificate and a random access
  capability. No public URLs, port forwarding, multicast, Internet account,
  stored credentials, background server or cloud metadata.
- On Android, review the selection before transfer, verify each file, keep
  the previous library usable after failures and listen offline from private
  storage. A phone removal must never delete desktop music.
- Test with disposable synthetic data. No personal Wi-Fi shares, device
  connections or manual playback during engineering gates. Verify the
  official Windows target, app and protocol; report physical-device checks
  separately. No release signing, Play submission or public artifacts.

## Try it

This is a **private development preview**, not a Play Store release. It
requires Android 8.0 (API 26) or newer, a rear camera, and a private home
network. Use the matching Windows 1.1 build, not the public 1.0.0 binary.
The phone is a listener, not a remote control for Windows.

1. Copy the locally built `MusicVault-preview.apk` to your phone, for example
   by USB. Open that file on your phone. If Android asks for permission to
   install from that source, allow only the file manager you used for the
   transfer and turn the permission back off afterward. Do not disable Play
   Protect. A debug-signed build is for personal testing, **not sharing**.
2. Connect the phone to your home Wi-Fi. The PC may use Ethernet on that
   same network. On the PC use **Sync Center → Send to Android** or
   `Ctrl+K` → **Android**. You do not need to start a provider sync.
3. Tick the playlists you want. A **Source** is the local, active membership
   of one of your saved sources; a **Playlist** uses the local playlist's
   order. **Review transfer** checks the local files; nothing listens yet.
   Check the count, exclusions, size and PC network adapter. Use **Change
   selection** to revise it, or **Show pairing code** to begin.
4. On the phone choose **Sync from PC → Scan pairing code**. Allow camera
   access and, on Android 17+, local network access when prompted. Scan
   only your own PC screen. The code grants access: don't photograph,
   forward or screen-share it. Anyone with the code can connect first.
   If the code disappears before you scan, use **Stop sharing**.
5. Check which playlists will be added or updated, space needed, and how
   many files are reusable. Choose **Save offline**. Keep both screens open
   until the phone reports **Ready offline**. If the PC missed the final
   receipt, close the sharing window; the saved phone library still works.
6. Try a short playlist first. Once saved, disconnect Wi-Fi or switch to
   airplane mode. Open a playlist, search title/artist/album, and tap a
   song. The bottom player expands to artwork, elapsed time, seeking,
   previous/next, shuffle and repeat. Lock-screen playback uses Android's
   media session. Device decoder and output support vary; the app never
   silently transcodes a song to work around that.

   On short screens, search takes priority. The large playlist header folds
   away, and the mini-player can hide while the keyboard is open. Dismiss
   the keyboard to get the extra space back. This doesn't stop playback.

### Later changes and recovery

- This is on-demand, **one way**, PC to phone. Scan a fresh code to update
  just the lists you select. List identities are stable across renames in
  the same library. Updated lists reflect the new selection, including
  removals, hidden songs and unavailable entries. An entirely unavailable
  playlist is refused rather than replacing a working list with nothing.
  Other lists retain their songs and metadata. Local playlist order is
  preserved; source lists collapse repeated references to a canonical track.
- Original bytes, including any embedded tags, are copied without retagging
  or recompression. The displayed title, artist, album, duration and eligible
  local cover travel separately. Art is never fetched by the phone.
  Manually cleared covers stay clear. Neutral record sleeves are placeholders.
  Identical audio or artwork is stored once. Equal audio bytes don't erase
  distinct song titles or playlist entries.
- Unplugging or leaving the transfer keeps the last complete library.
  Start again with a fresh QR; verified files are reusable, partial files
  aren't. The transfer screen can reclaim unreferenced files after an
  interruption. Removing a playlist from its detail page requires confirmation
  and affects only this phone. Uninstalling or clearing app storage removes
  all phone copies. A differently signed build may require uninstalling first.
- Can't connect? Check the selected PC address and the phone's Wi-Fi, not
  cellular. Guest networks, client isolation, VPNs, clock skew or separate
  subnets can block pairing. If Windows prompts, allow only your trusted
  private network. Do **not** forward ports, expose a public listener or
  disable the firewall. Neither camera nor LAN permission is required to
  browse or listen after transfer.
- The catalog, tracks and art stay in the app's private no-backup directory.
  No shared-storage permission, contact list, account, phone pairing record,
  cloud or background sync is required. Normal system media controls can
  display the playing song and artwork, including on the lock screen.
  This preview does not sync favorites, history, queue or lyrics back to the PC.

## On-device and transport boundary

The schema is independent of the desktop database. The PC creates a random
local namespace at `data/android_library_id.txt` on first successful preparation.
Keep it with the library. It isn't a credential. A replacement namespace
represents a different library on the phone.

- An explicit invitation opens **one** selected private IPv4 Wi-Fi or Ethernet
  address on a temporary port. No wildcard bind, browser, URL handler,
  multicast, external DNS, account or automatic device discovery. The
  phone checks its Wi-Fi route and binds to that network. The PC restricts
  incoming addresses to its subnet. The UI never offers the loopback path
  used by automated tests.
- The `mv1` QR carries address, port, an ephemeral certificate SHA-256 pin
  and a single-session random capability. The Android client requires
  TLS 1.2 or later, verifies the exact short-lived leaf and its validity,
  and enables endpoint identification before sending a request. The first
  authenticated manifest request binds a fresh client nonce. No permanent
  trust or system certificate is installed. Close the window to revoke;
  otherwise the invitation ends after the receipt or 30 minutes.
- Request: `MV1 <capability> <client> <manifest|digest|done>` + LF. Reply:
  `MV1 <length>` + LF and exactly that many bytes. Only the manifest and
  its named digest objects can be read. No filesystem parameters, arbitrary
  requests, uploads or remote playback commands. Transfer only files you
  have permission to copy; embedded tags can themselves contain personal
  data. The manifest doesn't include source URLs, provider credentials,
  absolute file locations, the desktop database or status/config files.
- The receiver checks the version, sizes, fields, types, references, unique
  list IDs and digest set before displaying the offer. It verifies each
  incoming file with SHA-256, syncs the temporary file and atomically
  replaces the catalog only after successful validation. An existing
  file is rehashed on each new review. File identity stamps are ephemeral.
- Maximum per selection: 100 lists, 50,000 memberships, 10,000 unique tracks,
  8 MiB of manifest, 2 GiB per audio file, 16 MiB per cover. The saved
  catalog is limited to 500 lists / 32 MiB. Storage estimates reserve
  40 MiB and do not assume that caches can be evicted. No file splitting.
  For large libraries, use smaller playlists and repeat the transfer.

## Build and verify (development)

Use the independent Gradle project in `android/` with JDK 17, Gradle 9.4.1,
Android Gradle Plugin 9.2.1, the Android SDK platform 37.0 and Build Tools
36.0.0. SDK downloads by Gradle are disabled. Set `JAVA_HOME` and
`ANDROID_HOME`, put Gradle on PATH, and prepare the Windows project venv.
The editor is optional: the [Android Studio tools](https://developer.android.com/studio)
are useful for debugging a device, but the build doesn't need the IDE.

```powershell
.\tools\dev\build_android.ps1
# With SDK, Maven and Robolectric runtime artifacts already cached:
.\tools\dev\build_android.ps1 -Offline
```

The helper runs the Android tests with the Windows venv as the synthetic
sender, Android lint, APK assembly and
[signature verification](https://developer.android.com/tools/apksigner).
It doesn't install the result. Output:
`android/build/outputs/apk/preview/MusicVault-preview.apk`. This variant has
debugging disabled, a separate `.preview` app ID and a local development
signature. See **Sync from PC → Open source notices**. Keep the debug key
local and consistent for updates. Never commit APKs, signing material,
per-machine settings, pairing codes or captures.

The UI and store tests use [Robolectric](https://robolectric.org/) on API 35.
The interop test uses real QR pixels from the Python sender with a loopback
socket, synthetic silence and artwork. It exercises the decoder, failed pin,
transfer, receipt, repeat review and offline catalog. An idle
[Media3 session](https://developer.android.com/media/media3/session/background-playback)
exercises queue loading and transport state without starting playback.
The Linux CI job uses `MV_ANDROID_INTEROP` to point to its own Python.
No public APK, release signature, physical radio, camera, Android permission
dialog, hardware decoder or audible result is implied by CI.

The preview uses AndroidX [CameraX](https://developer.android.com/jetpack/androidx/releases/camera)
for the camera and [ZXing](https://github.com/zxing/zxing) for on-device QR
decoding. See [local network permissions](https://developer.android.com/privacy-and-security/local-network-permission)
for the version-dependent LAN prompt. The desktop project and phone share
the protocol, not a process, database or Python interpreter.
