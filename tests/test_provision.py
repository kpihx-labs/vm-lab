from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

import vm_lab.libvirt as lv
import vm_lab.provision as pv
from vm_lab.config import Config, ConfigError


@pytest.fixture(autouse=True)
def no_real_trash(monkeypatch: pytest.MonkeyPatch):
    """Keep test cleanup inside tmp_path instead of the desktop trash."""
    def _clean(paths):
        items = [paths] if isinstance(paths, Path) else list(paths)
        for p in items:
            if p.is_dir() and not p.is_symlink():
                shutil.rmtree(p)
            elif p.exists() or p.is_symlink():
                p.unlink()
    monkeypatch.setattr(lv, "trash", _clean)
    monkeypatch.setattr(pv, "trash", _clean)


def test_seed_file_generators(cfg: Config):
    p = cfg.profiles["fedora-cloud"]
    cloud = pv._cloud_init_files("demo", p, ssh_key="ssh-ed25519 AAAA", mac="52:54:00:aa:bb:cc")
    assert "hostname: demo" in cloud["user-data"]
    assert "ssh-ed25519 AAAA" in cloud["user-data"]
    assert "instance-id: demo" in cloud["meta-data"]
    dhcp = yaml.safe_load(cloud["network-config"])
    assert dhcp["ethernets"]["primary"]["dhcp4"] is True
    assert dhcp["ethernets"]["primary"]["match"]["macaddress"] == "52:54:00:aa:bb:cc"
    static = cfg.profiles["fedora-cloud"].merged()
    static.static_ip = "192.168.122.50/24"
    static.gateway = "192.168.122.1"
    static.dns = ["1.1.1.1"]
    files = pv._cloud_init_files("demo", static, mac="52:54:00:aa:bb:cc")
    parsed = yaml.safe_load(files["user-data"])
    assert parsed["hostname"] == "demo"
    net = yaml.safe_load(files["network-config"])
    assert net["ethernets"]["primary"]["addresses"] == ["192.168.122.50/24"]
    assert net["ethernets"]["primary"]["routes"][0]["via"] == "192.168.122.1"
    assert net["ethernets"]["primary"]["match"]["macaddress"] == "52:54:00:aa:bb:cc"
    ks = pv._kickstart_files("demo", cfg.profiles["fedora-44"], liveimg=True)
    assert "liveimg --url=" in ks["ks.cfg"]
    assert "rootpw --plaintext" in ks["ks.cfg"]
    seed = pv._preseed_files("demo", cfg.profiles["mint-22.3"])
    assert "d-i passwd/username string labuser" in seed["preseed.cfg"]
    unattend = pv._autounattend_files("demo", cfg.profiles["win11"])
    assert "<unattend" in unattend["Autounattend.xml"]
    assert "<ComputerName>DEMO</ComputerName>" in unattend["Autounattend.xml"]


def test_build_seed_iso(cfg: Config):
    out = pv.build_seed_iso({"user-data": "#cloud-config\n", "meta-data": "instance-id: x\n"},
                            "cidata", cfg.generated_dir / "x" / "seed.iso")
    assert out.is_file() and out.stat().st_size > 0


def test_create_iso_profile(cfg: Config, fake_run):
    calls, responses = fake_run
    iso = cfg.os_dir / "linux" / "fedora" / "fedora-44-workstation-amd64.iso"
    iso.parent.mkdir(parents=True)
    iso.write_bytes(b"ISO")
    info = pv.create_vm(cfg, "fedora-44", name="f44", vcpu=4, ram="6G")
    assert info["name"] == "f44"
    assert info["disk_gib"] == 48
    disk = Path(info["disk"])
    assert disk.parent == cfg.images_dir
    joined = "\n".join(" ".join(c) for c in calls)
    assert "qemu-img create -f qcow2" in joined
    assert "--name f44 " in joined
    assert "--graphics spice,listen=127.0.0.1" in joined
    assert "--video virtio" in joined
    assert "target=shared" in joined
    assert "--cdrom" in joined


def test_create_unattended_attaches_seed_iso(cfg: Config, fake_run, monkeypatch):
    calls, _ = fake_run
    monkeypatch.setattr(pv, "make_seed_iso", lambda cfg, name, profile, ssh_key=None, mac=None: cfg.generated_dir / "seed.iso")
    iso = cfg.os_dir / "linux" / "fedora" / "fedora-44-workstation-amd64.iso"
    iso.parent.mkdir(parents=True)
    iso.write_bytes(b"ISO")
    pv.create_vm(cfg, "fedora-44", name="f44-auto", unattended=True)
    joined = "\n".join(" ".join(c) for c in calls)
    assert "--cdrom" in joined
    assert "seed.iso" in joined


def test_create_cloud_image_uses_cow_overlay(cfg: Config, fake_run):
    calls, _ = fake_run
    base = cfg.os_dir / "cloud" / "fedora-44-cloud-amd64.qcow2"
    base.parent.mkdir(parents=True)
    base.write_bytes(b"BASE")
    info = pv.create_vm(cfg, "fedora-cloud", name="cloud1", unattended=True)
    assert info["image"] == str(base)
    joined = "\n".join(" ".join(c) for c in calls)
    assert f"-b {base}" in joined
    assert "qemu-img create -f qcow2 -F qcow2" in joined
    assert f"qemu-img resize {info['disk']} 48G" in joined
    assert "cloud-init.iso" in joined
    assert pv.get_guest_user(cfg, "cloud1") == "fedora"


def test_create_adhoc_iso_without_named_profile(cfg: Config, fake_run):
    calls, _ = fake_run
    iso = cfg.os_dir / "linux" / "custom.iso"
    iso.parent.mkdir(parents=True)
    iso.write_bytes(b"ISO")
    info = pv.create_vm(cfg, "adhoc", iso="linux/custom.iso", name="adhoc",
                        vcpu=2, ram="4G", disk="32G")
    assert info["name"] == "adhoc" and info["disk_gib"] == 32
    assert info["vcpu"] == 2 and info["ram"] == 4096
    joined = "\n".join(" ".join(c) for c in calls)
    assert "qemu-img create -f qcow2" in joined and "32G" in joined
    assert "--cdrom" in joined and "custom.iso" in joined
    assert pv.read_metadata(cfg, "adhoc")["guest_user"] == "labuser"


def test_create_duplicate_requires_force(cfg: Config, fake_run, responses=None):
    calls, responses = fake_run
    responses["virsh --connect qemu:///test dominfo dup"] = subprocess.CompletedProcess([], 0, "Name: dup\n", "")
    iso = cfg.os_dir / "linux" / "fedora" / "fedora-44-workstation-amd64.iso"
    iso.parent.mkdir(parents=True)
    iso.write_bytes(b"ISO")
    with pytest.raises(ConfigError, match="already exists"):
        pv.create_vm(cfg, "fedora-44", name="dup")


def test_clone_creates_cow_overlay_and_defines(cfg: Config, fake_run):
    calls, _ = fake_run
    base = cfg.images_dir / "base.qcow2"
    base.write_bytes(b"BASE")
    result = pv.clone_vm(cfg, "base.qcow2", "peer", count=2)
    assert [r["name"] for r in result] == ["peer-01", "peer-02"]
    assert all(r["backing"] == str(base.resolve()) for r in result)
    joined = "\n".join(" ".join(c) for c in calls)
    assert joined.count("qemu-img create -f qcow2 -F qcow2") == 2
    assert "virsh --connect qemu:///test define" in joined
    assert "--import" in joined


def test_clone_cloud_image_inherits_bios_and_cloud_init(cfg: Config, fake_run):
    """Cloning a cloud image must not force UEFI and must seed a unique hostname."""
    calls, _ = fake_run
    base = cfg.os_dir / "cloud" / "fedora-44-cloud-amd64.qcow2"
    base.parent.mkdir(parents=True)
    base.write_bytes(b"BASE")
    result = pv.clone_vm(cfg, "fedora-44-cloud-amd64.qcow2", "cloud-clone")
    assert result[0]["name"] == "cloud-clone"
    joined = "\n".join(" ".join(c) for c in calls)
    assert "--boot uefi" not in joined
    assert "cloud-init.iso" in joined
    assert pv.get_guest_user(cfg, "cloud-clone") == "fedora"


def test_clone_ephemeral_uses_virsh_create(cfg: Config, fake_run):
    calls, _ = fake_run
    base = cfg.images_dir / "base.qcow2"
    base.write_bytes(b"BASE")
    result = pv.clone_vm(cfg, "base.qcow2", "eph", ephemeral=True)
    assert result[0]["ephemeral"] is True
    assert Path(result[0]["overlay"]).parent == cfg.ephemeral_dir
    assert any("virsh --connect qemu:///test create" in " ".join(c) for c in calls)


def test_tune_and_lifecycle(cfg: Config, fake_run):
    calls, responses = fake_run
    responses["virsh --connect qemu:///test dominfo vm1"] = subprocess.CompletedProcess([], 0, "Name: vm1\n", "")
    assert pv.tune_vm(cfg, "vm1", vcpu=6, ram="8G") == {
        "name": "vm1", "vcpu": 6, "ram_mib": 8192, "running": False
    }
    joined = "\n".join(" ".join(c) for c in calls)
    assert "setvcpus vm1 6 --config" in joined
    assert "setmaxmem vm1 8388608 --config" in joined
    assert "setmem vm1 8388608 --config" in joined
    assert pv.lifecycle(cfg, "start", "vm1") == "started"
    responses["virsh --connect qemu:///test domstate vm1"] = subprocess.CompletedProcess([], 0, "running\n", "")
    assert pv.lifecycle(cfg, "stop", "vm1") == "shutdown requested"


def test_snapshot_helpers(cfg: Config, fake_run):
    calls, responses = fake_run
    assert pv.snapshot_create(cfg, "vm1", "clean-base") == "clean-base"
    assert pv.snapshot_revert(cfg, "vm1", "clean-base") == "clean-base"
    responses["virsh --connect qemu:///test snapshot-list vm1 --name"] = subprocess.CompletedProcess(
        [], 0, "clean-base\nsnap-2\n", ""
    )
    assert pv.snapshots(cfg, "vm1") == ["clean-base", "snap-2"]
