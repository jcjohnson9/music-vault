"""Listening Room palette and narrowly scoped Qt rules for the desktop shell."""
from __future__ import annotations

from music_vault.ui.theme import COLORS

INK = "#FAF7F3"
SECONDARY = "#C6C1BF"
QUIET = "#AAA7A7"
JADE = "#73E8B6"
BACKGROUND = "#181718"
PANEL = "#19191B"
SELECTED = "#343534"
CURRENT = "#233C34"
HOVER = "#2A292B"


def room_stylesheet() -> str:
    focus = COLORS["focus_ring"]
    return f"""
QWidget#AppRoot {{background: {BACKGROUND};}}
QFrame#Sidebar {{background: #101112; border: 0; border-radius: 0;}}
QFrame#Sidebar QLabel#Brand {{font-size:18px;color:{INK};}}
QFrame#Sidebar QLabel#LogoBadge {{background:transparent; border:0; padding:0;}}
QFrame#Sidebar QLabel#SectionLabel {{ color: {QUIET}; font-size:11px; letter-spacing:1.2px; }}
QFrame#Sidebar QPushButton#SidebarButton {{
    border-radius:8px; color:{SECONDARY}; min-height:30px; border:1px solid transparent;
    text-align:left; padding:0 6px 0 11px; font-weight:500; font-size:14px;
}}
QFrame#Sidebar QPushButton#SidebarButton:checked {{
    background:#252B29; color:{INK}; font-weight:600; border:1px solid transparent;
}}
QFrame#Sidebar QPushButton#SidebarButton:hover {{ background:#252626; color:{INK}; }}
QFrame#Sidebar QListWidget#PlaylistList {{background:transparent; border:0; outline:0; padding:0;}}
QFrame#Sidebar QListWidget#PlaylistList::item {{
    padding: 2px 8px; height:32px; color:{SECONDARY}; border:0; border-radius:6px;
}}
QFrame#Sidebar QListWidget#PlaylistList::item:hover {{background:{HOVER};color:{INK};}}
QFrame#Sidebar QListWidget#PlaylistList::item:selected {{background:{CURRENT};color:{JADE};}}
QFrame#Sidebar QListWidget#PlaylistList:focus {{border:1px solid {focus};}}
QSplitter#WorkSplit::handle {{background:#29292B;}}
QFrame#RoomNavigation, QFrame#RoomHeading, QFrame#RoomTracks,
QFrame#RoomBrowser, QFrame#PlayerBar QFrame#PlayerRegion, QFrame#PlayerCenter {{
    background:transparent; border:none; padding:0;
}}
QFrame#RoomSearch {{background:rgba(230,226,230,23);border:1px solid transparent;border-radius:19px;}}
QFrame#RoomSearch[editing="true"] {{border:1px solid {focus};}}
QFrame#RoomSearch QLineEdit#SearchBox {{
    min-height:0; background: transparent; border:none; padding: 0 2px;
    color:{INK}; selection-background-color:{CURRENT}; font-size:14px;
}}
QFrame#RoomNavigation QPushButton, QFrame#RoomHeading QPushButton,
QFrame#PlayerBar QPushButton, QFrame#Sidebar QPushButton#NewPlaylist {{
    min-height:0; min-width:0; border:1px solid transparent; border-radius: 15px;
    color:{SECONDARY}; font-weight:600; font-size:13px; padding:0 7px; background:transparent;
}}
QFrame#RoomNavigation QPushButton#HistoryArrow, QFrame#PlayerBar QPushButton,
QFrame#Sidebar QPushButton#NewPlaylist, QFrame#RoomHeading QPushButton#OverflowActionButton {{
    padding:0;
}}
QFrame#RoomNavigation QPushButton#ScopeButton {{
    background:rgba(240,236,236,20); border-radius:13px; padding:0 9px;
    color:{INK}; font-size:12px;
}}
QFrame#RoomNavigation QPushButton#ScopeButton::menu-indicator, QFrame#RoomHeading QPushButton#OverflowActionButton::menu-indicator {{image:none;width:0;}}
QFrame#RoomHeading QPushButton#SoftButton {{min-height:32px;border-radius:17px; background:rgba(230,225,228,22);padding:0 13px;color:{INK};}}
QFrame#RoomHeading QPushButton#QueueTrack {{min-height:32px; padding:0 5px;}}
QFrame#RoomHeading QPushButton#PrimaryButton {{
    min-height:34px; color:#08251A; font-weight:650; background:{JADE}; border-radius:18px; padding:0 15px;
}}
QFrame#RoomHeading QLabel#RoomTitle {{font-size:32px;font-weight:700;color:{INK};}}
QFrame#RoomHeading QLabel#RoomTitle[detail="true"] {{font-size:39px;}}
QFrame#RoomHeading QLabel#RoomTitle[compact="true"] {{font-size:26px;}}
QFrame#RoomHeading QLabel#RoomCount {{font-size:15px;font-weight:500;color:{QUIET};}}
QFrame#RoomHeading QLabel#RoomKind {{font-size:11px;font-weight:600;letter-spacing:1.3px;color:{SECONDARY};}}
QFrame#RoomHeading QLabel#RoomInfo {{font-size:13px;color:{SECONDARY};}}
QFrame#RoomHeading QComboBox {{min-height:26px; padding: 3px 22px 3px 10px; border-radius:8px;
    color:{INK};background:#2c2a2b;border:1px solid #4a4749;}}
QFrame#RoomHeading QComboBox:focus {{border-color:{JADE};}}
QFrame#RoomHeading QLabel#ManagedSourceBadge {{padding:3px 6px;}}
QTableView#LibraryTable {{
    background:transparent; border:1px solid transparent; border-radius:6px;
    selection-background-color:{SELECTED}; outline:0; padding:0;
}}
QFrame#RoomTracks QTableView#LibraryTable:focus {{border-color:{focus};}}
QTableView#LibraryTable QHeaderView, QTableView#LibraryTable QHeaderView::section {{
    background:transparent; padding:0; border:0;
}}
QFrame#RoomTracks QTableView#LibraryTable::item {{padding:0; border:0;}}
QFrame#RoomBrowser QListView {{background:transparent;border:1px solid transparent;}}
QFrame#RoomBrowser QListView:focus {{border-color:{focus};}}
QFrame#RoomNavigation QPushButton:hover, QFrame#RoomHeading QPushButton:hover,
QFrame#Sidebar QPushButton#NewPlaylist:hover, QFrame#PlayerBar QPushButton:hover {{
    background:rgba(255,250,250,28); color:{INK};
}}
QFrame#RoomHeading QPushButton#SoftButton:hover, QFrame#RoomNavigation QPushButton#ScopeButton:hover {{
    background:rgba(255,250,250,40);
}}
QFrame#RoomHeading QPushButton#PrimaryButton:hover {{background:#91F4C9;}}
QFrame#RoomHeading QPushButton:disabled, QFrame#RoomNavigation QPushButton:disabled,
QFrame#RoomHeading QPushButton#PrimaryButton:disabled, QFrame#PlayerBar QPushButton:disabled {{
    background:transparent; color:#888587;
}}
QFrame#PlayerBar {{ background:#191A1C;border:0;border-top:1px solid #333336; border-radius:0; padding:0; }}
QFrame#PlayerBar QLabel#CoverArt {{background:#26282A;border:0;border-radius:8px;}}
QFrame#PlayerBar QLabel#NowTitle {{color:{INK};font-weight:600;font-size:15px;}}
QFrame#PlayerBar QLabel#MutedLabel {{color:{SECONDARY};font-size:13px;}}
QFrame#PlayerBar QLabel#TinyLabel {{color:{SECONDARY};font-size:11px;}}
QFrame#PlayerBar QPushButton#PlayButton {{
    min-width:40px;min-height:40px; max-width:40px;max-height:40px; border:1px solid transparent; background:{INK};border-radius:21px; padding:0;
}}
QFrame#PlayerBar QPushButton#CircleButton, QFrame#PlayerBar QPushButton#ModeButtonActive,
QFrame#PlayerBar QPushButton#ModeButton, QFrame#PlayerBar QPushButton#QueueButton {{
    min-height:32px;min-width:30px;border-radius:16px;
}}
QFrame#RoomHeading QPushButton#OverflowActionButton, QFrame#RoomNavigation QPushButton#HistoryArrow {{
    min-height:32px;min-width:32px;max-height:32px;max-width:32px;
}}
QFrame#PlayerBar QPushButton#PlayButton:hover {{background:#FFFFFF;}}
QFrame#PlayerBar QPushButton#ModeButtonActive, QFrame#PlayerBar QPushButton#QueueButton:checked {{
    color:{JADE};background:{CURRENT}; border:1px solid transparent;
}}
QFrame#PlayerBar QPushButton#ModeButtonActive:hover, QFrame#PlayerBar QPushButton#QueueButton:hover {{
    background:#354A44;
}}
QFrame#PlayerBar QSlider::groove:horizontal {{
    height:4px;background:#46484D;border:0;border-radius:2px;
}}
QFrame#PlayerBar QSlider::sub-page:horizontal {{background:{JADE};border-radius:2px;}}
QFrame#PlayerBar QSlider::add-page:horizontal {{background:#46484D;border-radius:2px;}}
QFrame#PlayerBar QSlider::handle:horizontal {{
    width:10px; border:none; background:{INK};margin:-3px 0; border-radius:5px;
}}
QFrame#PlayerBar QSlider::handle:horizontal:focus {{background:{focus};width:14px;border-radius:7px;margin:-5px 0;}}
QFrame#Sidebar QPushButton#SidebarButton:focus, QFrame#Sidebar QPushButton#NewPlaylist:focus,
QFrame#RoomNavigation QPushButton:focus, QFrame#RoomNavigation QPushButton#ScopeButton:focus,
QFrame#RoomHeading QPushButton:focus, QFrame#RoomHeading QPushButton#SoftButton:focus,
QFrame#RoomHeading QPushButton#PrimaryButton:focus, QFrame#PlayerBar QPushButton:focus,
QFrame#PlayerBar QPushButton#PlayButton:focus, QFrame#PlayerBar QPushButton#ModeButtonActive:focus,
QFrame#PlayerBar QPushButton#QueueButton:focus {{border:1px solid {focus};}}
QFrame#PlayerBar QLabel[contextLink="true"]:focus {{border:1px solid {focus};border-radius:4px;}}
QFrame#PlayerBar QLabel#TransportNote {{color:#F8CCA6;font-size:11px;font-weight:600;}}
QLabel#AdminTitle {{color:{INK};font-size:31px;font-weight:700;}}
QFrame#PreferencesGroup QSpinBox, QFrame#PreferencesGroup QComboBox, QFrame#PreferencesGroup QLineEdit {{
    min-height:36px; background:#171719; color:{INK}; border:1px solid #464448; border-radius:9px; padding:0 10px;
}}
QFrame#PreferencesGroup QSpinBox:focus, QFrame#PreferencesGroup QComboBox:focus,
QFrame#PreferencesGroup QLineEdit:focus {{border-color:{focus};}}
QFrame#PreferencesGroup QSpinBox::up-button, QFrame#PreferencesGroup QSpinBox::down-button {{width:24px;}}
QFrame#PreferencesGroup QLabel#MutedLabel, QWidget#SyncCenter QLabel#MutedLabel {{color:{SECONDARY};font-size:13px;}}
QFrame#PreferencesGroup QCheckBox::indicator:checked {{background-color:{JADE};border-color:{JADE};}}
QPushButton#SavePreferences {{background:{JADE};color:#0C271B;border-radius:17px;border:1px solid transparent;}}
QPushButton#SavePreferences:hover {{background:#90F3C9;}}
QPushButton#SavePreferences:focus {{border-color:{focus};}}
QTabWidget#Preferences QTabBar {{background:transparent;}}
QTabWidget#Preferences::pane {{background:transparent; border:0;}}
QTabWidget#Preferences QTabBar::tab {{
    background:transparent; color:{SECONDARY}; font-weight:600; font-size:13px;
    padding:10px 13px; border-bottom:2px solid transparent;
}}
QTabWidget#Preferences QTabBar::tab:selected {{color:{INK};border-color:{JADE};}}
QTabWidget#Preferences QTabBar:focus::tab:selected {{background:#363638;}}
QWidget#PreferencePage,QScrollArea#SettingsScroll,QScrollArea#SyncScroll,QWidget#SyncCenter {{
    background:transparent; border:0;
}}
QFrame#PreferencesGroup, QFrame#SourceColumn {{
    background:rgba(35,35,37,212);border:1px solid #393638;border-radius:14px;
}}
QFrame#PreferencesGroup QLabel#PreferenceTitle, QFrame#SourceColumn QLabel#CardTitle {{
    color:{INK};font-size:18px;font-weight:600;
}}
QFrame#PreferencesGroup QLabel#StatusLine, QFrame#SourceColumn QLabel#StatusLine {{
    color:{SECONDARY}; font-size:13px; padding:0; border:0; background:transparent;
}}
QWidget#SyncCenter QPushButton, QFrame#PreferencesGroup QPushButton {{
    min-height:32px;padding:0 10px; font-size:13px;
}}
QWidget#SyncCenter QPushButton#PrimaryButton {{
    background:{JADE}; border-color:{JADE};color:#0B201B;
}}
QWidget#SyncCenter QPushButton#PrimaryButton:disabled {{
    background:#323237;border-color:transparent; color:#AAA6A9;
}}
QWidget#SyncCenter QPushButton#PrimaryButton:hover {{background:#96F8CF;}}
QWidget#SyncCenter QPushButton:focus, QFrame#PreferencesGroup QPushButton:focus {{
    border-color:{focus};
}}
QWidget#SyncCenter QFrame#SyncMetricCard {{min-height:40px; border:0; background:#2C2C2F; border-radius:8px;}}
QWidget#SyncCenter QLabel#SyncMetricValue {{font-size:19px;color:{INK};}}
QWidget#SyncCenter QTabWidget#SyncDetailTabs::pane {{background:#171718; border:0;}}
QWidget#SyncCenter QTabWidget#SyncDetailTabs QTabBar::tab:selected {{border-bottom-color:{JADE};}}
QWidget#SyncCenter QLabel#SyncSourceError {{padding:5px 8px;}}
QWidget#SyncCenter QListWidget#SyncLinkedFiles, QWidget#SyncCenter QListWidget#SyncFailureList,
QWidget#SyncCenter QListWidget#SyncHistoryList {{
    background:#171718; padding:3px; color:{INK}; border-radius:7px; border:1px solid transparent;outline:0;
}}
QWidget#SyncCenter QListWidget#SyncLinkedFiles::item {{min-height:37px; padding:4px 8px;border-radius:6px;}}
QWidget#SyncCenter QListWidget#SyncLinkedFiles::item:selected {{background:{CURRENT};color:{INK};}}
QWidget#SyncCenter QListWidget#SyncLinkedFiles:focus, QWidget#SyncCenter QListWidget#SyncFailureList:focus,
QWidget#SyncCenter QListWidget#SyncHistoryList:focus, QWidget#SyncCenter QListWidget#SyncSourceList:focus {{border:1px solid {focus};}}
QLabel#ListeningNotice {{background:#EEF6F0;color:#111915;border:0;border-radius:9px;padding:9px 16px;font-size:13px;font-weight:600;}}
QTableView#LibraryTable QScrollBar {{border:0; margin:0;}}
QScrollBar:vertical {{width:7px;background:transparent;}}
QScrollBar::handle:vertical {{background:#464649;border-radius:3px;min-height:32px;}}
"""
