"""Listening Room dialogs. Labels are always literal text, never rich text or paths."""
from __future__ import annotations

from html import escape
import sqlite3

from PySide6.QtCore import Qt, QSignalBlocker
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QPushButton, QSizePolicy, QVBoxLayout,
)

from music_vault.core.discovery import DiscoveryIndex
from music_vault.core.discovery_terms import FACETS, MAX_LABELS, SHELVES, DiscoveryFilter, Term, defaults, key
from music_vault.core.search_catalog import library_stamp
from .components import ElidedLabel
from .room_style import INK, SECONDARY, JADE

_STYLE = f"""
QDialog {{background:#191819;color:{INK};}}
QDialog QLabel {{color:{SECONDARY};background:transparent;font-size:13px;}}
QDialog QLabel#Title {{color:{INK};font-size:23px;font-weight:700;}}
QDialog QLabel#Category {{color:{JADE};font-size:12px;font-weight:600;letter-spacing:1px;}}
QDialog QLabel#Note {{color:{JADE};}}
QDialog QListWidget {{background:#212022;color:{INK};border:1px solid #373537;
    border-radius:10px;padding:4px;outline:none;}}
QDialog QListWidget::item {{padding:8px 5px;border:1px solid transparent;border-radius:6px;}}
QDialog QListWidget::item:selected {{background:#303937;color:{INK};}}
QDialog QListWidget::item:hover {{border-color:#6c8079;}}
QDialog QListWidget:focus {{border:1px solid {JADE};}}
QDialog QPushButton {{min-height:30px;border-radius:15px;padding:0 13px;
    color:{INK};background:#333133;border:1px solid transparent;}}
QDialog QPushButton:hover {{background:#444143;}}
QDialog QPushButton:disabled {{color:#aaa6a6;background:#272627;}}
QDialog QPushButton#PrimaryButton {{color:#08251A;background:{JADE};font-weight:650;}}
QDialog QPushButton#PrimaryButton:hover {{background:#95f4ce;}}
QDialog QLineEdit,QDialog QComboBox {{min-height:32px;border-radius:8px;padding:1px 10px;
    color:{INK};background:#252426;border:1px solid #454243;}}
QDialog QComboBox {{padding-right:25px;}}
QDialog QLineEdit:focus,QDialog QComboBox:focus,QDialog QPushButton:focus {{border:1px solid {JADE};}}
QDialog QComboBox QLineEdit {{min-height:24px;padding:0;border:none;}}
QDialog QFrame#Rule {{background:#363438;border:none;}}
"""


def _plain(text, name="", wrap=False):
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    label.setObjectName(name)
    label.setWordWrap(wrap)
    return label


def _button(text, callback, primary=False):
    control = QPushButton(text)
    control.setAutoDefault(False)
    if primary:
        control.setObjectName("PrimaryButton")
    control.clicked.connect(callback)
    return control


def _input(placeholder):
    control = QLineEdit()
    control.setAccessibleName(placeholder)
    control.setPlaceholderText(placeholder)
    control.setClearButtonEnabled(True)
    control.setMaxLength(96)
    return control


def _line(layout):
    line = QHBoxLayout()
    line.setSpacing(8)
    layout.addLayout(line)
    return line


class _Panel(QDialog):
    def __init__(self, store, index: DiscoveryIndex, title, host):
        super().__init__(host)
        self.host = host
        self.store = store
        self.index = index
        self.changed = False
        self.revision = index.revision
        self.stamp = library_stamp(host.db)
        self.setStyleSheet(_STYLE)
        self.setWindowTitle(title + " · Music Vault")
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(23, 19, 23, 19)
        self.body.setSpacing(11)
        self.notice = ElidedLabel()
        self.notice.setObjectName("Note")
        self.body.addWidget(_plain(title, "Title"))

    def _size(self, width, height):
        area = self.screen().availableGeometry()
        self.resize(min(area.width() - 40, width), min(area.height() - 75, height))

    def _rule(self):
        rule = QFrame()
        rule.setObjectName("Rule")
        rule.setFixedHeight(1)
        self.body.addWidget(rule)

    def apply_change(self, change, message):
        try:
            if self.stamp != library_stamp(self.host.db):
                self.notice.setText("Library changed. Close and reopen this view.")
                return False
            ident = change()
            self.revision = self.store.revision()
            self.stamp = library_stamp(self.host.db)
        except ValueError as error:
            self.notice.setText(str(error))
            return False
        except sqlite3.Error:
            self.notice.setText("Library busy. Try again.")
            return False
        if not ident:
            self.notice.setText("Already up to date.")
            return False
        self.changed = True
        self.notice.setText(message)
        return ident


class FilterDialog(_Panel):
    """Preview counts without mutating a playlist or starting playback."""
    def __init__(self, store, index, shelves, selection, host):
        super().__init__(store, index, "Find your next listen", host)
        self.shelves = shelves
        self.selection = selection
        self._last = None
        self._selected = set(selection.choices)
        self.shelf = QComboBox()
        self.shelf.setAccessibleName("Filter collection")
        for name, label in SHELVES.items():
            if shelves.orders[name] or name in ("all", selection.shelf):
                self.shelf.addItem(label, name)
        self.shelf.setCurrentIndex(self.shelf.findData(selection.shelf))
        top = _line(self.body)
        top.addWidget(self.shelf, 2)
        self.find = _input("Find a genre, style or decade")
        top.addWidget(self.find, 3)
        self.clear = _button("Clear", self.reset)
        top.addWidget(self.clear)
        self.body.addWidget(_plain("Match any choice in a column and every column you use. Counts are tracks."))
        controls = QHBoxLayout()
        controls.setSpacing(13)
        self.body.addLayout(controls, 1)
        self.lists = {}
        for kind, label in zip(FACETS, ("GENRE", "STYLE", "DECADE")):
            group = QVBoxLayout()
            group.setSpacing(6)
            group.addWidget(_plain(label, "Category"))
            control = QListWidget()
            control.setAccessibleName("Choose " + kind)
            control.setMinimumWidth(80)
            control.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
            control.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            control.setTextElideMode(Qt.ElideRight)
            control.setUniformItemSizes(True)
            control.setAlternatingRowColors(False)
            control.itemPressed.connect(self._pressed)
            control.itemChanged.connect(self._toggle)
            control.itemClicked.connect(self._click)
            group.addWidget(control)
            controls.addLayout(group, 1)
            self.lists[kind] = control
        self.summary = ElidedLabel()
        self.body.addWidget(self.summary)
        self._rule()
        names = _line(self.body)
        self.saved = QComboBox()
        self.saved.setAccessibleName("Saved local filters")
        self.saved.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.saved.setMinimumContentsLength(12)
        self.saved.activated.connect(self._load)
        names.addWidget(self.saved, 2)
        self.name = _input("Name to save this mix")
        self.name.textChanged.connect(self._named)
        names.addWidget(self.name, 3)
        self.save = _button("Save", self._save)
        self.remove = _button("Remove", self._remove)
        names.addWidget(self.save)
        names.addWidget(self.remove)
        footer = _line(self.body)
        footer.addWidget(self.notice, 1)
        self.undo = _button("Undo", self._undo)
        footer.addWidget(self.undo)
        footer.addWidget(_button("Close", self.reject))
        self.apply = _button("Show tracks", self.accept, True)
        footer.addWidget(self.apply)
        self._names()
        self.notice.setText("Saves the rules, not a playlist. Your files stay unchanged.")
        self.shelf.currentIndexChanged.connect(self._refresh)
        self.find.textChanged.connect(self._search)
        self._refresh()
        self._size(870, 570)

    def _names(self):
        self._saved = tuple(self.store.saved())
        self.saved.clear()
        self.saved.addItem("Saved filters", None)
        for name, choice in self._saved:
            self.saved.addItem(name, choice)
        self.saved.setEnabled(bool(self._saved))
        self._named()
        self.undo.setVisible(self._last is not None)

    def _named(self):
        name = self.name.text().strip()
        self.save.setEnabled(bool(name))
        try:
            match = next((item for item, _ in self._saved if name and key(item) == key(name)), None)
        except ValueError:
            match = None
        self.save.setText("Replace" if match else "Save")
        self.remove.setEnabled(bool(match))

    def _load(self):
        saved = self.saved.currentData()
        if saved is None:
            self.name.clear()
            return
        self.name.setText(self.saved.currentText())
        self.find.clear()
        with QSignalBlocker(self.shelf):
            if self.shelf.findData(saved.shelf) == -1:
                self.shelf.addItem(SHELVES[saved.shelf], saved.shelf)
            self.shelf.setCurrentIndex(self.shelf.findData(saved.shelf))
        self._selected = set(saved.choices)
        self._refresh()

    def _save(self):
        self._persist(self.selection)

    def _remove(self):
        self._persist(None)

    def _persist(self, choice):
        result = self.apply_change(
            lambda: self.store.save(self.name.text(), choice, expected=self.revision),
            "Saved to Rediscover." if choice else "Removed saved filter. No tracks were removed.",
        )
        if result:
            self._last = result
            self._names()

    def _undo(self):
        if self._last and self.apply_change(lambda: self.store.undo(self._last) or True, "Change undone."):
            self._last = None
            self._names()

    def reset(self):
        self._selected.clear()
        self.find.clear()
        self._refresh()

    def _pressed(self, item):
        # A previous Space press or programmatic check is not this click.
        self._handled = None

    def _click(self, item):
        # Windows toggles the indicator before itemClicked; the rest of the
        # row is also a target. The event flag avoids a second toggle.
        if item is not getattr(self, "_handled", None):
            item.setCheckState(Qt.Unchecked if item.checkState() == Qt.Checked else Qt.Checked)
        self._handled = None

    def _toggle(self, item):
        self._handled = item
        token = item.data(Qt.UserRole)
        if item.checkState() == Qt.Checked:
            if len(self._selected) >= MAX_LABELS:
                with QSignalBlocker(item.listWidget()):
                    item.setCheckState(Qt.Unchecked)
                self.notice.setText("Choose at most 24 filters.")
                return
            self._selected.add(token)
        else:
            self._selected.discard(token)
        self._refresh(rebuild=False)

    def _search(self):
        self.clear.setEnabled(bool(self._selected or self.find.text()))
        word = self.find.text().strip().casefold()
        for control in self.lists.values():
            for i in range(control.count()):
                item = control.item(i)
                item.setHidden(word not in self.index.label(item.data(Qt.UserRole)).casefold())

    def _refresh(self, *_args, rebuild=True):
        self.selection = DiscoveryFilter(self.shelf.currentData(), tuple(self._selected))
        order = self.shelves.orders[self.selection.shelf]
        for kind, control in self.lists.items():
            counts = self.index.counts(self.selection, kind, order)
            with QSignalBlocker(control):
                if rebuild:
                    control.clear()
                    tokens = {token for token in (*self.index.postings, *self._selected) if token[0] == kind}
                    tokens.add((kind, ""))
                    for token in sorted(tokens, key=lambda t: (not t[1], self.index.label(t).casefold())):
                        item = QListWidgetItem()
                        item.setData(Qt.UserRole, token)
                        item.setCheckState(Qt.Checked if token in self._selected else Qt.Unchecked)
                        control.addItem(item)
                for i in range(control.count()):
                    item = control.item(i)
                    token = item.data(Qt.UserRole)
                    text = f"{self.index.label(token)}    ·    {counts[token]}"
                    item.setText(text)
                    item.setData(Qt.AccessibleTextRole, text)
                    item.setToolTip(f"<qt>{escape(text)}</qt>")
        chosen = [self.index.label(token) for token in self.selection.choices]
        self.summary.setText("   /   ".join(chosen) or
                             "No filters selected. Right-click a track to check its dates or add a genre.")
        count = len(self.shelves.ordered(self.index, self.selection))
        self.apply.setText(f"Show {count} {'track' if count == 1 else 'tracks'}")
        self.clear.setEnabled(bool(self._selected or self.find.text()))
        if rebuild:
            self._search()


def _choice():
    field = QComboBox()
    field.addItem("Genre", "genre")
    field.addItem("Style", "style")
    field.setAccessibleName("Label type")
    return field


def _term(term):
    return f"{term.kind.title()} · {term.label}"


_SOURCE = {"embedded": "File", "discogs": "Discogs edition", "musicbrainz": "MusicBrainz recording"}


class TrackDiscoveryDialog(_Panel):
    """A correction here is not permission to change metadata, tags or other tracks."""
    def __init__(self, store, index, track_id, title, reason, host):
        super().__init__(store, index, "Genres, styles and decade", host)
        self.track_id = track_id
        self.facts = index.facts[track_id]
        self._mapping_change = None
        line = ElidedLabel(title + ("   ·   " + reason if reason else ""))
        line.setObjectName("Note")
        self.body.addWidget(line)
        date = self.facts.musical_date
        dates = _line(self.body)
        dates.addWidget(_plain(date.decade if date else "Unknown decade", "Category"))
        description = []
        for item in (self.facts.original, self.facts.edition):
            if item:
                description.append(f"{item.value}   {item.reason}")
        dates.addWidget(_plain("     /     ".join(description) or "No verified musical date. Upload dates don’t count.", wrap=True), 1)
        self._rule()
        self.body.addWidget(_plain("THIS TRACK", "Category"))
        self.terms = QListWidget()
        self.terms.setAccessibleName("Browse terms and why they apply")
        self.terms.setMinimumHeight(76)
        self.terms.setTextElideMode(Qt.ElideRight)
        self.terms.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.terms.currentItemChanged.connect(self._choose)
        self.body.addWidget(self.terms, 1)
        edit = _line(self.body)
        self.kind = _choice()
        edit.addWidget(self.kind)
        self.label = _input("Genre or style")
        edit.addWidget(self.label, 1)
        for label, action in (("Include", "include"), ("Exclude", "exclude"), ("Reset", None)):
            button = _button(label, lambda _checked=False, choice=action: self._decide(choice))
            edit.addWidget(button)
            if action == "include":
                self.include = button
        self.body.addWidget(_plain("Your choices win over imports. Reset follows the source again. Edit dates in Edit Metadata.", wrap=True))
        origins = self.facts.raw
        if origins:
            self._rule()
            global_row = _line(self.body)
            self.source = QComboBox()
            self.source.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            self.source.setMinimumContentsLength(12)
            self.source.setAccessibleName("Original label and provider")
            for origin in origins:
                self.source.addItem(f"{_SOURCE[origin.provider]}  /  {_term(origin.term)}", origin)
            global_row.addWidget(self.source, 1)
            self.expand = _button("Browse mappings…", self._expand)
            global_row.addWidget(self.expand)
            self.mapping_box = QFrame()
            mapping = QVBoxLayout(self.mapping_box)
            mapping.setContentsMargins(0, 0, 0, 0)
            mapping.setSpacing(9)
            self.mapping_hint = ElidedLabel()
            mapping.addWidget(self.mapping_hint)
            target = _line(mapping)
            self.target_kind = _choice()
            target.addWidget(self.target_kind)
            self.target = QComboBox()
            self.target.setEditable(True)
            self.target.lineEdit().setMaxLength(96)
            self.target.setInsertPolicy(QComboBox.NoInsert)
            self.target.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            self.target.setMinimumContentsLength(10)
            self.target.setAccessibleName("Map to a genre or style")
            target.addWidget(self.target, 1)
            self.target_kind.currentIndexChanged.connect(self._targets)
            self.source.currentIndexChanged.connect(self._source_changed)
            for label, enabled in (("Map", True), ("Suppress", False), ("Default", None)):
                button = _button(label, lambda _checked=False, value=enabled: self._map(value))
                target.addWidget(button)
            self.undo_map = _button("Undo mapping", self._undo_mapping)
            self.undo_map.hide()
            target.addWidget(self.undo_map)
            self.mapping_box.hide()
            self.body.addWidget(self.mapping_box)
        bottom = _line(self.body)
        self.notice.setText("Only changes local discovery. No files or tags are written.")
        bottom.addWidget(self.notice, 1)
        self.undo = _button("Undo track edit", self._undo)
        bottom.addWidget(self.undo)
        bottom.addWidget(_button("Done", self.accept, True))
        self._render()
        self._size(815, 540)

    def _choose(self, item):
        if item is None:
            return
        term = item.data(Qt.UserRole)
        if term:
            self.kind.setCurrentIndex(self.kind.findData(term.kind))
            self.label.setText(term.label)

    def _render(self):
        # Recompute this one card from its immutable observations after edits.
        # Do not rebuild the entire library on the foreground thread.
        from music_vault.core.discovery import read_mappings

        self._maps = DiscoveryIndex({}, {}, {}, read_mappings(self.store.conn), (), self.revision)
        source_labels = {}
        values = {}
        for origin in self.facts.raw:
            for target in self._maps.targets(origin):
                values[target.token] = target
                source_labels.setdefault(target.token, []).append(
                    f"{_SOURCE[origin.provider]}: {origin.term.label}"
                )
        choices = {}
        for kind, label, action in self.store.conn.execute(
            "SELECT kind,label,decision FROM track_facet_overrides WHERE track_id=?",
            (self.track_id,),
        ):
            term = Term(kind, label)
            choices[term.token] = "Included by you" if action == "include" else "Excluded by you"
            values[term.token] = term
        try:
            highlight = self.kind.currentData(), key(self.label.text())
        except ValueError:
            highlight = None
        selected = None
        self.terms.clear()
        for token, term in sorted(values.items()):
            why = [choices[token]] if token in choices else []
            why += source_labels.get(token, [])
            item = QListWidgetItem(f"{_term(term)}     /     {' · '.join(why)}")
            item.setData(Qt.UserRole, term)
            self.terms.addItem(item)
            if token == highlight:
                selected = item
        for origin in self.facts.raw:
            if not self._maps.targets(origin):
                self.terms.addItem(f"{_term(origin.term)}     /     Suppressed · {_SOURCE[origin.provider]}")
        for origin in self.facts.inactive:
            self.terms.addItem(f"{_term(origin.term)}     /     Inactive · the accepted identity changed")
        if not self.terms.count():
            self.terms.addItem("No active genre or style. Add a label below, or leave it unknown.")
        for row in range(self.terms.count()):
            item = self.terms.item(row)
            item.setToolTip(f"<qt>{escape(item.text())}</qt>")
        if selected is not None:
            self.terms.setCurrentItem(selected)
            self.terms.scrollToItem(selected)
        self._last = self.store.latest(self.track_id)
        self.undo.setVisible(self._last is not None)
        if self.facts.raw:
            self._targets()

    def _decide(self, action):
        if self.apply_change(
            lambda: self.store.decide(self.track_id, Term(self.kind.currentData(), self.label.text()),
                                      action, expected=self.revision),
            "Discovery choice saved." if action else "Back to source labels.",
        ):
            self._render()

    def _undo(self):
        if self._last and self.apply_change(lambda: self.store.undo(self._last) or True, "Track edit undone."):
            self._render()

    def _expand(self):
        visible = self.mapping_box.isHidden()
        self.mapping_box.setVisible(visible)
        self.expand.setText("Hide mappings" if visible else "Browse mappings…")
        if visible:
            self._source_changed()

    def _source_changed(self):
        with QSignalBlocker(self.target_kind):
            self.target_kind.setCurrentIndex(self.target_kind.findData(self.source.currentData().term.kind))
        self._targets()

    def _targets(self):
        origin = self.source.currentData()
        targets = self._maps.targets(origin)
        options = {term.token: term.label for term in defaults(origin)}
        options.update({token: term.label for token, (term, _) in self._maps.mappings.get(origin.token, {}).items()})
        self.target.clear()
        for (kind, _), label in options.items():
            if kind == self.target_kind.currentData():
                self.target.addItem(label)
        self.target.lineEdit().setPlaceholderText("New label")
        self.source.setToolTip(f"<qt>{escape(self.source.currentText())}</qt>")
        self.mapping_hint.setText("Applies across this library   /   " +
                                  (" · ".join(_term(term) for term in targets) or "Suppressed"))

    def _map(self, enabled):
        name = self.target.currentText().strip()
        change = self.apply_change(
            lambda: self.store.mapping(self.source.currentData(),
                                       Term(self.target_kind.currentData(), name),
                                       enabled, expected=self.revision),
            "Library mapping updated. Personal choices still win.",
        )
        if change:
            self._mapping_change = change
            self.undo_map.show()
            self._render()
            self.target.setCurrentText(name)

    def _undo_mapping(self):
        if self._mapping_change and self.apply_change(
            lambda: self.store.undo(self._mapping_change) or True, "Mapping undone.",
        ):
            self._mapping_change = None
            self.undo_map.hide()
            self._render()
