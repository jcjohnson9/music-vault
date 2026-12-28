"""Small, reversible browse vocabulary. Never parse punctuation as a separator."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from itertools import islice
import json
import unicodedata

VOCABULARY_VERSION = 1
FACETS = ("genre", "style", "decade")
PROVIDERS = ("embedded", "discogs", "musicbrainz")
SHELVES = {
    "all": "All tracks",
    "daily": "Today's picks",
    "recent": "Recently added",
    "no_recorded_plays": "No recorded plays",
    "favorites_to_revisit": "Favorites to revisit",
    "out_of_rotation": "Out of rotation",
    "recent_artist": "More by a recent artist",
}
MAX_LABELS = 24
MAX_LENGTH = 96


def display(value: str) -> str:
    if not isinstance(value, str) or len(value) > MAX_LENGTH or len(_normalized(value)) > MAX_LENGTH:
        raise ValueError("Use a name of up to 96 characters.")
    if not value.strip() or any(unicodedata.category(c) in {"Cc", "Cs", "Cf", "Zl", "Zp"} for c in value):
        raise ValueError("Use a non-empty, single-line label.")
    value = value.strip()
    if (value.casefold().startswith(("https:", "http:", "file:", "data:", "/", "\\"))
            or (len(value) >= 3 and value[1:3] in (":/", ":\\"))):
        raise ValueError("Use a name, not a link or path.")
    return value


def _normalized(value: str) -> str:
    return " ".join(unicodedata.normalize("NFC", value.casefold()).split())


def key(label: str) -> str:
    return _normalized(display(label))


def labels(values) -> tuple[str, ...]:
    """One item per native tag/array entry. Ignore invalid or unbounded input."""
    if isinstance(values, str):
        values = (values,)
    if not isinstance(values, (tuple, list)):
        return ()
    result = {}
    for value in islice(values, MAX_LABELS):
        try:
            if isinstance(value, Mapping):  # MusicBrainz genre object, not free-form tags
                value = value.get("name")
            label = display(value)
        except ValueError:
            continue
        result[label] = None
    return tuple(result)


@dataclass(frozen=True, order=True, slots=True)
class Term:
    kind: str
    label: str

    def __post_init__(self):
        if self.kind not in FACETS[:2]:
            raise ValueError("Choose a genre or style.")
        object.__setattr__(self, "label", display(self.label))

    @property
    def token(self):
        return self.kind, key(self.label)


@dataclass(frozen=True, slots=True)
class Origin:
    provider: str
    term: Term

    def __post_init__(self):
        if self.provider not in PROVIDERS:
            raise ValueError("Unknown source for discovery.")

    @property
    def token(self):
        return self.provider, *self.term.token


# Specific spellings only. A style can suggest a broad genre, but it
# remains available independently. The source value itself never changes.
_ALIASES = {
    "hip-hop": "Hip Hop", "hip hop": "Hip Hop", "hiphop": "Hip Hop",
    "rnb": "R&B", "r&b": "R&B", "rhythm and blues": "R&B",
    "electronica": "Electronic", "electronic": "Electronic",
}
_BROAD = {
    "house": "Electronic", "deep house": "Electronic", "techno": "Electronic",
    "drum n bass": "Electronic", "synth-pop": "Electronic",
    "alternative rock": "Rock", "hard rock": "Rock", "indie rock": "Rock",
    "bebop": "Jazz", "swing": "Jazz", "contemporary r&b": "R&B",
}


def defaults(source: Origin) -> tuple[Term, ...]:
    kind, word = source.term.token
    if kind == "genre":
        return (Term(kind, _ALIASES.get(word, source.term.label)),)
    if word in _BROAD:
        return source.term, Term("genre", _BROAD[word])
    return (source.term,)


@dataclass(frozen=True, slots=True)
class DiscoveryFilter:
    """Immutable, ordered view key. An empty term key means Unknown, not All."""
    shelf: str = "all"
    choices: tuple[tuple[str, str], ...] = ()

    def __post_init__(self):
        if self.shelf not in SHELVES or len(self.choices) > MAX_LABELS:
            raise ValueError("Choose a collection and up to 24 filters.")
        selected = set()
        for kind, word in self.choices:
            if kind not in FACETS:
                raise ValueError("Unknown filter.")
            if word != "":
                word = key(word)
                if kind == "decade" and not (
                    len(word) == 5 and word.endswith("0s") and word[:4].isascii() and word[:4].isdigit()
                ):
                    raise ValueError("Invalid musical decade.")
            selected.add((kind, word))
        object.__setattr__(self, "choices", tuple(sorted(selected)))

    def encoded(self):
        return json.dumps([1, self.shelf, self.choices], ensure_ascii=False, separators=(",", ":"))

    @classmethod
    def decode(cls, raw):
        if not isinstance(raw, str) or len(raw) > 8192:
            raise ValueError("Invalid saved filters.")
        data = json.loads(raw)
        if not isinstance(data, list) or len(data) != 3:
            raise ValueError("Invalid saved filters.")
        version, shelf, choices = data
        if (type(version) is not int or version != 1 or not isinstance(shelf, str)
                or not isinstance(choices, list) or len(choices) > MAX_LABELS
                or any(not isinstance(row, list) or len(row) != 2 for row in choices)):
            raise ValueError("Unknown filter format.")
        return cls(shelf, tuple(tuple(row) for row in choices))
