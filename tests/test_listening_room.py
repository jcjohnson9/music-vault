"""Exercise the real window, with the same local-only fixture as the UI contract."""
from pathlib import Path
import struct
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QImage
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from music_vault.core.navigation import Route
from music_vault.ui.media_grid import MediaGridState, MediaRole
from test_ui_system import isolated_ui_window


def test_sound_lock_masters_and_windows_frames(qapp):
    folder = Path(__file__).resolve().parents[1] / "assets" / "icons"
    for name in ("music_vault.svg", "music_vault_small.svg"):
        assert QSvgRenderer(str(folder / name)).isValid()
    master = QImage(str(folder / "music_vault_icon.png"))
    assert master.width() == master.height() == 1024
    ico = (folder / "music_vault.ico").read_bytes()
    assert struct.unpack_from("<HHH", ico) == (0, 1, 10)
    for index, edge in enumerate((16, 20, 24, 32, 40, 48, 64, 96, 128, 256)):
        width, height, _, _, _, depth, length, offset = struct.unpack_from(
            "<4B2H2I", ico, 6 + index * 16,
        )
        frame = QImage.fromData(ico[offset:offset + length], "PNG")
        assert frame.width() == frame.height() == edge and depth == 32
        assert width == height == edge % 256
        assert frame.pixelColor(0, 0).alpha() < 25
        assert frame.pixelColor(edge // 2, edge // 4).green() > 180
        assert frame.pixelColor(edge // 2, edge // 2 - 1).green() < 65
        # Sample the centers of the two outer bars, not their antialiased edges.
        for x in (edge * 37 // 256, edge * 219 // 256):
            assert frame.pixelColor(x, edge // 2).green() > 175


def _until(ready):
    # QtTest.qWait in a tight loop can starve the Python catalog worker.
    # Pump the GUI, then release the GIL. Keep the same three-second budget.
    deadline = time.monotonic() + 3
    while not ready():
        assert time.monotonic() < deadline, "Timed out waiting for the listening room"
        QApplication.processEvents()
        time.sleep(.005)


def _real_fonts(widget):
    # Some headless Qt platforms expose only a square placeholder glyph.
    # Geometry is still testable, actual label metrics require proportional fonts.
    metrics = widget.fontMetrics()
    return metrics.horizontalAdvance("iii") < metrics.horizontalAdvance("WWW")


def _arrange(window, width, height):
    # CI may supply a smaller logical screen. Measure the actual client area.
    window.setMinimumSize(940, 578)
    window.resize(width, height)
    window.activateWindow()
    QTest.qWait(30)


def test_real_list_density_and_floating_queue_on_short_screens(isolated_ui_window):
    window = isolated_ui_window.window
    table, controller = window.library_table, window.listening
    window.manual_queue[:] = isolated_ui_window.track_ids[:4]
    controller.open_queue()
    for width, height, rows, floating in (
        (1380, 860, 10, False), (1100, 720, 6, False), (940, 578, 4, True), (1280, 720, 6, False)
    ):
        _arrange(window, width, height)
        assert window._floating_queue is floating
        assert table.viewport().height() // table.rowHeight(0) >= rows
        assert table.horizontalScrollBar().maximum() == 0
        assert window.player_bar.height() in range(88, 105)
        assert not controller.panel.geometry().intersects(window.player_bar.geometry())
        assert controller.panel.queue_list.isVisible()
        assert window.sidebar.isVisible()
        for button in window.sidebar_button_group.buttons():
            assert button.isVisible() and button.text() and button.accessibleName()
            if _real_fonts(button):
                assert button.fontMetrics().horizontalAdvance(button.text()) + button.iconSize().width() < button.width()
        assert table.isColumnHidden(3)
    assert window.library_btn.isChecked()


@pytest.mark.parametrize("column,kind", [(1, "artist_tracks"), (2, "album_tracks")])
def test_click_cold_credit_then_back_to_filtered_row(isolated_ui_window, column, kind, monkeypatch):
    window = isolated_ui_window.window
    _arrange(window, 1380, 860)
    table, controller = window.library_table, window.listening
    monkeypatch.setattr(window, "play_track_by_id", lambda *_a, **_kw: pytest.fail("navigation played music"))
    monkeypatch.setattr(controller, "play_explicit_context", lambda *_a: pytest.fail("navigation captured playback"))
    QTest.keyClick(window, Qt.Key_F, Qt.ControlModifier)
    assert window.focusWidget() is window.search_box
    QTest.keyClicks(window.search_box, "Synthetic Signal")
    table.set_sort(0, Qt.DescendingOrder)
    table.setFocus()
    song = isolated_ui_window.track_ids[4]
    assert table.select_track(song)
    table.scroll_to_track(song)
    QTest.qWait(30)
    index = table.proxy_model.index(table.row_for_track_id(song), column)
    rect = table.visualRect(index)
    assert rect.isValid()
    before = (table.visible_track_ids(), table.verticalScrollBar().value())
    point = QPoint(rect.left() + 3, rect.center().y())
    assert table.indexAt(point) == index
    assert table.link_at(index, point) == ("artist" if column == 1 else "album")
    QTest.mouseClick(table.viewport(), Qt.LeftButton, pos=point)
    _until(lambda: window.current_view_kind == kind)
    assert song in table.visible_track_ids()
    assert window.heading.cover.isVisible()
    assert not window.heading.cover.pixmap().isNull()
    assert not window.manual_queue
    QTest.keyClick(window, Qt.Key_Left, Qt.AltModifier)
    _until(lambda: window.current_view_kind == "library")
    assert window.search_box.text() == "Synthetic Signal"
    assert table.selected_track_ids() == [song]
    assert before == (table.visible_track_ids(), table.verticalScrollBar().value())
    assert window.focusWidget() is table


def test_shortcuts_and_queue_restore_focus_and_keep_current_selection(isolated_ui_window):
    window = isolated_ui_window.window
    _arrange(window, 1100, 720)
    controller, table = window.listening, window.library_table
    table.setFocus()
    first = table.track_id_at(0)
    table.setCurrentIndex(table.proxy_model.index(0, 4))
    QTest.keyClick(table, Qt.Key_Return)
    assert window.db.listening.is_favorite(first)
    assert window.queue_next_btn.isEnabled()
    window.queue_next_btn.click()
    QTest.keyClick(window, Qt.Key_Q, Qt.ControlModifier | Qt.ShiftModifier)
    _until(controller.panel.queue_list.isVisible)
    assert controller.panel.queue_list.hasFocus()
    QTest.keyClick(controller.panel.queue_list, Qt.Key_Escape)
    _until(controller.panel.isHidden)
    assert window.focusWidget() is table
    assert window.manual_queue == [first]
    assert table.current_track_id() == first
    window.search_box.setText("Nothing should match this filter")
    assert window.search_empty_state.isVisible()
    assert not window.queue_next_btn.isEnabled()
    QTest.keyClick(window.search_box, Qt.Key_Escape)
    assert not window.search_box.text()
    assert table.isVisible()
    table.setFocus()
    seen = []
    def cancel():
        seen.append(controller._search_dialog is not None)
        if seen[-1]:
            controller._search_dialog.reject()
    QTimer.singleShot(80, cancel)
    controller.open_search()
    assert seen == [True] and window.focusWidget() is table


def test_card_layout_state_retry_and_uncatalogued_route(isolated_ui_window):
    window = isolated_ui_window.window
    _arrange(window, 1380, 860)
    window.library_view_buttons["albums"].click()
    browser = window.browser_view
    _until(lambda: browser.view_state() == MediaGridState.CONTENT and window.uncatalogued_btn.isVisible())
    model = browser.model()
    assert model.rowCount() > 5
    _until(lambda: browser.visualRect(model.index(4, 0)).isValid())
    columns = browser.viewport().width() // browser.gridSize().width()
    assert browser.visualRect(model.index(columns - 1, 0)).top() == 0
    item = model.index(1, 0)
    assert item.data(int(MediaRole.CREDIT_LINE)) and item.data(int(MediaRole.FACTS))
    browser.setCurrentIndex(item)
    window._browser_summaries_failed("albums", 12, None, "Synthetic read error")
    assert window.retry_browser_btn.isVisible()
    QTest.keyClick(browser, Qt.Key_Enter)
    assert window.current_view_kind == "albums"
    window.retry_browser_btn.click()
    _until(lambda: browser.view_state() == MediaGridState.CONTENT)
    assert not window.retry_browser_btn.isVisible()
    window.uncatalogued_btn.click()
    assert window.current_view_kind == "album_tracks"
    assert window.listening.content_route.entity_key.virtual_kind == "singles_uncatalogued"
    assert isolated_ui_window.track_ids[2] in window.visible_track_ids()
    assert window.uncatalogued_btn.isHidden()
    assert window.heading.kind.text() == "COLLECTION"


def test_raw_channel_does_not_link_to_same_named_artist(isolated_ui_window):
    window = isolated_ui_window.window
    # Same string as two local tracks, but this row is an unconfirmed channel.
    window.listening.row_action(isolated_ui_window.track_ids[3], "artist")
    _until(lambda: window.listening._link is None)
    assert window.current_view_kind == "library"
    assert "No verified artist" in window.statusBar().currentMessage()


def test_pending_links_and_file_checks_cannot_apply_to_new_context(isolated_ui_window, monkeypatch):
    window = isolated_ui_window.window
    listening = window.listening
    monkeypatch.setattr(listening._related, "submit", lambda *_args: 11)
    listening.row_action(isolated_ui_window.track_ids[3], "album")
    assert listening._link
    listening.navigate(Route("liked"))
    listening._related_loaded(SimpleNamespace(request_id=11))
    assert window.current_view_kind == "liked"
    first, second = isolated_ui_window.track_ids[:2]
    jobs = iter(range(100, 200))
    monkeypatch.setattr(listening._queue_check, "submit", lambda *_args: next(jobs))
    window.manual_queue[:] = [first, second]
    listening.open_queue()
    previous = listening._probe_id
    window.manual_queue[:] = [second]
    listening.refresh_queue()
    item = listening.panel.queue_list.item
    listening._checked_queue(SimpleNamespace(request_id=previous, value=(first, second)))
    assert "Unavailable" not in item(0).text()
    listening._checked_queue(SimpleNamespace(request_id=listening._probe_id, value=(second,)))
    assert "Unavailable" in item(0).text()
    assert window.manual_queue == [second]


def test_review_keyboard_events_on_duplicate_queue(isolated_ui_window):
    from music_vault.ui.review import _exercise_listening_room

    window = isolated_ui_window.window
    _arrange(window, 1100, 720)
    _exercise_listening_room(window)
    assert window.listening.panel.queue_list.count() == 3
    assert window.manual_queue[0] == window.manual_queue[2] != window.manual_queue[1]
    assert window.player.source().isEmpty()


def test_admin_pages_preserve_drafts_and_float_queue(isolated_ui_window):
    window = isolated_ui_window.window
    _arrange(window, 1100, 720)
    window.settings_btn.click()
    tabs = window.preferences
    assert tabs.count() == 6
    for i in range(tabs.count()):
        tabs.setCurrentIndex(i)
        QTest.qWait(5)
        page = tabs.widget(i)
        if _real_fonts(page):
            assert page.horizontalScrollBar().maximum() == 0
        else:
            assert page.widget().width() <= page.viewport().width() + page.horizontalScrollBar().maximum()
        assert "&&" not in tabs.widget(i).accessibleName()
    window.listening.open_queue()
    window.sync_btn_nav.click()
    assert window.listening.panel.isHidden()
    window.listening.open_queue()
    window.resize(1130, 740)
    QTest.qWait(30)
    assert window._floating_queue and window.listening.panel.isVisible()
    assert window.listening.panel.geometry().right() + 1 == window.centralWidget().width()
    window.listening.hide_queue()
    window.settings_btn.click()
    assert window.preferences is tabs and tabs.currentIndex() == tabs.count() - 1
