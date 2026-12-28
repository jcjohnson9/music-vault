"""Offline, synthetic coverage at the playlist API authority boundary."""
from __future__ import annotations

import pytest

from music_vault.core.youtube_sync import AuthorizedYouTubePlaylistSyncer, YouTubeSyncConfig


PLAYLIST = "PLsynthetic"
VIDEO = "aaaaaaaaaaa"
TITLE = {"items": [{"id": PLAYLIST, "snippet": {"title": "Synthetic"}}]}


def _item(index=0, video=VIDEO):
    return {
        "id": f"occurrence-{index}",
        "snippet": {"playlistId": PLAYLIST, "position": index, "title": "Synthetic"},
        "contentDetails": {"videoId": video} if video else {},
    }


def _page(*items, total=None, **fields):
    return {
        "items": list(items),
        "pageInfo": {"totalResults": len(items) if total is None else total},
        **fields,
    }


def _enumerate(tmp_path, monkeypatch, responses):
    config = YouTubeSyncConfig(
        "https://www.youtube.com/playlist?list=" + PLAYLIST,
        tmp_path / "downloads",
        tmp_path / "archive.txt",
        known_downloads=(),
        existing_video_ids=frozenset({VIDEO}),
    )
    syncer = AuthorizedYouTubePlaylistSyncer(config)
    monkeypatch.setattr(syncer, "_resolve_ffmpeg_once", lambda: None)
    monkeypatch.setattr(syncer, "_api_key", lambda: "synthetic")
    monkeypatch.setattr(syncer, "_download_one", lambda *_: pytest.fail("unexpected acquisition"))
    tokens = []

    def response(_endpoint, params):
        if len(tokens) >= len(responses):
            pytest.fail("continued requesting pages after invalid enumeration")
        tokens.append(params.get("pageToken"))
        return responses[len(tokens) - 1]

    monkeypatch.setattr(syncer, "_api_json", response)
    return syncer.sync(), tokens


@pytest.mark.parametrize("responses", [
    [{}],
    [{"items": [{"id": "other", "snippet": {"title": "Wrong"}}]}],
    [{"items": [TITLE["items"][0], TITLE["items"][0]]}],
    [TITLE, None],
    [TITLE, {"pageInfo": {"totalResults": 0}}],
    [TITLE, {"items": []}],
    [TITLE, {"items": {}, "pageInfo": {"totalResults": 0}}],
    [TITLE, _page(error={})],
    [TITLE, _page(total=False)],
    [TITLE, _page()],
    [{"items": [{**TITLE["items"][0], "contentDetails": {"itemCount": 1}}]}, _page()],
    [{"items": [{**TITLE["items"][0], "contentDetails": {"itemCount": 2}}]}, _page(_item())],
    [TITLE, {"items": [_item()], "pageInfo": {"totalResults": 1, "resultsPerPage": 0}}],
    [TITLE, _page(total=-1)],
    [TITLE, _page(total=1)],
    [TITLE, _page(_item(), total=0)],
    [TITLE, _page(_item(), total=2)],
    [TITLE, _page(_item(), nextPageToken="extra")],
    [TITLE, _page(_item(), total=2, nextPageToken="next"), _page(_item(1), total=3)],
    [TITLE, _page(_item(), total=2, nextPageToken="next"), _page(_item(), total=2)],
    [TITLE, _page(_item(), total=3, nextPageToken="next"),
     _page(_item(1), total=3, nextPageToken="next")],
    [TITLE, _page(_item(), total=2, nextPageToken="next"), _page(total=2)],
    [TITLE, _page(None)],
    [TITLE, _page({"id": "occurrence"})],
    [TITLE, _page({**_item(), "id": 1})],
    [TITLE, _page({**_item(), "id": " "})],
    [TITLE, _page({**_item(), "contentDetails": []})],
    [TITLE, _page({**_item(), "snippet": {"playlistId": "other", "position": 0}})],
    [TITLE, _page({**_item(), "snippet": {"playlistId": PLAYLIST, "position": -1}})],
    [TITLE, _page(_item(), {**_item(), "id": "other-occurrence"})],
    [TITLE, _page({**_item(), "snippet": {
        **_item()["snippet"], "resourceId": {"videoId": "bbbbbbbbbbb"}
    }})],
    *([TITLE, _page(_item(), total=2, nextPageToken=token)]
      for token in ("", " ", None, "bad token", "invalid?", False, 3, [], {}, "x" * 2049)),
])
def test_invalid_or_incomplete_response_is_non_authoritative(tmp_path, monkeypatch, responses):
    result, tokens = _enumerate(tmp_path, monkeypatch, responses)
    assert result.status == "failed"
    assert not result.snapshot.complete and not result.snapshot.items
    assert not result.import_items and len(tokens) == len(responses)
    assert not (tmp_path / "archive.txt").exists()


def test_valid_zero_result_response_is_authoritative(tmp_path, monkeypatch):
    confirmed = {"items": [{**TITLE["items"][0], "contentDetails": {"itemCount": 0}}]}
    result, _ = _enumerate(tmp_path, monkeypatch, [confirmed, _page()])
    assert result.status == "complete"
    assert result.snapshot.complete and not result.snapshot.items


@pytest.mark.parametrize("private_position", [0, 1])
def test_unavailable_duplicate_cannot_discard_available_identity(tmp_path, monkeypatch, private_position):
    items = [_item(), _item(1)]
    items[private_position]["snippet"]["title"] = "Private video"
    result, _ = _enumerate(tmp_path, monkeypatch, [TITLE, _page(*items)])
    assert result.status == "complete_with_issues" and result.failed_count == 1
    assert result.successful_video_ids == {VIDEO} and result.existing_count == 1


def test_repeated_video_and_redacted_items_are_valid_occurrences(tmp_path, monkeypatch):
    result, tokens = _enumerate(tmp_path, monkeypatch, [
        TITLE,
        _page(_item(), _item(1), total=4, nextPageToken="next="),
        _page(_item(2, None), _item(3, "unusable"), total=4),
    ])
    assert tokens == [None, None, "next="]
    assert result.status == "complete_with_issues"
    assert result.snapshot.complete and result.existing_count == 1
    assert result.duplicate_occurrence_count == 1 and result.failed_count == 2
    assert [item.video_id for item in result.snapshot.items] == [VIDEO, VIDEO, None, None]
