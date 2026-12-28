from __future__ import annotations


class PlaybackRecovery:
    """One skip per failed load, including when the next occurrence has the same ID."""

    def __init__(self) -> None:
        self.failed: set[int] = set()
        self._generation = 0
        self._pending = False
        self.rejected = False
        self._closed = False

    def begin(self, *, deliberate: bool = False) -> None:
        self._generation += 1
        self._pending = self.rejected = False
        if deliberate:
            self.failed.clear()

    def reject(self, track_id: int | None) -> int | None:
        if self._closed or self.rejected or track_id is None:
            return None
        self.failed.add(track_id)
        self._pending = self.rejected = True
        return self._generation

    def consume(self, ticket: int) -> bool:
        if not self._pending or ticket != self._generation or self._closed:
            return False
        self._pending = False
        return True

    def close(self) -> None:
        self._closed = self.rejected = True
        self._pending = False


def playback_error_message(title: str | None) -> str:
    clean_title = "".join(
        character for character in str(title or "").strip()
        if character not in "\r\n\t" and ord(character) >= 32
    )
    if clean_title:
        return f'Playback failed for "{clean_title[:160]}". Music Vault will try to continue.'
    return "Playback failed for the current track. Music Vault will try to continue."
