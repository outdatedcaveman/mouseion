"""get_pdf_dir must not treat a plain local folder named "Google Drive" as Drive (34.5 GB landed on C: that way)."""
from pathlib import Path

from mouseion import pdf_manager as pm


def _cfg(monkeypatch, path=""):
    class C:
        pdf_storage_path = path
    monkeypatch.setattr("mouseion.config.get_config", lambda: C())


def test_local_google_drive_folder_is_not_drive(tmp_path, monkeypatch):
    monkeypatch.setattr(pm.Path, "home", classmethod(lambda cls: tmp_path))
    (tmp_path / "Google Drive").mkdir()
    monkeypatch.delenv("MOUSEION_DRIVE_ROOT", raising=False)
    monkeypatch.setattr(pm, "_drive_mounts", lambda: [])
    _cfg(monkeypatch)
    assert pm.get_pdf_dir() == tmp_path / "Mouseion PDFs"


def test_drive_mount_is_used(tmp_path, monkeypatch):
    mount = tmp_path / "G" / "My Drive"
    mount.mkdir(parents=True)
    monkeypatch.setenv("MOUSEION_DRIVE_ROOT", str(mount))
    _cfg(monkeypatch)
    assert pm.get_pdf_dir() == mount / "Mouseion PDFs"


def test_configured_path_wins(tmp_path, monkeypatch):
    _cfg(monkeypatch, str(tmp_path / "custom"))
    assert pm.get_pdf_dir() == tmp_path / "custom"
