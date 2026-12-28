# Rediscover · local discovery

Ordinary implementation batch in the V1.1 desktop milestone. This is an acceptance contract, not a report of live changes.

- Make Rediscover useful before the first like. Keep the existing favorites and no-recorded-plays routes. Give a reason for each collection and make Recently Added easy to reach.
- Filter locally by multiple genres, styles and musical decades. Count tracks once, match any choice within each category and every selected category. Support Unknown explicitly, quick search and saved filters without modifying playlists or playback order.
- Preserve provider labels, distinguish style from genre and make browse mappings reversible. Show evidence, support personal include/exclude/reset and scoped conflict-aware undo. No artist, channel, filename or upload-date guesses. Distinguish original dates from edition dates.
- Ingest only facts already available during authorized import or accepted metadata work. No provider work or library scans from browsing. Preserve metadata evidence keys, journals, locked fields, all origins, favorites, listening history and the existing playback engine.
- SQLite 10 → 11 must be additive: verified backup, exact old tables and sequences, empty discovery structures, integrity, FK and index checks. Exercise old Undo, repeated launch and stale edits on disposable fixtures first. No implicit approval for live migration or metadata correction.
- Acceptance: focused tests, synthetic browser profile, complete regression, source verification, compilation, publication checks, official build, isolated packaged interaction, branch and main CI. No release or tag changes.
