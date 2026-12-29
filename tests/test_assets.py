from __future__ import annotations

import hashlib
from pathlib import Path

from vm_lab.assets import discover_assets, link_isos, symlink_report, verify_checksums
from vm_lab.config import Config


def _populate(cfg: Config) -> dict[str, Path]:
    files = {
        "linux/ubuntu/ubuntu-26.04.1-desktop-amd64.iso": b"ubuntu",
        "linux/fedora/fedora-44-workstation-amd64.iso": b"fedora",
        "cloud/fedora-44-cloud-amd64.qcow2": b"cloud",
        "rescue/ventoy/ventoy-1.1.19-linux.tar.gz": b"ventoy",
        "rescue/ventoy/sha256.txt": b"",
    }
    created: dict[str, Path] = {}
    for rel, body in files.items():
        p = cfg.os_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(body)
        created[Path(rel).name] = p
    h = hashlib.sha256(b"ventoy").hexdigest()
    created["sha256.txt"].write_text(f"{h}  ventoy-1.1.19-linux.tar.gz\n{h}  absent-livecd.iso\n")
    return created


def test_link_isos_and_report(cfg: Config):
    created = _populate(cfg)
    found = discover_assets(cfg.os_dir)
    assert set(found) == set(created)
    result = link_isos(cfg)
    assert len(result.linked) == len(created)
    assert all((cfg.iso_dir / name).is_symlink() for name in created)
    assert (cfg.iso_dir / "ubuntu-26.04.1-desktop-amd64.iso").resolve() == created["ubuntu-26.04.1-desktop-amd64.iso"]
    report = symlink_report(cfg)
    assert report.ok == sorted(created)
    assert not report.broken and not report.absent
    again = link_isos(cfg)
    assert not again.linked and len(again.kept) == len(created)
    ok, msg, checked = verify_checksums(cfg)
    assert ok and checked == ["ventoy-1.1.19-linux.tar.gz"]
    assert "1/1" in msg


def test_broken_and_stale_symlinks(cfg: Config):
    created = _populate(cfg)
    link_isos(cfg)
    created["fedora-44-workstation-amd64.iso"].unlink()
    (cfg.iso_dir / "obsolete.img").symlink_to("/nonexistent/obsolete.img")
    result = link_isos(cfg)
    assert "pruned:obsolete.img" in result.kept
    assert "pruned:fedora-44-workstation-amd64.iso" in result.kept
    report = symlink_report(cfg)
    assert not report.broken and not report.absent
    assert not (cfg.iso_dir / "obsolete.img").is_symlink()
    assert not (cfg.iso_dir / "fedora-44-workstation-amd64.iso").is_symlink()


def test_non_artifact_noise_is_ignored(cfg: Config):
    created = _populate(cfg)
    (cfg.os_dir / "rescue" / "medicat-usb" / "bin").mkdir(parents=True)
    (cfg.os_dir / "rescue" / "medicat-usb" / "bin" / "tool.exe").write_bytes(b"x")
    (cfg.os_dir / "rescue" / "medicat-usb" / "notes.txt").write_text("hi", encoding="utf-8")
    (cfg.os_dir / "windows" / "runtimes" / "dlls").mkdir(parents=True)
    (cfg.os_dir / "windows" / "runtimes" / "dlls" / "d3dx9_42.zip").write_bytes(b"x")
    found = discover_assets(cfg.os_dir)
    assert set(found) == set(created)
    link_isos(cfg)
    names = {p.name for p in cfg.iso_dir.iterdir()}
    assert "tool.exe" not in names and "notes.txt" not in names
    assert "d3dx9_42.zip" not in names


def test_checksum_mismatch(cfg: Config):
    _populate(cfg)
    link_isos(cfg)
    (cfg.iso_dir / "sha256.txt").write_text("0" * 64 + "  ventoy-1.1.19-linux.tar.gz\n")
    ok, msg, checked = verify_checksums(cfg)
    assert not ok and "mismatch" in msg and checked == []
