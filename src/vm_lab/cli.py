"""Typer + Rich command-line interface for vm-lab."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from . import __version__
from .assets import link_isos, symlink_report, verify_checksums
from .config import SAFE_NAME, Config, ConfigError
from .libvirt import CommandError, domain_ip, ensure_libvirt_access, list_domains, virsh
from .provision import (
    clone_vm,
    create_vm,
    get_guest_user,
    lifecycle,
    snapshot_create,
    snapshot_revert,
    snapshots as list_snapshots,
    tune_vm,
)

app = typer.Typer(
    name="vm-lab",
    no_args_is_help=True,
    rich_markup_mode="rich",
    help="Agnostic KVM/libvirt lab CLI — declarative OS assets, unattended guests, CoW clones.",
)
rich_out = Console()
rich_err = Console(stderr=True)


_CONFIG_OVERRIDE: Path | None = None


def _cfg() -> Config:
    try:
        return Config.load(_CONFIG_OVERRIDE)
    except ConfigError as exc:
        rich_err.print(f"[red]error:[/red] {exc}")
        raise typer.Exit(1) from exc


def _guard(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except (ConfigError, CommandError, RuntimeError, OSError) as exc:
        rich_err.print(f"[red]error:[/red] {exc}")
        raise typer.Exit(1) from exc


@app.callback(invoke_without_command=True)
def _version_option(
    ctx: typer.Context,
    version: bool = typer.Option(False, "--version", "-V", help="Show version and exit.", is_eager=True),
    config: Path | None = typer.Option(None, "--config", "-c", help="Path to a declarative config.jsonc."),
) -> None:
    global _CONFIG_OVERRIDE
    _CONFIG_OVERRIDE = config
    if version:
        rich_out.print(f"vm-lab {__version__}")
        raise typer.Exit()
    if ctx.invoked_subcommand is None:
        rich_out.print(ctx.get_help())
        raise typer.Exit()


@app.command()
def init(
    force: bool = typer.Option(False, "--force", help="Overwrite an existing config.jsonc."),
    no_link: bool = typer.Option(False, "--no-link", help="Do not symlink OS assets."),
) -> None:
    """Seed ~/.config/vm-lab/config.jsonc and link gitignored OS assets."""
    cfg = _guard(Config.seed, force=force)
    rich_out.print(f"[green]seeded[/green] {cfg}")
    cfg = _cfg()
    for folder in (cfg.images_dir, cfg.shared_dir, cfg.generated_dir, cfg.ephemeral_dir):
        folder.mkdir(parents=True, exist_ok=True)
    ensure_libvirt_access(cfg, cfg.os_dir, cfg.images_dir, cfg.shared_dir, cfg.generated_dir)
    if not no_link:
        _do_link(cfg, force=force)


def _do_link(cfg: Config, *, force: bool) -> None:
    result = _guard(link_isos, cfg, force=force)
    kept = [k for k in result.kept if not k.startswith("pruned:")]
    pruned = [k for k in result.kept if k.startswith("pruned:")]
    rich_out.print(
        f"[green]link-isos[/green] {len(result.linked)} linked, "
        f"{len(kept)} kept, {len(pruned)} pruned "
        f"(os_dir={cfg.os_dir}, iso_dir={cfg.iso_dir})"
    )


@app.command("link-isos")
def link_isos_cmd(
    force: bool = typer.Option(False, "--force", help="Replace mismatched symlinks/files."),
) -> None:
    """Symlink gitignored assets/isos -> normalized OS asset tree."""
    _do_link(_cfg(), force=force)


@app.command()
def doctor() -> None:
    """Check KVM, libvirt, pools, ISO symlinks, tools and host RAM."""
    cfg = _cfg()
    table = Table(title="vm-lab doctor", show_header=True)
    table.add_column("Check", style="bold")
    table.add_column("Status")
    table.add_column("Detail")
    errors: list[str] = []
    warnings: list[str] = []

    def row(name: str, ok: bool | None, detail: str) -> None:
        mark = "[green]OK[/green]" if ok is True else ("[yellow]WARN[/yellow]" if ok is None else "[red]FAIL[/red]")
        table.add_row(name, mark, detail)
        if ok is False:
            errors.append(f"{name}: {detail}")
        elif ok is None:
            warnings.append(f"{name}: {detail}")

    kvm = Path("/dev/kvm").exists()
    row("KVM", kvm, "/dev/kvm" if kvm else "no hardware acceleration (/dev/kvm missing)")
    for tool in ("virsh", "virt-install", "qemu-img", "trash-put"):
        row(f"tool:{tool}", bool(shutil.which(tool)), shutil.which(tool) or "not found")
    if not (shutil.which("xorriso") or shutil.which("genisoimage")):
        warnings.append("no ISO builder: unattended seed ISOs unavailable")

    conn = virsh(cfg, "list", "--all", check=False)
    row("libvirt", conn.returncode == 0,
        f"{cfg.libvirt_uri}" if conn.returncode == 0 else conn.stderr.strip())
    if conn.returncode == 0:
        pools = virsh(cfg, "pool-list", "--name", check=False)
        names = [ln.strip() for ln in pools.stdout.splitlines() if ln.strip()] if pools.returncode == 0 else []
        row("pools", bool(names), ", ".join(names) or "none")
        dom_res = virsh(cfg, "list", "--all", "--name", check=False)
        domains = [ln.strip() for ln in dom_res.stdout.splitlines()
                   if ln.strip() and SAFE_NAME.fullmatch(ln.strip())]
        row("domains", True, f"{len(domains)} defined")

    row("os_dir", cfg.os_dir.is_dir(), str(cfg.os_dir))
    row("images_dir", cfg.images_dir.is_dir(), str(cfg.images_dir))
    row("shared_dir", cfg.shared_dir.is_dir(), str(cfg.shared_dir))
    report = symlink_report(cfg)
    row("ISO symlinks", not report.broken,
        f"{len(report.ok)} ok, {len(report.broken)} broken, {len(report.absent)} not linked")
    if report.broken:
        warnings.append("broken symlinks: " + ", ".join(report.broken))
    if report.absent:
        warnings.append(f"{len(report.absent)} OS assets not linked (run `vm-lab link-isos`)")
    ok, msg, _ = verify_checksums(cfg)
    row("checksums", None if not ok else True, msg)

    meminfo = Path("/proc/meminfo")
    ram_gib = "unknown"
    if meminfo.is_file():
        for line in meminfo.read_text().splitlines():
            if line.startswith("MemTotal:"):
                ram_gib = f"{int(line.split()[1]) / (1024 * 1024):.1f} GiB"
                break
    row("host RAM", True, ram_gib)
    rich_out.print(table)
    for w in warnings:
        rich_out.print(f"[yellow]warning[/yellow] {w}")
    for e in errors:
        rich_err.print(f"[red]error[/red] {e}")
    if errors:
        raise typer.Exit(1)
    rich_out.print("[green]doctor: PASS[/green]")


@app.command("list")
def list_cmd() -> None:
    """Show libvirt domains with state, vCPU, RAM, disk and IP."""
    cfg = _cfg()
    rows = _guard(list_domains, cfg)
    table = Table(title="libvirt domains", show_header=True)
    for col in ("Name", "State", "vCPU", "RAM", "Disk", "IP"):
        table.add_column(col)
    for d in rows:
        table.add_row(d.name, d.state, d.vcpu, d.ram_mib, d.disk, d.ip)
    rich_out.print(table)


@app.command()
def create(
    profile: str = typer.Argument(..., help="Profile name from config.jsonc (or a name for an ad-hoc --iso/--image guest)."),
    name: str | None = typer.Option(None, "--name", help="Instance/domain name (default: profile)."),
    vcpu: int | None = typer.Option(None, "--vcpu", help="Number of vCPUs."),
    ram: str | None = typer.Option(None, "--ram", help="RAM, e.g. 6G or 6144."),
    disk: str | None = typer.Option(None, "--disk", help="Disk size, e.g. 48G."),
    unattended: bool | None = typer.Option(None, "--unattended/--no-unattended",
                                           help="Enable/disable unattended seed (default: from profile)."),
    iso: str | None = typer.Option(None, "--iso", help="Override boot ISO path or symlink name."),
    image: str | None = typer.Option(None, "--image", help="Override base qcow2 image."),
    start: bool = typer.Option(False, "--start", help="Start the guest immediately."),
    force: bool = typer.Option(False, "--force", help="Replace an existing domain and disk."),
    ssh_key: str | None = typer.Option(None, "--ssh-key", help="Public key for cloud-init."),
) -> None:
    """Define a guest from a declarative profile or ad-hoc ISO/qcow2."""
    cfg = _cfg()
    info = _guard(create_vm, cfg, profile, name=name, vcpu=vcpu, ram=ram, disk=disk,
                  unattended=unattended, iso=iso, image=image, start=start,
                  force=force, ssh_key=ssh_key)
    rich_out.print(f"[green]created[/green] {info['name']} ({info['vcpu']} vCPU, "
                  f"{info['ram']} MiB, {info['disk_gib']} GiB) -> {info['disk']}")
    if info["seed"]:
        rich_out.print(f"  seed: {info['seed']}")


@app.command()
def clone(
    base: str = typer.Argument(..., help="Base VM name or qcow2 image path/name."),
    name: str = typer.Argument(..., help="Name for the new guest (prefix when --count > 1)."),
    count: int = typer.Option(1, "--count", min=1, max=32, help="Number of CoW clones."),
    ephemeral: bool = typer.Option(False, "--ephemeral", help="Transient domain; overlay in ephemeral/."),
    vcpu: int | None = typer.Option(None, "--vcpu", help="vCPUs per clone."),
    ram: str | None = typer.Option(None, "--ram", help="RAM per clone, e.g. 6G."),
    ssh_key: str | None = typer.Option(None, "--ssh-key", help="Public key for cloud-init."),
) -> None:
    """Spawn instant CoW qcow2 overlay guests from a VM or base image."""
    cfg = _cfg()
    created = _guard(clone_vm, cfg, base, name, count=count, ephemeral=ephemeral,
                     vcpu=vcpu, ram=ram, ssh_key=ssh_key)
    for entry in created:
        kind = "transient" if entry["ephemeral"] else "persistent"
        rich_out.print(f"[green]cloned[/green] {entry['name']} ({kind}) -> "
                      f"{entry['overlay']} [dim]backing: {entry['backing']}[/dim]")


@app.command()
def tune(
    vm: str = typer.Argument(..., help="Domain name."),
    vcpu: int | None = typer.Option(None, "--vcpu", help="New vCPU count."),
    ram: str | None = typer.Option(None, "--ram", help="New RAM, e.g. 6G."),
) -> None:
    """Adjust a domain's vCPU count and/or RAM."""
    cfg = _cfg()
    if vcpu is None and ram is None:
        raise typer.BadParameter("provide --vcpu and/or --ram")
    info = _guard(tune_vm, cfg, vm, vcpu=vcpu, ram=ram)
    rich_out.print(f"[green]tuned[/green] {info['name']}: "
                  f"vcpu={info['vcpu'] or '-'}, ram={info['ram_mib'] or '-'} MiB")


@app.command()
def start(vm: str) -> None:
    """Start a domain."""
    rich_out.print(f"{vm}: {_guard(lifecycle, _cfg(), 'start', vm)}")


@app.command()
def stop(vm: str, force: bool = typer.Option(False, "--force", help="Destroy instead of ACPI shutdown.")) -> None:
    """Shut down a domain (ACPI by default)."""
    action = "destroy" if force else "stop"
    rich_out.print(f"{vm}: {_guard(lifecycle, _cfg(), action, vm)}")


@app.command()
def reboot(vm: str) -> None:
    """Reboot a domain."""
    rich_out.print(f"{vm}: {_guard(lifecycle, _cfg(), 'reboot', vm)}")


@app.command()
def destroy(vm: str) -> None:
    """Force-power-off a domain."""
    rich_out.print(f"{vm}: {_guard(lifecycle, _cfg(), 'destroy', vm)}")


@app.command()
def viewer(vm: str) -> None:
    """Open virt-viewer (SPICE) for a domain."""
    cfg = _cfg()
    if not shutil.which("virt-viewer"):
        rich_err.print("[red]error:[/red] virt-viewer not found")
        raise typer.Exit(1)
    proc = subprocess.run(["virt-viewer", "--connect", cfg.libvirt_uri, vm])
    raise typer.Exit(proc.returncode)


@app.command()
def console(vm: str) -> None:
    """Attach to the serial console of a domain."""
    cfg = _cfg()
    virsh(cfg, "console", vm)


@app.command()
def ssh(
    vm: str,
    user: str | None = typer.Option(None, "--user", help="SSH user (default: cloud-init profile user)."),
    key: Path | None = typer.Option(None, "-i", "--key", help="SSH private key."),
    port: int = typer.Option(22, "--port", help="SSH port."),
) -> None:
    """SSH into a running domain using its libvirt DHCP address."""
    cfg = _cfg()
    ip = _guard(domain_ip, cfg, vm)
    if ip == "-":
        rich_err.print(f"[red]error:[/red] no IPv4 address for {vm}; is it running?")
        raise typer.Exit(1)
    target = user or _guard(get_guest_user, cfg, vm)
    cmd = ["ssh", "-o", "StrictHostKeyChecking=accept-new"]
    if key:
        cmd += ["-i", str(key)]
    cmd += ["-p", str(port), f"{target}@{ip}"]
    proc = subprocess.run(cmd)
    raise typer.Exit(proc.returncode)


@app.command()
def snapshot(
    vm: str,
    name: str | None = typer.Argument(None, help="Snapshot name (default: generated)."),
    live: bool = typer.Option(False, "--live", help="Allow live snapshot of a running domain."),
) -> None:
    """Create a domain snapshot."""
    snap = _guard(snapshot_create, _cfg(), vm, name, live=live)
    rich_out.print(f"[green]snapshot[/green] {vm}: {snap}")


@app.command()
def revert(
    vm: str,
    name: str | None = typer.Argument(None, help="Snapshot name (default: current)."),
) -> None:
    """Revert a domain to a snapshot."""
    target = _guard(snapshot_revert, _cfg(), vm, name)
    rich_out.print(f"[green]reverted[/green] {vm}: {target}")


@app.command()
def snapshots(vm: str) -> None:
    """List snapshots of a domain."""
    names = _guard(list_snapshots, _cfg(), vm)
    if not names:
        rich_out.print(f"{vm}: no snapshots")
        return
    for n in names:
        rich_out.print(n)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
