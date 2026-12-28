# Listening workspace

Workflow class: **ordinary implementation batch** on the V1.1 development line.
The portable v1.0.0 release is unchanged.

One search surface, navigable artwork and credits, an adaptable track list
and an accessible queue should make the library the center of the application.
The playback engine and order, manual queue occurrences, history, permissions,
audio quality and source identities are unchanged. Local navigation must work
with an empty or offline library, without a provider or a playback request.

Acceptance includes native keyboard navigation, long titles, scaling, empty
states, stale and missing images, and the queue at narrow and wide sizes.
Aim for six full track rows at 1100 × 720 and ten at 1380 × 860. Use isolated
synthetic fixtures; do not publish personal screenshots or cache contents.

## Listening Room

- Use the labelled sidebar, including Recently Added (imports) and Recently
  Played (local history). Ctrl+F filters the current list; Esc clears it.
  Ctrl+K searches the whole library and commands. Alt+Left and Alt+Right
  restore the recorded context, including selection, order and filter.
- Click an artist or album, or use the track menu with Shift+F10. The artist
  browser's provenance rules apply: channel text isn't a verified performer.
  Albums → Uncatalogued opens the existing virtual group, not a new playlist.
- Play or shuffle the displayed tracks. Enter plays the current row; on a
  heart it toggles the favorite. Right-click the header for Year or sorting.
  A narrow list stacks artists below titles. Artwork loads on demand.
- Use the current sleeve or title to return to the captured base list.
  Ctrl+Shift+Q opens the queue. Ctrl+Up/Down moves one occurrence; Delete
  removes it, Ctrl+Z reverses the last eligible edit. Esc returns focus.
  On narrow displays the queue overlays the view. The dock stays put.
- Sync Center → Files → Show in Folder locates the selected local file.
  Settings keeps drafts across sections, with one save action and separate
  credential actions under Providers. Advanced contains paths and diagnostics.

## Rebuilding the logo (optional)

The editable artwork is in `assets/icons/music_vault.svg`. A companion
`music_vault_small.svg` keeps the keyhole and spaces between bars legible
at 16, 20 and 24 px. Both are plain SVG with no fonts or external resources.
Edit them in a vector editor such as Inkscape. To regenerate the checked-in
1024 px PNG and ten-frame ICO, use Node with `sharp@0.35.5` available to the
development script and run `tools/dev/build_windows_icon.ps1`.
Neither Node nor sharp is required for application startup, tests or normal
EXE builds. The desktop shortcut uses the same ICO as the packaged executable.
