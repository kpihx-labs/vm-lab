from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

import vm_lab.libvirt as lv
import vm_lab.provision as pv
from vm_lab.cli import app
from vm_lab.config import Config

runner = CliRunner()


def test_version_and_help():
    res = runner.invoke(app, ["--version"])
    assert res.exit_code == 0 and "1.1.1" in res.stdout
    res = runner.invoke(app, ["--help"])
    assert res.exit_code == 0
    for cmd in ("init", "link-isos", "doctor", "list", "create", "clone", "tune",
                "start", "stop", "reboot", "destroy", "viewer", "console", "ssh",
                "snapshot", "revert", "snapshots"):
        assert cmd in res.stdout


def test_init_and_link_isos(cfg: Config, monkeypatch: pytest.MonkeyPatch,
                            fake_run, tmp_path: Path):
    monkeypatch.setenv("VM_LAB_CONFIG", str(tmp_path / "fresh" / "config.jsonc"))
    # Point the seeded config at the isolated test OS tree after init.
    iso = cfg.os_dir / "linux" / "fedora" / "fedora-44-workstation-amd64.iso"
    iso.parent.mkdir(parents=True, exist_ok=True)
    iso.write_bytes(b"ISO")
    res = runner.invoke(app, ["init", "--no-link"])
    assert res.exit_code == 0, res.output
    loaded = Config.load()
    assert loaded.config_path is not None and loaded.config_path.is_file()
    monkeypatch.setattr("vm_lab.cli._cfg", lambda: cfg)
    res = runner.invoke(app, ["link-isos"])
    assert res.exit_code == 0
    assert (cfg.iso_dir / "fedora-44-workstation-amd64.iso").is_symlink()


def test_doctor_pass(cfg: Config, monkeypatch: pytest.MonkeyPatch, fake_run):
    monkeypatch.setattr("vm_lab.cli._cfg", lambda: cfg)
    monkeypatch.setattr("vm_lab.cli.Path", Path)
    monkeypatch.setattr("vm_lab.cli.virsh", lambda c, *a, **kw: subprocess.CompletedProcess(
        ["virsh", *a], 0, "default\n" if a[0] == "pool-list" else "win11\n", ""
    ))
    monkeypatch.setattr("vm_lab.cli.ensure_libvirt_access", lambda *a, **kw: None)
    res = runner.invoke(app, ["doctor"])
    assert res.exit_code == 0, res.output
    assert "doctor: PASS" in res.stdout


def test_list_table(cfg: Config, monkeypatch: pytest.MonkeyPatch):
    from vm_lab.libvirt import DomainInfo
    monkeypatch.setattr("vm_lab.cli._cfg", lambda: cfg)
    monkeypatch.setattr("vm_lab.cli.list_domains", lambda c: [
        DomainInfo("demo", "running", "4", "6144", "demo.qcow2", "192.168.122.10")
    ])
    res = runner.invoke(app, ["list"])
    assert res.exit_code == 0
    assert "demo" in res.stdout and "192.168.122.10" in res.stdout


def test_lifecycle_and_snapshots_via_cli(cfg: Config, monkeypatch: pytest.MonkeyPatch, fake_run):
    calls, responses = fake_run
    responses["virsh --connect qemu:///test dominfo vm1"] = subprocess.CompletedProcess([], 0, "Name: vm1\n", "")
    responses["virsh --connect qemu:///test domstate vm1"] = subprocess.CompletedProcess([], 0, "running\n", "")
    responses["virsh --connect qemu:///test snapshot-list vm1 --name"] = subprocess.CompletedProcess(
        [], 0, "clean-base\n", ""
    )
    monkeypatch.setattr("vm_lab.cli._cfg", lambda: cfg)
    assert runner.invoke(app, ["start", "vm1"]).exit_code == 0
    assert runner.invoke(app, ["stop", "vm1"]).exit_code == 0
    assert runner.invoke(app, ["snapshot", "vm1", "clean-base"]).exit_code == 0
    assert runner.invoke(app, ["revert", "vm1", "clean-base"]).exit_code == 0
    out = runner.invoke(app, ["snapshots", "vm1"])
    assert out.exit_code == 0 and "clean-base" in out.stdout


def test_cli_error_is_graceful(cfg: Config, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("vm_lab.cli._cfg", lambda: cfg)
    res = runner.invoke(app, ["create", "does-not-exist"])
    assert res.exit_code == 1
    assert "error:" in res.output
