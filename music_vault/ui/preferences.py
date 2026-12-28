"""Keyboard-accessible settings pages; drafts live until the window saves them."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QLabel, QScrollArea, QTabWidget, QVBoxLayout, QWidget


class Preferences(QTabWidget):
    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("Preferences")
        self.setAccessibleName("Settings sections")
        self.setDocumentMode(True)
        self.tabBar().setExpanding(False)
        self.setUsesScrollButtons(True)
        self.setElideMode(Qt.ElideNone)

    def section(self, name):
        page = QWidget()
        page.setObjectName("PreferencePage")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 12, 8, 18)
        layout.setSpacing(14)
        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setObjectName("SettingsScroll")
        scroll.setWidgetResizable(True)
        scroll.setAccessibleName(name.replace("&&", "&"))
        scroll.setWidget(page)
        self.addTab(scroll, name)
        return layout


def group(section, title, *items):
    """Give related edits one quiet surface, without nesting scroll areas."""
    card = QFrame()
    card.setObjectName("PreferencesGroup")
    layout = QVBoxLayout(card)
    layout.setContentsMargins(18, 16, 18, 18)
    layout.setSpacing(11)
    if isinstance(title, str):
        title = QLabel(title)
    title.setObjectName("PreferenceTitle")
    layout.addWidget(title)
    for item in items:
        if isinstance(item, str):
            item = QLabel(item)
            item.setWordWrap(True)
            item.setObjectName("MutedLabel")
        if isinstance(item, QLabel):
            item.setTextFormat(Qt.PlainText)
        if isinstance(item, QWidget):
            layout.addWidget(item)
        else:
            layout.addLayout(item)
    section.addWidget(card)
