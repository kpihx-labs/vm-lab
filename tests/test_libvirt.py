from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

import vm_lab.libvirt as lv
from vm_lab.config import Config, ConfigError


def test_validate_name():
    assert lv.validate_name("win11-25h2_en.intl") == "win11-25h2_en.intl"
    with pytest.raises(ConfigError):
        lv.validate_name("bad name; rm -rf /")
    with pytest.raises(ConfigError):
        lv.validate_name("../escape")


def test_parse_dominfo():
    info = lv.parse_dominfo("Name:           demo\nMax memory:     6291456 KiB\nCPU(s):         4\n")
    assert info["Name"] == "demo"
    assert info["CPU(s)"] == "4"


def test_list_domains(cfg: Config, monkeypatch: pytest.MonkeyPatch):
    def fake_virsh(c: Config, *args: str, check: bool = True, capture: bool = True):
        responses = {
            "list --all --name": "win11\nfedora-cloud\n",
            "domstate": "running\n" if args[1] == "win11" else "shut off\n",
            "dominfo": "Max memory:     6291456 KiB\nCPU(s):         4\n",
            "domblklist": "Type   Device   Target   Source\n------ -------- -------- -------\nfile   disk     vda      /tmp/demo.qcow2\n",
            "domifaddr": " Name MAC Address Protocol Address\n------------------------------------------\n vnet0 ... ipv4 192.168.122.55/24\n",
        }
        key = " ".join(args)
        out = next((v for k, v in responses.items() if key.startswith(k)), "")
        return subprocess.CompletedProcess(["virsh", *args], 0, out, "")

    monkeypatch.setattr(lv, "virsh", fake_virsh)
    domains = lv.list_domains(cfg)
    assert [d.name for d in domains] == ["win11", "fedora-cloud"]
    assert domains[0].ip == "192.168.122.55"
    assert domains[0].vcpu == "4"
    assert domains[0].disk == "demo.qcow2"
    assert domains[1].ip == "-"


def test_trash_uses_trash_safe_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    seen: list[list[str]] = []
    monkeypatch.setattr(lv.shutil, "which", lambda name: "/usr/bin/trash-put" if name == "trash-put" else None)
    monkeypatch.setattr(lv, "run", lambda cmd, **kw: seen.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    sample = tmp_path / "junk.qcow2"
    sample.write_bytes(b"x")
    lv.trash([sample])
    assert seen == [["trash-put", str(sample)]]
    lv.trash([tmp_path / "missing.qcow2"])
    assert len(seen) == 1
