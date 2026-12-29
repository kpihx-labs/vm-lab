from __future__ import annotations

import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import yaml

import vm_lab.cli as cli
import vm_lab.provision as pv
from typer.testing import CliRunner
from vm_lab.config import (
    DEFAULT_IMAGES_DIR,
    DEFAULT_SHARED_DIR,
    Config,
    example_config_text,
    load_jsonc,
)

runner = CliRunner()


def test_xdg_defaults_in_config_and_example():
    assert str(DEFAULT_IMAGES_DIR) == "~/.local/share/vm-lab/images"
    assert str(DEFAULT_SHARED_DIR) == "~/.local/share/vm-lab/shared"
    data = load_jsonc(example_config_text())
    assert data["images_dir"] == "~/.local/share/vm-lab/images"
    assert data["shared_dir"] == "~/.local/share/vm-lab/shared"
    assert "ssh_keys" in data["defaults"] and "timezone" in data["defaults"]


def test_cloud_init_declarative_fields(cfg: Config):
    p = cfg.profiles["fedora-cloud"].merged()
    p.locale = "fr_FR.UTF-8"
    p.timezone = "Europe/Paris"
    p.ssh_keys = ["ssh-ed25519 AAAA key1", "ssh-rsa BBBB key2"]
    p.packages = ["tmux", "vim"]
    p.desktop = "gnome-desktop"
    p.static_ip = "192.168.122.50/24"
    p.gateway = "192.168.122.1"
    p.dns = ["192.168.122.1", "1.1.1.1"]
    files = pv._cloud_init_files("cloud1", p, ssh_key="ssh-ed25519 CCCC key3",
                                 mac="52:54:00:aa:bb:cc")
    data = yaml.safe_load(files["user-data"])
    assert data["locale"] == "fr_FR.UTF-8"
    assert data["timezone"] == "Europe/Paris"
    assert data["users"][0]["name"] == "fedora"
    assert data["users"][0]["plain_text_passwd"] == "labpass"
    assert len(data["users"][0]["ssh_authorized_keys"]) == 3
    assert "tmux" in data["packages"] and "gnome-desktop" in data["packages"]
    net = yaml.safe_load(files["network-config"])
    assert net["ethernets"]["primary"]["addresses"] == ["192.168.122.50/24"]
    assert net["ethernets"]["primary"]["nameservers"]["addresses"] == ["192.168.122.1", "1.1.1.1"]


def test_autoinstall_seed_is_valid_yaml_with_hashed_password(cfg: Config, monkeypatch):
    import shutil
    def _clean(paths):
        for p in ([paths] if isinstance(paths, Path) else list(paths)):
            if p.is_dir() and not p.is_symlink():
                shutil.rmtree(p, ignore_errors=True)
            elif p.exists() or p.is_symlink():
                p.unlink()
    monkeypatch.setattr("vm_lab.provision.trash", _clean)
    p = cfg.profiles["ubuntu-server"].merged()
    p.ssh_keys = ["ssh-ed25519 AAAA lab"]
    p.packages = ["tmux"]
    files = pv._autoinstall_files("ubu1", p, mac="52:54:00:11:22:33")
    doc = yaml.safe_load(files["autoinstall.yaml"])
    assert doc["version"] == 1
    assert doc["identity"]["username"] == "labuser"
    assert doc["identity"]["password"].startswith("$6$")
    assert doc["ssh"]["authorized-keys"] == ["ssh-ed25519 AAAA lab"]
    assert "ubuntu-desktop" in doc["packages"] and "tmux" in doc["packages"]
    assert doc["network"]["ethernets"]["primary"]["dhcp4"] is True
    assert "late-commands" in doc
    assert yaml.safe_load(files["user-data"])["hostname"] == "ubu1"
    iso = pv.build_seed_iso(files, "CIDATA", cfg.generated_dir / "ubu1" / "autoinstall.iso")
    assert iso.is_file() and iso.stat().st_size > 0


def test_autoinstall_static_network(cfg: Config):
    p = cfg.profiles["ubuntu-server"].merged()
    p.static_ip = "192.168.122.60/24"
    p.gateway = "192.168.122.1"
    p.dns = ["1.1.1.1"]
    doc = yaml.safe_load(pv._autoinstall_files("ubu2", p)["autoinstall.yaml"])
    eth = doc["network"]["ethernets"]["primary"]
    assert eth["dhcp4"] is False
    assert eth["addresses"] == ["192.168.122.60/24"]
    assert eth["routes"][0]["via"] == "192.168.122.1"


def test_kickstart_and_preseed_declarative_fields(cfg: Config):
    p = cfg.profiles["fedora-45"].merged()
    p.locale = "de_DE.UTF-8"
    p.timezone = "Europe/Berlin"
    p.ssh_keys = ["ssh-ed25519 AAAA fed"]
    ks = pv._kickstart_files("fed1", p, liveimg=True)["ks.cfg"]
    assert "lang de_DE.UTF-8" in ks
    assert "timezone Europe/Berlin" in ks
    assert "@^workstation-product-environment" in ks
    assert "ssh-ed25519 AAAA fed" in ks

    m = cfg.profiles["mint-27"].merged()
    m.locale = "es_ES.UTF-8"
    m.timezone = "Europe/Madrid"
    m.packages = ["htop"]
    seed = pv._preseed_files("mint1", m)["preseed.cfg"]
    assert "locale string es_ES.UTF-8" in seed
    assert "time/zone string Europe/Madrid" in seed
    assert "htop" in seed


def test_autounattend_declarative_fields_and_xml(cfg: Config):
    p = cfg.profiles["win11"].merged()
    p.locale = "de_DE.UTF-8"
    p.timezone = "W. Europe Standard Time"
    p.ssh_keys = ["ssh-ed25519 AAAA win"]
    files = pv._autounattend_files("win1", p)
    root = ET.fromstring(files["Autounattend.xml"])
    assert root.tag.endswith("unattend")
    text = files["Autounattend.xml"]
    assert "<UILanguage>de-DE</UILanguage>" in text
    assert "<TimeZone>W. Europe Standard Time</TimeZone>" in text
    assert "ssh-ed25519 AAAA win" in text


def test_unattended_mode_autodetection(cfg: Config):
    assert cfg.profiles["win11"].unattended_mode == "autounattend"
    assert cfg.profiles["fedora-cloud"].unattended_mode == "cloud-init"
    assert cfg.profiles["ubuntu-server"].unattended_mode == "autoinstall"
    assert cfg.profiles["mint-27"].unattended_mode == "preseed"
    assert Config.from_dict({
        **load_jsonc(example_config_text()),
        "profiles": {"auto": {"image": "cloud/my-cloud.qcow2", "unattended": True}},
    }).profiles["auto"].unattended_mode == "cloud-init"


def test_zero_click_create_and_opt_out(cfg: Config, fake_run, monkeypatch):
    calls, _ = fake_run
    iso = cfg.os_dir / "linux" / "fedora" / "fedora-45-workstation-amd64.iso"
    iso.parent.mkdir(parents=True)
    iso.write_bytes(b"ISO")
    # No --unattended flag: seed is built from the declarative profile.
    info = pv.create_vm(cfg, "fedora-45", name="f45-auto")
    assert info["seed"] and "kickstart.iso" in info["seed"]
    assert any("kickstart.iso" in " ".join(c) for c in calls)
    calls.clear()
    info = pv.create_vm(cfg, "fedora-45", name="f45-manual", unattended=False)
    assert info["seed"] is None


def test_cli_config_option_and_create_zero_click(cfg: Config, fake_run, monkeypatch, tmp_path):
    calls, _ = fake_run
    iso = cfg.os_dir / "linux" / "fedora" / "fedora-45-workstation-amd64.iso"
    iso.parent.mkdir(parents=True)
    iso.write_bytes(b"ISO")
    cfg_file = tmp_path / "custom.jsonc"
    cfg_file.write_text(example_config_text(), encoding="utf-8")
    monkeypatch.setattr("vm_lab.cli._cfg", lambda: cfg)
    res = runner.invoke(cli.app, ["--config", str(cfg_file), "create", "fedora-45", "--name", "via-config"])
    assert res.exit_code == 0, res.output
    assert cli._CONFIG_OVERRIDE == cfg_file
    assert any("via-config" in " ".join(c) for c in calls)
