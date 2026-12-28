from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from music_vault import app
from music_vault.core import settings_store
from music_vault.core.runtime_policy import RuntimePolicy
from music_vault.metadata.intelligence_settings import DiscogsTokenStore
from music_vault.ui.onboarding import OnboardingResult


def _setup_result(folder: Path, **changes) -> OnboardingResult:
    default = dict(
        data_folder=folder, download_folder=folder / "downloads",
        local_import_folder=None, api_key="synthetic-setup-marker",
        authorized_use_acknowledged=True, audio_quality="320",
        ffmpeg_location=None, create_shortcut=False,
    )
    return OnboardingResult(**{**default, **changes})


def test_recovery_preserves_unknown_values_but_never_reinstates_permissions(tmp_path):
    path = tmp_path / "settings.json"
    previous = {
        "extension": [{"opaque": "retained", "youtube_api_key": "synthetic-marker"}],
        "discogs_token": "synthetic-marker",
        "metadata_intelligence_enabled": True,
        "metadata_writeback_enabled": True,
        "metadata_intelligence_consent_version": 1,
        "lyrics_online_lookup_enabled": True,
        "lyrics_lookup_consent_version": 1,
        "artist_image_fetch_enabled": True,
        "authorized_use_acknowledged": True,
    }
    path.write_text(json.dumps(previous), encoding="utf-8")
    settings_store.write_config(path, {**previous, "volume_percent": 70})
    backup = tmp_path / "settings.json.bak"
    for file in (path, backup):
        assert "synthetic-marker" not in file.read_text(encoding="utf-8")
    good = backup.read_bytes()
    path.write_bytes(b"{")
    recovered, state = settings_store.read_config(path)
    assert state == "recovered"
    assert recovered["extension"] == [{"opaque": "retained"}]
    assert all(not value for key, value in recovered.items() if key != "extension")
    with pytest.raises(ValueError):
        settings_store.write_config(path, recovered)
    assert path.read_bytes() == b"{"
    settings_store.write_config(path, recovered, repair=True)
    assert settings_store.read_config(path) == (recovered, "primary")
    assert backup.read_bytes() == good


@pytest.mark.parametrize("malformed", [b"", b"[]", b"broken", b"\xff", b'{"x": NaN}'])
def test_unrecoverable_primary_is_never_overwritten(tmp_path, malformed):
    path = tmp_path / "settings.json"
    path.write_bytes(malformed)
    assert settings_store.read_config(path) == (None, "damaged")
    with pytest.raises(ValueError):
        settings_store.write_config(path, {"volume_percent": 70}, repair=True)
    assert path.read_bytes() == malformed


@pytest.mark.parametrize("target", ["settings.json", "settings.json.bak", "key.txt", "token.txt"])
def test_failure_does_not_lose_original_or_leave_temporary_secret(tmp_path, monkeypatch, target):
    monkeypatch.delenv("MUSIC_VAULT_ACCEPTANCE_NO_SECRETS", raising=False)
    monkeypatch.delenv("MUSIC_VAULT_ACCEPTANCE_NO_NETWORK", raising=False)
    path = tmp_path / "settings.json"
    key, token = tmp_path / "key.txt", tmp_path / "token.txt"
    path.write_bytes(b'{"extension": true}')
    key.write_bytes(b"old")
    token.write_bytes(b"old")
    replace = settings_store.os.replace

    def fail_replace(src, dst):
        assert src.parent == tmp_path
        if dst.name == target:
            raise PermissionError("Synthetic refusal")
        replace(src, dst)

    monkeypatch.setattr(settings_store.os, "replace", fail_replace)
    with pytest.raises(OSError):
        if target == key.name:
            settings_store.write_credential(key, "synthetic-new", RuntimePolicy())
        elif target == token.name:
            DiscogsTokenStore(token).save("synthetic-new")
        else:
            settings_store.write_config(path, {"extension": False})
    assert path.read_bytes() == b'{"extension": true}'
    assert key.read_bytes() == token.read_bytes() == b"old"
    assert {entry.name for entry in tmp_path.iterdir()} <= {
        "key.txt", "token.txt", "settings.json", "settings.json.bak",
    }


@pytest.mark.parametrize("policy", [
    RuntimePolicy(acceptance_no_network=True),
    RuntimePolicy(acceptance_no_secrets=True),
    RuntimePolicy(migration_performed=True),
])
def test_deferred_launch_never_touches_credential_editor_or_storage(policy, tmp_path):
    deferred = Mock()
    window = SimpleNamespace(_current_runtime_policy=lambda: policy, _show_provider_deferred=deferred)
    app.MusicVaultWindow.save_youtube_api_key(window)
    app.MusicVaultWindow.remove_youtube_api_key(window)
    assert deferred.call_count == 2
    with pytest.raises(ValueError):
        settings_store.write_credential(tmp_path / "key.txt", "synthetic", policy)
    with pytest.raises(ValueError):
        app._persist_setup({}, _setup_result(tmp_path), policy)
    assert not list(tmp_path.iterdir())


def test_deferred_guide_keeps_local_setup_but_never_offers_key_changes(tmp_path, qapp):
    wizard = app.FirstRunWizard(
        portable_folder=tmp_path, data_folder=tmp_path,
        download_folder=tmp_path / "downloads", credential_changes_allowed=False,
    )
    try:
        wizard.authorized_ack.setChecked(True)
        wizard.configure_youtube.setChecked(True)
        assert not wizard.configure_youtube.isEnabled()
        assert not wizard.api_key.isEnabled()
        wizard.api_key.setText("synthetic-ignored")
        wizard.local_import_folder.setText(str(tmp_path))
        result = wizard.result_values()
        assert not result.api_key
        assert result.local_import_folder == tmp_path.resolve()
    finally:
        wizard.close()


def test_setup_key_failure_distinguishes_saved_settings_and_keeps_old_key(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    key = tmp_path / "key.txt"
    key.write_bytes(b"synthetic-old")
    monkeypatch.setattr(app, "config_path", lambda: path)
    monkeypatch.setattr(app, "youtube_api_key_path", lambda: key)
    monkeypatch.setattr(app, "write_credential", Mock(side_effect=OSError("private")))
    warning = Mock()
    monkeypatch.setattr(app.QMessageBox, "warning", warning)
    result = _setup_result(tmp_path)
    app._persist_setup({"extension": 42}, result, RuntimePolicy())
    assert key.read_bytes() == b"synthetic-old"
    assert json.loads(path.read_text(encoding="utf-8"))["extension"] == 42
    warning.assert_called_once()
    assert "Setup was saved" in warning.call_args.args[2]
    assert "private" not in str(warning.call_args)
    assert result.api_key not in str(warning.call_args)


def test_reopened_setup_publishes_new_configuration_before_probe_invalidates(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setattr(app, "config_path", lambda: path)
    monkeypatch.setattr(app, "QTimer", Mock())
    probed = []
    result = _setup_result(tmp_path, api_key="", ffmpeg_location="synthetic-new")
    window = SimpleNamespace(
        config={"ffmpeg_location": "synthetic-old"},
        _current_runtime_policy=RuntimePolicy,
        invalidate_ffmpeg_discovery=lambda: probed.append(window.config["ffmpeg_location"]),
        youtube_key_stored=lambda: False, write_app_status=Mock(), statusBar=lambda: Mock(),
    )
    app.MusicVaultWindow.apply_onboarding_result(window, result)
    assert probed == ["synthetic-new"]


def test_recovering_launch_cannot_silently_repair_during_settings_migration(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    path.write_bytes(b"broken")
    (tmp_path / "settings.json.bak").write_bytes(b'{"volume_percent": 31}')
    monkeypatch.setattr(app, "config_path", lambda: path)
    monkeypatch.setattr(app, "default_downloads_dir", lambda: tmp_path / "downloads")
    monkeypatch.setattr(app, "inspect_runtime_evidence", Mock(side_effect=AssertionError))
    assert app.prepare_first_run(None) == (True, None)
    window = SimpleNamespace(
        default_config=lambda: app.MusicVaultWindow.default_config(window),
        config_file_path=lambda: path, statusBar=Mock(),
    )
    window.config = app.MusicVaultWindow.load_config(window)
    assert window._config_state == "recovered"
    assert window.config["volume_percent"] == 31
    assert not app.MusicVaultWindow.save_config(window)
    assert path.read_bytes() == b"broken"


def test_setup_stores_separately_only_once_and_queues_import_without_retaining_key(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    key = tmp_path / "key.txt"
    monkeypatch.setattr(app, "config_path", lambda: path)
    monkeypatch.setattr(app, "youtube_api_key_path", lambda: key)
    result = _setup_result(tmp_path, local_import_folder=tmp_path)
    assert result.api_key not in repr(result)
    selected = app._persist_setup({"extension": 42}, result, RuntimePolicy())
    assert selected["extension"] == 42
    assert key.read_text(encoding="utf-8") == result.api_key
    assert result.api_key not in path.read_text(encoding="utf-8")

    def forbidden(*args, **kwargs):
        pytest.fail("Completed setup must neither inspect the library nor save again")

    monkeypatch.setattr(app, "inspect_runtime_evidence", forbidden)
    monkeypatch.setattr(app, "write_config", forbidden)
    monkeypatch.setattr(app, "write_credential", forbidden)
    assert app.prepare_first_run(None) == (True, None)
    scheduled = []
    monkeypatch.setattr(app, "QTimer", SimpleNamespace(singleShot=lambda *args: scheduled.append(args)))
    window = SimpleNamespace(
        config=selected, youtube_key_stored=lambda: True, write_app_status=Mock(),
        _start_library_scan=Mock(), statusBar=lambda: Mock(),
    )
    app.MusicVaultWindow.apply_onboarding_result(window, result, already_persisted=True)
    window._start_library_scan.assert_not_called()
    delay, context, callback = scheduled[0]
    assert delay == 0 and context is window
    assert "result" not in callback.__code__.co_freevars
    callback()
    window._start_library_scan.assert_called_once_with(str(tmp_path), wait_for_metadata=True)


def test_credential_replacement_is_explicit_and_removal_requires_confirmation(tmp_path, monkeypatch):
    key = tmp_path / "key.txt"
    key.write_bytes(b"synthetic-old")
    editor = Mock()
    changed = Mock()
    window = SimpleNamespace(
        settings_api_key=editor, api_key_path=lambda: key, _current_runtime_policy=RuntimePolicy,
        _youtube_key_changed=changed,
    )
    warning = Mock()
    monkeypatch.setattr(app.QMessageBox, "warning", warning)
    editor.text.return_value = "invalid synthetic"
    app.MusicVaultWindow.save_youtube_api_key(window)
    assert key.read_bytes() == b"synthetic-old"
    warning.assert_called_once()
    changed.assert_not_called()
    editor.text.return_value = "synthetic-new"
    app.MusicVaultWindow.save_youtube_api_key(window)
    assert key.read_bytes() == b"synthetic-new"
    monkeypatch.setattr(app.QMessageBox, "question", lambda *args: app.QMessageBox.No)
    app.MusicVaultWindow.remove_youtube_api_key(window)
    assert key.exists()
    monkeypatch.setattr(app.QMessageBox, "question", lambda *args: app.QMessageBox.Yes)
    app.MusicVaultWindow.remove_youtube_api_key(window)
    assert not list(tmp_path.iterdir())
    assert changed.call_count == 2


def test_ordinary_settings_save_uses_stored_state_and_never_touches_youtube_editor(
    tmp_path, monkeypatch,
):
    path = tmp_path / "settings.json"
    window = Mock()
    window._current_runtime_policy.return_value = RuntimePolicy()
    window._provider_work_allowed.return_value = False
    window.config_file_path.return_value = path
    window.config = {
        "extension": 42, "metadata_intelligence_consent_version": 1,
        "metadata_discogs_consent_version": 1, "metadata_writeback_enabled": True,
    }
    window.party_mode_window = None
    window.settings_download_folder.text.return_value = str(tmp_path / "downloads")
    window.settings_download_quality_profile.currentData.return_value = "best_original"
    window.settings_ffmpeg_location.text.return_value = ""
    window.settings_quality.currentText.return_value = "320"
    window.settings_party_quality.currentText.return_value = "High"
    window.settings_party_frame_rate.currentText.return_value = "30 FPS"
    window.settings_party_overlay_timeout.value.return_value = 7
    window.settings_party_preset.currentText.return_value = "Aurora"
    window.settings_metadata_intelligence.isChecked.return_value = True
    window.settings_metadata_discogs.isChecked.return_value = True
    window.discogs_token_store.stored.return_value = True
    monkeypatch.setattr(app.QMessageBox, "information", Mock())
    monkeypatch.setattr(app.QMessageBox, "warning", Mock())
    app.MusicVaultWindow.save_settings_from_ui(window)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["extension"] == 42 and saved["metadata_discogs_enabled"] is True
    window.settings_api_key.text.assert_not_called()
    window.api_key_path.assert_not_called()
    window.discogs_token_store.configured.assert_not_called()
    window.discogs_token_store.stored.assert_called_once()
    old = dict(window.config)
    window.settings_quality.currentText.return_value = "256"
    monkeypatch.setattr(app, "write_config", Mock(side_effect=OSError))
    app.MusicVaultWindow.save_settings_from_ui(window)
    assert window.config == old
    app.QMessageBox.information.assert_called_once()
    app.QMessageBox.warning.assert_called_once()
