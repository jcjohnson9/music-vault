# Rediscover · local discovery

Ordinary implementation batch in the V1.1 desktop milestone. This page describes the development build, not a release or evidence of a live database upgrade.

### Find something to play

Open **Rediscover**. With no likes it starts on **Today's picks**: recent additions mixed with a daily rotation, music by a recently played artist and songs out of rotation. With likes it starts on **Favorites to revisit**. The collection menu leaves empty suggestions out. “No recorded plays” refers only to this library's local history. The daily order is stable for a day given the same library and listening history.

Choose **Filters**. For example, select Jazz and R&B under Genre and 1990s under Decade. Tracks need either genre **and** that decade. Counts are unique tracks, given choices in the other columns. Pick **Unknown** explicitly if you want missing information. A collection capped at 50 applies that limit *after* matching. Clear or remove a chip to broaden the results.

Enter a name and **Save**. This stores the rules, not a playlist copy or the current text in “Filter this view”. Results follow your library. Use **Saved** or Ctrl+K to reopen a collection. The dialog also supports replacing, removing and undoing the last save operation. Opening results doesn't touch playback. Starting a track captures the displayed order for queue resume as usual.

### Check or correct one track

Right-click a track (or use Shift+F10) → **Genres, styles & decade**. Select a label or type one, then Include, Exclude or Reset. Your choices take priority over imports. Reset follows the source again. **Undo track edit** is separate from metadata Undo. **Browse mappings** changes how that provider's label is interpreted *across the library*. Map adds a target, Suppress removes its contribution and Default removes that exception. A direct track choice still wins. Undo won't overwrite a newer decision.

An original date takes precedence; an edition date is identified separately and used only as a fallback. A remaster may have a different edition year. A filename, upload timestamp or unrelated recording never proves a decade. Correct musical dates in Edit Metadata. An empty original field stays empty.

### Sources and upgrade safety

Discovery retains individual file tags from local import and applicable catalog labels from accepted matching work. It does not split names on commas, slashes or ampersands. A provider suggestion doesn't qualify by itself. Edition and recording evidence is bound to its accepted identity and version. Undo or an identity change can deactivate it without deleting personal choices. Browsing and search use local SQLite snapshots, without opening audio, querying providers or rewriting tags.

Schema 10 → 11 adds observation, mapping, track-choice, collection and discovery-journal tables. No existing tracks are automatically labeled. Startup verifies the backup, existing table contents, sequences, indexes, integrity and foreign keys. The first upgrade launch defers provider work. Old metadata evidence and Undo payloads retain their original format. Keep the pre-upgrade backup private and intact; older builds cannot open the newer database.
