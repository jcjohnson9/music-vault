"""Isolated loopback + synthetic silence, never real media or a home network."""
from __future__ import annotations

import hashlib
import json
import queue
import socket
import ssl
import threading
from types import SimpleNamespace
import wave

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from music_vault.core.db import MusicVaultDB
from music_vault.core.runtime_policy import RuntimePolicy
from music_vault.phone.manifest import Cancelled, library_id, prepare
from music_vault.phone.selection import SelectionError, available_playlists, snapshot
from music_vault.phone.transport import Interface, Session
from music_vault.ui import phone_transfer
from tools.security.pre_public_commit_check import _path_violations


def silence(path, frames):
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 16000, frames, "NONE", ""))
        stream.writeframes(bytes(frames * 2))
    return path


@pytest.fixture()
def library(tmp_path):
    db = MusicVaultDB(tmp_path / "library.sqlite3")
    cover = tmp_path / "covers" / "art.png"
    cover.parent.mkdir()
    cover.write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(48))
    ids = [db.upsert_track(
        silence(tmp_path / f"silence{i}.wav", i * 16000), title=f"Audio {i}", artist="Synthetic",
        album="Studio", cover_path=str(cover), duration_seconds=i,
    ) for i in (1, 2, 3)]
    manual = db.create_playlist("Headphones")
    for number in (ids[1], ids[0]):
        db.add_track_to_playlist(manual, number)
    with db.conn:
        for source_id in (1, 2):
            db.conn.execute("""
                INSERT INTO sync_sources
                    (source_kind, external_id, source_url, remote_title, storage_key, created_at, updated_at)
                VALUES ('youtube_playlist', ?, 'private-location', 'On the go', ?, '0', '0')
            """, (f"do-not-send-{source_id}", str(source_id)))
        db.conn.execute("UPDATE sync_sources SET archived_at='1' WHERE id=2")
        for i, number in enumerate((ids[0], ids[2], ids[0], ids[1], None)):
            db.conn.execute("""
                INSERT INTO sync_source_items
                    (source_id, source_item_id, source_position, track_id, availability_status,
                     first_seen_at, last_seen_at, created_at, updated_at, removed_at)
                VALUES (1, ?, ?, ?, 'available', '1', '2', '3', '4', ?)
            """, (f"private-source-item-{i}", i, number, '5' if i == 3 else None))
    choices = available_playlists(db.conn)
    try:
        yield SimpleNamespace(db=db, path=db.db_path, root=tmp_path, ids=ids, choices=choices,
                              selected=snapshot(db.db_path, choices))
    finally:
        db.conn.close()


def test_selected_only_order_identity_dedup_and_zero_database_changes(library):
    original = library.path.read_bytes()
    assert [(p.key, p.count) for p in library.choices] == [("p1", 2), ("s1", 2)]
    share = prepare(library.selected, library.root)
    body = json.loads(share.manifest)
    assert body["version"] == 1
    assert [(p["id"], p["tracks"]) for p in body["playlists"]] == [
        ("p1", ["2", "1"]), ("s1", ["1", "3"]),
    ]
    assert len(body["tracks"]) == 3
    assert body["tracks"]["1"]["duration_ms"] == 1000
    assert len(share.blobs) == 4
    assert sum(b.kind == "art" for b in share.blobs.values()) == 1
    assert len(body["library"]) == 32
    assert prepare(library.selected, library.root).manifest == share.manifest
    assert library.path.read_bytes() == original
    for forbidden in ("do-not-send", "private-", "sqlite3", "silence", ".wav", "token", "url"):
        assert forbidden not in share.manifest.decode()
    just_one = prepare(snapshot(library.path, library.choices[1:]), library.root)
    assert set(json.loads(just_one.manifest)["tracks"]) == {"1", "3"}
    assert just_one.tracks == 2


def test_cancel_check_guards_and_foreign_paths(library):
    with pytest.raises(Cancelled):
        prepare(library.selected, library.root, cancelled=lambda: True)
    with pytest.raises(SelectionError):
        snapshot(library.path, ())
    with pytest.raises(SelectionError):
        snapshot(library.path, (library.choices[0],) * 2)
    assert not (library.root / "android_library_id.txt").exists()
    with library.db.conn:
        library.db.conn.execute("UPDATE tracks SET path=? WHERE id=1", (str(library.path),))
        foreign = library.root / "unselected.png"
        foreign.write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(36))
        library.db.conn.execute("UPDATE tracks SET cover_path=?, title='https://example.invalid'", (str(foreign),))
    share = prepare(snapshot(library.path, library.choices), library.root)
    assert share.skipped == 2
    assert all(item.kind == "audio" for item in share.blobs.values())
    assert b"example.invalid" not in share.manifest
    with library.db.conn:
        library.db.conn.execute("UPDATE sync_sources SET archived_at='1' WHERE id=1")
    with pytest.raises(SelectionError):
        snapshot(library.path, library.choices)


def test_share_matches_local_cover_fallback_but_respects_manual_clear(library):
    cover = library.root / "covers" / "art.png"
    with library.db.conn:
        library.db.conn.execute("UPDATE tracks SET cover_path=? WHERE id=1", (str(cover.with_name("gone.jpg")),))
        library.db.conn.execute("UPDATE tracks SET cover_path=NULL WHERE id=2")
        library.db.conn.executemany("""
            INSERT INTO track_metadata_observations
                (observation_key, track_id, provider, field_name, value, observed_at)
            VALUES (?, ?, 'embedded', 'artwork', ?, 'now')
        """, [(str(n), n, str(cover)) for n in (1, 2)])
    body = json.loads(prepare(snapshot(library.path, library.choices), library.root).manifest)
    assert body["tracks"]["1"]["art"] == hashlib.sha256(cover.read_bytes()).hexdigest()
    assert body["tracks"]["2"]["art"] is None


def test_hidden_invalid_missing_and_changed_files(library):
    with library.db.conn:
        library.db.conn.execute("""
            INSERT INTO app_meta(key, value)
            SELECT 'hidden_library_track_v1:' || id, path FROM tracks WHERE id=1
        """)
    available = snapshot(library.path, library.choices)
    share = prepare(available, library.root)
    assert share.skipped == 2 and share.tracks == 2
    item = next(b for b in share.blobs.values() if b.kind == "audio")
    item.path.write_bytes(b"not a song" * 10)
    with pytest.raises(OSError):
        with item.reader():
            pytest.fail("changed bytes exposed")
    with pytest.raises(SelectionError):
        prepare(available, library.root)
    item.path.unlink()
    with pytest.raises(SelectionError):
        prepare(available, library.root)
    (library.root / "android_library_id.txt").write_text("../x")
    with pytest.raises(SelectionError):
        library_id(library.root)


@pytest.mark.parametrize("address, prefix, allowed", [
    ("192.168.1.2", 24, True), ("10.4.0.1", 8, True), ("172.31.10.12", 20, True),
    ("0.0.0.0", 0, False), ("169.254.1.2", 16, False), ("172.32.0.1", 16, False),
    ("127.0.0.1", 8, False), ("8.8.8.8", 24, False), ("192.168.1.2", 1, False),
    ("192.168.0.255", 24, False), ("10.20.2.0", 24, False), ("::1", 64, False),
])
def test_interfaces(address, prefix, allowed):
    assert Interface(address, prefix).allowed() is allowed


@pytest.mark.parametrize("policy", [
    RuntimePolicy(acceptance_no_network=True), RuntimePolicy(acceptance_no_secrets=True),
    RuntimePolicy(migration_performed=True),
])
def test_guarded_does_not_open_or_persist(library, qapp, policy, monkeypatch):
    endpoint = Interface("192.168.4.2", 24)
    with pytest.raises(ValueError):
        Session(None, endpoint, policy)
    monkeypatch.setattr(phone_transfer, "_interfaces", lambda: pytest.fail("network queried"))
    dialog = phone_transfer.TransferDialog(library.db, policy)
    assert not dialog.action.isEnabled() and not dialog.items.isEnabled()
    dialog._advance()
    assert not dialog._timer.isActive()
    assert not (library.root / "android_library_id.txt").exists()
    dialog.reject()


def test_chooser_review_and_revoke_does_not_share_by_default(library, qapp, monkeypatch):
    endpoint = Interface("192.168.4.2", 24)
    monkeypatch.setattr(phone_transfer, "_interfaces", lambda: [("Home", endpoint)])
    dialog = phone_transfer.TransferDialog(library.db, RuntimePolicy())
    assert not dialog.action.isEnabled()
    dialog.show()
    qapp.processEvents()
    row = dialog.items.visualItemRect(dialog.items.item(0))
    QTest.mouseClick(dialog.items.viewport(), Qt.MouseButton.LeftButton, pos=row.center())
    assert dialog._choices() == library.choices[:1]
    QTest.keyClick(dialog.items, Qt.Key.Key_Space)
    assert not dialog._choices() and not dialog.action.isEnabled()
    point = row.center()
    point.setX(row.left() + 16)
    QTest.mouseClick(dialog.items.viewport(), Qt.MouseButton.LeftButton, pos=point)
    assert dialog._choices() == library.choices[:1]
    assert dialog.action.isEnabled()
    dialog.items.setEnabled(False)
    dialog._review(prepare(snapshot(library.path, dialog._choices()), library.root))
    assert not dialog._session and dialog.network.currentData() == endpoint
    assert dialog.action.text() == "Show pairing code"
    assert dialog.items.item(1).isHidden()
    dialog.change.click()
    assert dialog.items.isEnabled() and not dialog.items.item(1).isHidden()
    assert dialog.network.count() == 0 and dialog._share is None
    assert dialog.action.text() == "Review transfer" and dialog._choices() == library.choices[:1]
    assert phone_transfer._code("mv1:synthetic").width() > 100
    dialog.reject()
    assert dialog._cancel.is_set()


def test_local_tls_only_offer_blobs_verify_pin_pair_once_and_stop(library):
    share = prepare(library.selected, library.root)
    session = Session(share, Interface("127.0.0.1", 32), RuntimePolicy())
    events = queue.Queue()
    thread = threading.Thread(target=session.run, args=(lambda a, b: events.put((a, b)),), daemon=True)
    thread.start()
    try:
        event, (invite, _) = events.get(timeout=15)
        assert event == "ready"
        scheme, host, port, pin, token = invite.split(":")
        assert scheme == "mv1" and host == "127.0.0.1"

        def exchange(object_id, capability=token, client="B" * 43):
            # Test client sends no application data until the leaf matches
            # the out-of-band pin; no system CA trust for a disposable cert.
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            tls.check_hostname = False
            tls.verify_mode = ssl.CERT_NONE
            with socket.create_connection((host, int(port)), timeout=4) as raw:
                with tls.wrap_socket(raw) as conn:
                    assert hashlib.sha256(conn.getpeercert(binary_form=True)).hexdigest() == pin
                    conn.sendall(f"MV1 {capability} {client} {object_id}\n".encode())
                    with conn.makefile("rb") as stream:
                        header = stream.readline(32)
                        if not header:
                            return None
                        assert header.startswith(b"MV1 ")
                        return stream.read(int(header.split()[1]))

        assert exchange("manifest", "A" * 43) is None
        assert exchange(next(iter(share.blobs))) is None
        assert exchange("manifest") == share.manifest
        assert exchange("manifest", client="C" * 43) is None
        assert exchange("../out-of-scope") is None
        assert exchange("f" * 64) is None
        for digest, blob in share.blobs.items():
            payload = exchange(digest)
            assert len(payload) == blob.size
            assert hashlib.sha256(payload).hexdigest() == digest
        assert exchange("done") == b""
        thread.join(timeout=3)
        assert not thread.is_alive()
        with pytest.raises(RuntimeError):
            session.run(lambda *_: None)
    finally:
        session.stop()
        thread.join(timeout=5)


def test_stop_interrupts_idle_handshake(library):
    share = prepare(library.selected, library.root)
    session = Session(share, Interface("127.0.0.1", 32), RuntimePolicy())
    ready = queue.Queue()
    thread = threading.Thread(target=session.run, args=(lambda a, v: ready.put(v),), daemon=True)
    thread.start()
    try:
        _, host, port, _, _ = ready.get(timeout=10)[0].split(":")
        with socket.create_connection((host, int(port)), timeout=3):
            session.stop()
            thread.join(timeout=2)
            assert not thread.is_alive()
    finally:
        session.stop()


@pytest.mark.parametrize("name", ["device.apk", "local.properties", "debug.keystore", "device.apks", "upload.jks", "preview.aab"])
def test_phone_artifacts_are_not_publishable(name):
    assert _path_violations("android/" + name)
