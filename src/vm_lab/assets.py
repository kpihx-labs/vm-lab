"""Asset discovery, ISO symlinking and checksum verification."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from .config import Config, is_artifact
from .libvirt import ensure_libvirt_access


@dataclass
class LinkResult:
    linked: list[str]
    kept: list[str]
    missing: list[str]


@dataclass
class SymlinkReport:
    ok: list[str]
    broken: list[str]
    absent: list[str]


def discover_assets(os_dir: Path) -> dict[str, Path]:
    """Walk os_dir and map unique link names to normalized OS asset files.

    Asset names are the file basenames from the normalized tree. Collisions are
    disambiguated by prefixing the immediate parent directory name.
    """
    found: dict[str, Path] = {}
    if not os_dir.is_dir():
        return found
    candidates: list[Path] = []
    for path in sorted(os_dir.rglob("*")):
        if not (path.is_file() and is_artifact(path)):
            continue
        rel = path.relative_to(os_dir)
        # Bootable images can live anywhere in the tree; auxiliary files
        # (checksums, archives) are only mirrored near the top so extracted
        # payload trees never flood the inventory.
        shallow = len(rel.parts) <= 3
        if path.suffix.lower() in (".iso", ".qcow2") or shallow:
            candidates.append(path)
    for path in candidates:
        rel = path.relative_to(os_dir)
        name = path.name
        if name in found and found[name].resolve() != path.resolve():
            name = f"{rel.parent.name}__{name}"
        # Preserve first-wins determinism for genuine duplicates.
        found.setdefault(name, path)
    return found


def link_isos(cfg: Config, *, force: bool = False, os_dir: Path | None = None) -> LinkResult:
    """Symlink gitignored assets/isos -> normalized OS asset tree."""
    base = (os_dir or cfg.os_dir).resolve()
    inventory = discover_assets(base)
    iso_dir = cfg.iso_dir
    iso_dir.mkdir(parents=True, exist_ok=True)
    result = LinkResult(linked=[], kept=[], missing=[])

    # Remove stale symlinks that no longer exist in the OS tree (only symlinks).
    for existing in sorted(iso_dir.iterdir()):
        if existing.is_symlink() and existing.name not in inventory:
            existing.unlink()
            result.kept.append(f"pruned:{existing.name}")

    for name, src in sorted(inventory.items()):
        dst = iso_dir / name
        if dst.is_symlink():
            if dst.resolve() == src.resolve():
                result.kept.append(name)
                continue
            if dst.is_file() and not force:
                result.kept.append(name)
                continue
            dst.unlink()
        elif dst.exists():
            if not force:
                result.kept.append(name)
                continue
            from .libvirt import trash
            trash([dst])
        dst.symlink_to(Path(__import__("os").path.relpath(src, iso_dir)))
        result.linked.append(name)

    ensure_libvirt_access(cfg, base, iso_dir)
    return result


def symlink_report(cfg: Config) -> SymlinkReport:
    ok: list[str] = []
    broken: list[str] = []
    absent: list[str] = []
    iso_dir = cfg.iso_dir
    if not iso_dir.is_dir():
        return SymlinkReport([], [], [])
    for p in sorted(iso_dir.iterdir()):
        if p.is_symlink():
            (ok if p.is_file() else broken).append(p.name)
        elif p.is_file():
            ok.append(p.name)
    expected = set(discover_assets(cfg.os_dir))
    absent = sorted(expected - set(ok) - set(broken))
    return SymlinkReport(sorted(ok), sorted(broken), absent)


def verify_checksums(cfg: Config) -> tuple[bool, str, list[str]]:
    """Verify every present artifact listed in sha256.txt (ignoring absent optional files)."""
    sha = cfg.iso_dir / "sha256.txt"
    if not sha.is_file():
        return False, "sha256.txt not linked", []
    checked: list[str] = []
    bad: list[str] = []
    for line in sha.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.strip().split()
        if len(parts) < 2:
            continue
        expected, name = parts[0].lower(), parts[1]
        target = cfg.iso_dir / Path(name).name
        if not target.is_file() or target.is_symlink() and not target.resolve().is_file():
            continue
        h = hashlib.sha256()
        with target.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        (checked if h.hexdigest() == expected else bad).append(name)
    if bad:
        return False, f"checksum mismatch: {', '.join(bad)}", checked
    if not checked:
        return False, "no checksummed artifacts present", checked
    return True, f"{len(checked)}/{len(checked)} checksums OK", checked
