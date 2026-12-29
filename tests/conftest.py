"""Shared pytest fixtures: an isolated configuration and a fake virsh runner."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from vm_lab.config import Config, example_config_text, load_jsonc


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    os_dir = tmp_path / "OS"
    images = tmp_path / "VMs" / "images"
    shared = tmp_path / "VMs" / "shared"
    assets = tmp_path / "assets"
    for d in (os_dir, images, shared, assets):
        d.mkdir(parents=True)
    data = load_jsonc(example_config_text())
    config_path = tmp_path / "config.jsonc"
    config_path.write_text(example_config_text(), encoding="utf-8")
    return Config.from_dict({
        **data,
        "os_dir": str(os_dir),
        "images_dir": str(images),
        "shared_dir": str(shared),
        "assets_dir": str(assets),
        "libvirt_uri": "qemu:///test",
    }, config_path=config_path)


@pytest.fixture
def fake_run(monkeypatch: pytest.MonkeyPatch):
    """Record subprocess calls and return programmable responses."""
    calls: list[list[str]] = []
    responses: dict[str, subprocess.CompletedProcess[str]] = {}

    def _run(cmd: list[str], *, check: bool = True, capture: bool = False,
             env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        key = " ".join(cmd)
        for prefix, reply in responses.items():
            if key.startswith(prefix):
                if check and reply.returncode != 0:
                    from vm_lab.libvirt import CommandError
                    raise CommandError(cmd, reply.returncode, reply.stdout, reply.stderr)
                return reply
        # Safe defaults: no domains defined unless a test opts in.
        if "dominfo" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "domain not found")
        if "domstate" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "shut off\n", "")
        if "--print-xml" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "<domain type='kvm'><name>test</name></domain>", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    import vm_lab.libvirt as lv
    import vm_lab.provision as pv
    monkeypatch.setattr(lv, "run", _run)
    monkeypatch.setattr(pv, "run", _run)
    return calls, responses
