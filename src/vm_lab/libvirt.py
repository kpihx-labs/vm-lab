"""Safe subprocess helpers, libvirt domain introspection and trash-safe deletion."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .config import SAFE_NAME, Config, ConfigError

_TRASH_COMMANDS = ("trash-put", "trash", "gio trash")


class CommandError(RuntimeError):
    """A shell command failed."""

    def __init__(self, cmd: list[str], returncode: int, stdout: str, stderr: str):
        self.cmd = cmd
        self.returncode = returncode
        self.stdout = stdout or ""
        self.stderr = stderr or ""
        detail = self.stderr.strip() or self.stdout.strip()
        super().__init__(f"command failed ({returncode}): {' '.join(cmd)}" + (f"\n{detail}" if detail else ""))


def run(cmd: list[str], *, check: bool = True, capture: bool = False,
        env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run a command with text output; optionally raise CommandError."""
    proc = subprocess.run(cmd, text=True, capture_output=capture, env=env)
    if check and proc.returncode != 0:
        raise CommandError(cmd, proc.returncode, proc.stdout, proc.stderr)
    return proc


def virsh(cfg: Config, *args: str, check: bool = True, capture: bool = True) -> subprocess.CompletedProcess[str]:
    return run(["virsh", "--connect", cfg.libvirt_uri, *args], check=check, capture=capture)


def validate_name(name: str) -> str:
    if not SAFE_NAME.fullmatch(name):
        raise ConfigError(f"invalid name {name!r}: use [A-Za-z0-9._-]+")
    return name


def trash(paths: list[Path] | Path) -> None:
    """Move paths to the freedesktop trash. Never calls /usr/bin/rm."""
    items = [paths] if isinstance(paths, Path) else list(paths)
    targets = [str(p) for p in items if p.exists() or p.is_symlink()]
    if not targets:
        return
    if "trash-put" in _TRASH_COMMANDS and shutil.which("trash-put"):
        run(["trash-put", *targets], check=True, capture=True)
        return
    if shutil.which("trash"):
        run(["trash", *targets], check=True, capture=True)
        return
    if shutil.which("gio"):
        run(["gio", "trash", *targets], check=True, capture=True)
        return
    raise RuntimeError("no trash-safe removal tool found (trash-put / trash / gio)")


def ensure_libvirt_access(cfg: Config, *paths: Path) -> None:
    """Best-effort ACL grant so libvirt-qemu can traverse dirs and read images."""
    if not shutil.which("setfacl"):
        return
    res = run(["getent", "passwd", "libvirt-qemu"], check=False, capture=True)
    quser = res.stdout.split(":")[0] if res.returncode == 0 and res.stdout.strip() else None
    if not quser:
        return
    acl = f"u:{quser}"
    targets: set[Path] = set()
    for path in paths:
        cur = path.resolve() if path.exists() else path
        while True:
            targets.add(cur)
            if cur == cur.parent:
                break
            cur = cur.parent
    for p in sorted(targets):
        mode = "rwx" if p in (cfg.images_dir, cfg.shared_dir) else "--x"
        run(["setfacl", "-m", f"{acl}:{mode}", str(p)], check=False, capture=True)
        if p in (cfg.images_dir, cfg.shared_dir):
            run(["setfacl", "-d", "-m", f"{acl}:rwx", str(p)], check=False, capture=True)


def domain_exists(cfg: Config, name: str) -> bool:
    return virsh(cfg, "dominfo", validate_name(name), check=False).returncode == 0


def domain_state(cfg: Config, name: str) -> str:
    res = virsh(cfg, "domstate", validate_name(name), check=False)
    return res.stdout.strip() if res.returncode == 0 else "missing"


def is_running(cfg: Config, name: str) -> bool:
    return "running" in domain_state(cfg, name)


def parse_dominfo(text: str) -> dict[str, str]:
    info: dict[str, str] = {}
    for line in text.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            info[k.strip()] = v.strip()
    return info


@dataclass
class DomainInfo:
    name: str
    state: str
    vcpu: str = "-"
    ram_mib: str = "-"
    disk: str = "-"
    ip: str = "-"


@dataclass
class DiskInfo:
    target: str
    source: str
    device: str = "disk"
    bus: str = "virtio"


def domain_disks(cfg: Config, name: str) -> list[DiskInfo]:
    res = virsh(cfg, "domblklist", validate_name(name), "--details", check=False)
    if res.returncode != 0:
        return []
    disks: list[DiskInfo] = []
    for line in res.stdout.splitlines()[2:]:
        parts = line.split()
        # virsh domblklist --details: Type Device Target Source
        if len(parts) >= 4 and parts[0] == "file":
            disks.append(DiskInfo(target=parts[2], source=parts[3], device=parts[1]))
    return disks


def domain_ip(cfg: Config, name: str) -> str:
    res = virsh(cfg, "domifaddr", validate_name(name), check=False)
    if res.returncode != 0:
        return "-"
    ips = []
    for line in res.stdout.splitlines():
        m = re.search(r"\b(\d+\.\d+\.\d+\.\d+)/\d+\b", line)
        if m:
            ips.append(m.group(1))
    return ", ".join(sorted(set(ips))) if ips else "-"


def _memory_to_mib(value: str) -> str:
    """Convert virsh dominfo 'Max memory' (KiB) into a friendly MiB figure."""
    digits = re.match(r"\s*(\d+)", value or "")
    if not digits:
        return value.strip() or "-"
    mib = int(digits.group(1)) // 1024
    return f"{mib} MiB" if mib else f"{digits.group(1)} KiB"


def list_domains(cfg: Config) -> list[DomainInfo]:
    res = virsh(cfg, "list", "--all", "--name", check=False)
    if res.returncode != 0:
        raise CommandError(["virsh", "list", "--all", "--name"], res.returncode, res.stdout, res.stderr)
    out: list[DomainInfo] = []
    for line in res.stdout.splitlines():
        name = line.strip()
        if not name or not SAFE_NAME.fullmatch(name):
            continue
        state = domain_state(cfg, name)
        info = parse_dominfo(virsh(cfg, "dominfo", name, check=False).stdout)
        disks = [d for d in domain_disks(cfg, name) if d.device == "disk"]
        out.append(DomainInfo(
            name=name,
            state=state,
            vcpu=info.get("CPU(s)", "-"),
            ram_mib=_memory_to_mib(info.get("Max memory", "")),
            disk=", ".join(Path(d.source).name for d in disks) if disks else "-",
            ip=domain_ip(cfg, name) if "running" in state else "-",
        ))
    return out
