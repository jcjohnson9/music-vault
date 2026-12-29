"""Native discovery flows, including cancellation and cold navigation. No audio."""
from threading import Event
from time import monotonic, sleep

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QPushButton

from music_vault.core.discovery import read_index
from music_vault.core.discovery_terms import DiscoveryFilter, Term
from music_vault.core.navigation import Route
from music_vault.core.search_catalog import load_search_catalog
from test_ui_system import isolated_ui_window


def wait_for(qapp, condition):
    until = monotonic() + 6
    while monotonic() < until:
        qapp.processEvents()
        if condition():
            return
        sleep(0.008)
    assert condition()


def panel(qapp, view):
    wait_for(qapp, lambda: view._dialog is not None and view._dialog.isVisible())
    return view._dialog


def button(dialog, label):
    return next(b for b in dialog.findChildren(QPushButton) if b.text() == label)


def item_in(control, value):
    return next(control.item(i) for i in range(control.count())
                if control.item(i).data(Qt.UserRole)[1] == value)


def seed(view, ids):
    with view.store.conn as conn:
        conn.execute("BEGIN IMMEDIATE")
        for i, ident in enumerate(ids):
            if conn.execute("SELECT source_kind FROM tracks WHERE id=?", (ident,)).fetchone()[0] == "youtube":
                view.store.decide(ident, Term("genre", "Electronic"), "include")
            else:
                view.store.observe(ident, ("Electronic", "R&B") if not i else ("Electronic",), ("House",))


def test_daily_keyboard_mouse_filters_save_remove_and_chip(isolated_ui_window, qapp):
    w = isolated_ui_window.window
    ids = isolated_ui_window.track_ids
    view = w.listening_library.discovery
    seed(view, ids)
    w.listening.navigate(Route("rediscover"))
    assert view.selector.currentData() == "daily" and w.visible_track_ids()[0] == ids[-1]
    assert view.selector.findData("favorites_to_revisit") == -1
    view.filters.click()
    dialog = panel(qapp, view)
    dialog.shelf.setCurrentIndex(dialog.shelf.findData("all"))
    genres = dialog.lists["genre"]
    item = item_in(genres, "r&b")
    genres.setCurrentItem(item)
    QTest.keyClick(genres, Qt.Key_Space)
    assert dialog.apply.text() == "Show 1 track"
    rect = genres.visualItemRect(item)
    QTest.mouseClick(genres.viewport(), Qt.LeftButton, pos=rect.center())
    assert item.checkState() == Qt.Unchecked and not dialog.selection.choices
    indicator = rect.center()
    indicator.setX(rect.left() + 14)
    QTest.mouseClick(genres.viewport(), Qt.LeftButton, pos=indicator)
    assert item.checkState() == Qt.Checked and dialog.apply.text() == "Show 1 track"
    dialog.name.setText("Dust & Glow")
    dialog.save.click()
    selection = dialog.selection
    assert dialog.save.text() == "Replace" and len(list(view.store.saved())) == 1
    dialog.remove.click()
    assert not list(view.store.saved())
    dialog.undo.click()
    assert list(view.store.saved()) == [("Dust & Glow", selection)]
    dialog.apply.click()
    wait_for(qapp, lambda: w.visible_track_ids() == ids[:1] and not view.loading)
    chip = view.chips.buttons[0]
    assert chip.isVisible() and "R&B" in chip.accessibleName()
    chip.click()
    assert set(w.visible_track_ids()) == set(ids)
    view._populate()
    view.menu.actions()[0].trigger()
    assert w.visible_track_ids() == ids[:1]
    assert not w.base_playback_context and not w.manual_queue
    assert len(w.db.list_playlists()) == 3


def test_search_cold_navigation_order_context_and_fifo(isolated_ui_window, qapp):
    w = isolated_ui_window.window
    ids = isolated_ui_window.track_ids
    view = w.listening_library.discovery
    seed(view, ids)
    w.manual_queue[:] = [ids[3], ids[4], ids[3]]
    catalog = load_search_catalog(w.db.db_path, Event())
    result = catalog.index.search("Electronic")[0]
    assert result.kind == "discovery"
    w.listening.search_action("open_entity", result, ())
    wait_for(qapp, lambda: not view.loading)
    assert len(w.visible_track_ids()) == len(ids)
    assert view.selection == DiscoveryFilter("all", (("genre", "electronic"),))
    table = w.library_table
    table.set_sort(1, Qt.DescendingOrder)
    w.search_box.setText("Synthetic Signal")
    qapp.processEvents()
    order = w.visible_track_ids()
    assert len(order) >= 15
    assert table.select_track(order[-1])
    table.scroll_to_track(order[-1])
    qapp.processEvents()
    w.capture_base_playback_context(order[-1])
    captured = w.base_playback_context.copy()
    assert captured["track_ids"] == order and captured["view"].current_id == order[-1]
    w.listening.navigate(Route("library"))
    view.store.decide(ids[2], Term("style", "Test"), "include")
    w.listening.back()
    assert view.loading
    w.listening.forward()  # Cold load must not overwrite the previous state.
    w.listening.back()
    wait_for(qapp, lambda: not view.loading)
    assert w.visible_track_ids() == order and table.current_track_id() == order[-1]
    assert table.verticalScrollBar().value() == captured["view"].scroll
    view.clear.click()
    view.store.decide(ids[2], Term("style", "Test"), None)
    w.listening.return_to_context()
    wait_for(qapp, lambda: not view.loading)
    assert w.visible_track_ids() == order and table.current_track_id() == order[-1]
    assert w.base_playback_context == captured and w.manual_queue == [ids[3], ids[4], ids[3]]


def test_editor_global_map_local_exclusions_independent_undo_and_stale_preview(isolated_ui_window, qapp):
    w = isolated_ui_window.window
    a, b = isolated_ui_window.track_ids[:2]
    view = w.listening_library.discovery
    seed(view, (a, b))
    view.edit(a)
    editor = panel(qapp, view)
    editor.expand.click()
    editor.target.setCurrentText("An extra genre")
    button(editor, "Map").click()
    token = ("genre", "an extra genre")
    editor.label.setText("An extra genre")
    button(editor, "Exclude").click()
    assert editor.terms.currentItem().data(Qt.UserRole).token == token

    def read():
        return read_index(w.db.conn).facts

    facts = read()
    assert token not in facts[a].tokens() and token in facts[b].tokens()
    button(editor, "Reset").click()
    assert token in read()[a].tokens()
    editor.undo.click()
    assert token not in read()[a].tokens()
    editor.undo_map.click()
    facts = read()
    assert token not in facts[b].tokens() and facts[a].decisions
    editor.undo.click()
    assert not read()[a].decisions
    view.store.decide(a, Term("genre", "Outside"), "exclude")
    editor.label.setText("Outside")
    editor.include.click()
    assert "Library changed" in editor.notice.fullText()
    assert ("genre", "outside") not in read()[a].tokens()
    editor.accept()
    view.edit(-5)
    wait_for(qapp, lambda: view._request is None)
    assert view._dialog is None


def test_empty_filters_and_background_failure_do_not_change_context(isolated_ui_window, qapp, monkeypatch):
    from music_vault.ui import discovery
    w = isolated_ui_window.window
    view = w.listening_library.discovery
    view.go(DiscoveryFilter("all", (("style", "obscure"),)))
    wait_for(qapp, lambda: not view.loading)
    assert not w.visible_track_ids() and "No tracks match" in w.library_empty_state.title_label.text()
    view.clear.click()
    assert w.visible_track_ids()
    view._index = None
    monkeypatch.setattr(discovery, "_read", lambda *_: None)
    view.go(DiscoveryFilter("all", (("style", ""),)))
    wait_for(qapp, lambda: not view.loading)
    assert "unavailable" in w.library_empty_state.title_label.text()
    assert view.filters.isEnabled()
    view.clear.click()
    assert w.visible_track_ids() and not w.base_playback_context
