"""Read-only projection shared by Rediscover and the background Ctrl+K index."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
import hashlib
from threading import Event

from .discovery_evidence import MusicalDate, accepted_facts, date_receipts, eligible, identities, rows
from .discovery_store import DiscoveryStore
from .discovery_terms import DiscoveryFilter, FACETS, Origin, Term, defaults

Token = tuple[str, str]


@dataclass(frozen=True, slots=True)
class TrackFacts:
    terms: tuple[Term, ...] = ()
    raw: tuple[Origin, ...] = ()
    inactive: tuple[Origin, ...] = ()
    decisions: tuple[tuple[Term, str], ...] = ()
    original: MusicalDate | None = None
    edition: MusicalDate | None = None

    @property
    def musical_date(self):
        return self.original or self.edition

    def tokens(self) -> tuple[Token, ...]:
        terms = [item.token for item in self.terms]
        for kind in FACETS[:2]:
            if not any(token[0] == kind for token in terms):
                terms.append((kind, ""))
        return (*terms, ("decade", self.musical_date.decade if self.musical_date else ""))

    def aliases(self) -> tuple[str, ...]:
        result = []
        if self.musical_date:
            result.append(self.musical_date.decade)
        result.extend(t.label for t in self.terms)
        return tuple(result)


EMPTY = TrackFacts()


@dataclass(slots=True)
class DiscoveryIndex:
    facts: dict[int, TrackFacts]
    labels: dict[Token, str]
    postings: dict[Token, set[int]]
    mappings: dict[tuple, dict[Token, tuple[Term, bool]]]
    saved: tuple[tuple[str, DiscoveryFilter], ...]
    revision: tuple[int, int]

    def label(self, token: Token):
        kind, word = token
        return self.labels.get(token, word or f"Unknown {kind}")

    def targets(self, source: Origin):
        terms = {term.token: term for term in defaults(source)}
        for token, (term, enabled) in self.mappings.get(source.token, {}).items():
            if enabled:
                terms[token] = term
            else:
                terms.pop(token, None)
        return tuple(terms.values())

    def matching(self, filters: DiscoveryFilter, ids, *, without=None) -> set[int]:
        """OR within a dimension, AND across dimensions. Unknown is selectable."""
        output = set(ids)
        for kind in FACETS:
            if kind == without:
                continue
            choices = [self.postings.get(item, ()) for item in filters.choices if item[0] == kind]
            if choices:
                output.intersection_update(set().union(*choices))
        return output

    def counts(self, filters: DiscoveryFilter, kind: str, ids) -> Counter:
        matched = self.matching(filters, ids, without=kind)
        return Counter({token: size for token, group in self.postings.items()
                        if token[0] == kind and (size := len(group & matched))})

    def select(self, filters: DiscoveryFilter, order) -> list[int]:
        matched = self.matching(filters, order)
        return [ident for ident in dict.fromkeys(order) if ident in matched]


def read_mappings(conn):
    mappings = {}
    for provider, kind, word, target_kind, label, enabled in conn.execute(
        "SELECT provider,kind,term_key,target_kind,target_label,enabled FROM facet_mapping_overrides"
    ):
        target = Term(target_kind, label)
        mappings.setdefault((provider, kind, word), {})[target.token] = (target, bool(enabled))
    return mappings


def read_index(conn, cancelled: Event | None = None) -> DiscoveryIndex:
    def check():
        if cancelled is not None and cancelled.is_set():
            raise InterruptedError

    store = DiscoveryStore(conn)
    index = DiscoveryIndex({}, {}, defaultdict(set), read_mappings(conn), tuple(store.saved()), store.revision())
    current = identities(conn)
    accepted = accepted_facts(conn, current)
    dates = date_receipts(conn, accepted)
    check()
    active, inactive, personal = defaultdict(list), defaultdict(list), defaultdict(list)
    for row in rows(conn, """
        SELECT o.*,t.source_kind FROM track_facet_observations o JOIN tracks t ON t.id=o.track_id
        WHERE o.active=1 ORDER BY o.track_id,o.provider,o.kind,o.label
    """):
        check()
        source = Origin(row["provider"], Term(row["kind"], row["label"]))
        group = active if eligible(row, current, accepted) else inactive
        group[row["track_id"]].append(source)
    for ident, kind, label, decision in conn.execute(
        "SELECT track_id,kind,label,decision FROM track_facet_overrides ORDER BY track_id,kind,term_key"
    ):
        personal[ident].append((Term(kind, label), decision))

    for (ident,) in conn.execute("SELECT id FROM tracks ORDER BY id"):
        check()
        sources = tuple(active.get(ident, ()))
        terms = {term.token: term for source in sources for term in index.targets(source)}
        decisions = tuple(personal.get(ident, ()))
        for term, action in decisions:
            if action == "include":
                terms[term.token] = term
            else:
                terms.pop(term.token, None)
        date_pair = dates.get(ident, {})
        facts = TrackFacts(tuple(sorted(terms.values())), sources, tuple(inactive.get(ident, ())),
                           decisions, date_pair.get(True), date_pair.get(False))
        index.facts[ident] = facts
        for token, term in terms.items():
            index.labels.setdefault(token, term.label)
        for token in facts.tokens():
            index.postings[token].add(ident)
    return index


@dataclass(slots=True)
class Collections:
    orders: dict[str, tuple[int, ...]]
    reasons: dict[str, str]
    daily_reasons: dict[int, str]

    def ordered(self, index: DiscoveryIndex, filters: DiscoveryFilter):
        result = index.select(filters, self.orders[filters.shelf])
        if filters.shelf in ("daily", "no_recorded_plays", "favorites_to_revisit"):
            return result[:50]
        return result


def collections(conn, *, day: date | None = None) -> Collections:
    """Stable per local day, independent of listening position and queue state."""
    day = day or date.today()
    all_ids = tuple(r[0] for r in conn.execute(
        "SELECT id FROM tracks ORDER BY artist COLLATE NOCASE,album COLLATE NOCASE,title COLLATE NOCASE,id"
    ))
    recent = tuple(r[0] for r in conn.execute(
        "SELECT id FROM tracks ORDER BY created_at DESC,id DESC LIMIT 150"
    ))
    favorites = tuple(r[0] for r in conn.execute("""
        SELECT f.track_id FROM track_favorites f JOIN tracks t ON t.id=f.track_id
        ORDER BY (SELECT MAX(started_at) FROM listening_events e WHERE e.track_id=t.id),
                 f.favorited_at,t.id
    """))
    plays = dict(conn.execute("""
        SELECT e.track_id,MAX(e.started_at) AS played FROM listening_events e JOIN tracks t ON t.id=e.track_id
        GROUP BY e.track_id ORDER BY played,t.id
    """))
    cutoff = (day - timedelta(days=30)).isoformat()
    older = tuple(ident for ident, last in plays.items() if last[:10] < cutoff)
    # Avoid repeating consecutive IDs forever; never mutate the player's RNG.
    def rank(ident):
        return hashlib.blake2s(f"{day}:{ident}".encode(), digest_size=8).digest()
    rotation = sorted(all_ids, key=rank)
    unplayed = tuple(n for n in rotation if n not in plays)
    related = tuple(r[0] for r in conn.execute("""
        WITH last_artist AS (
            SELECT a.artist_id,e.track_id FROM listening_events e JOIN track_artist_credits a
              ON e.track_id=a.track_id AND a.credit_order=0
            WHERE e.qualified_at IS NOT NULL AND EXISTS (
                SELECT 1 FROM track_artist_credits p WHERE p.artist_id=a.artist_id
                AND p.track_id<>e.track_id AND p.credit_order=0
            )
            ORDER BY e.qualified_at DESC,e.event_id DESC LIMIT 1
        )
        SELECT c.track_id FROM last_artist a JOIN track_artist_credits c ON c.artist_id=a.artist_id
        WHERE c.track_id<>a.track_id AND c.credit_order=0 ORDER BY c.track_id
    """))
    picks = {}
    def put(ids, why):
        for ident in ids:
            picks.setdefault(ident, why)

    # Interleave recent additions with untouched tracks. Large libraries
    # rotate the unplayed pool instead of always promoting the oldest IDs.
    for i in range(6):
        put(recent[i:i + 1], "Recently added")
        put(unplayed[i * 2:i * 2 + 2], "No recorded plays")
    put(related[:6], "More by a recent artist")
    put(older[:8], "Out of rotation")
    put(unplayed, "No recorded plays")
    put(older, "Out of rotation")
    put(rotation, "Daily rotation")
    return Collections(
        orders={"daily": tuple(picks), "all": all_ids, "recent": recent, "favorites_to_revisit": favorites,
                "no_recorded_plays": unplayed, "out_of_rotation": older, "recent_artist": related},
        reasons={
            "daily": "Recent additions and a daily rotation from this library.",
            "all": "All tracks in this library. Filters never change your playlists.",
            "recent": "Your 150 newest additions. This is not the musical release date.",
            "favorites_to_revisit": "Up to 50 likes, least recently played first.",
            "no_recorded_plays": "Up to 50 tracks without local playback history, not a claim you have never heard them.",
            "out_of_rotation": "Last played here more than 30 days ago, oldest first.",
            "recent_artist": "Other tracks with the same primary artist as a recent qualifying listen.",
        },
        daily_reasons=picks,
    )
