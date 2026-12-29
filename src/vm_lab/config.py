"""JSONC configuration, path resolution and declarative OS profiles."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_PATH = Path("~/.config/vm-lab/config.jsonc")
DEFAULT_OS_DIR = Path("~/OS")
DEFAULT_IMAGES_DIR = Path("~/.local/share/vm-lab/images")
DEFAULT_SHARED_DIR = Path("~/.local/share/vm-lab/shared")
DEFAULT_ASSETS_DIR = Path("~/.local/share/vm-lab/assets")
DEFAULT_LIBVIRT_URI = "qemu:///system"

# Only real bootable artifacts and their verification metadata are mirrored into
# the gitignored asset inventory. Driver trees, docs and archives are ignored.
ARTIFACT_SUFFIXES = {".iso", ".qcow2", ".img"}
CHECKSUM_SUFFIXES = {".gpg", ".asc", ".sha256", ".sha512", ".md5"}
CHECKSUM_NAMES = {"sha256.txt", "sha512.txt", "md5.txt"}
ARCHIVE_RE = re.compile(r"^(?:ventoy|memtest|netboot)-.*\.(?:tar\.gz|zip)$", re.I)
SAFE_NAME = re.compile(r"[A-Za-z0-9._-]+")


def is_artifact(path: Path) -> bool:
    """Return True when a file under os_dir is an installable asset or checksum."""
    name = path.name
    if path.suffix.lower() in ARTIFACT_SUFFIXES:
        return True
    if path.suffix.lower() in CHECKSUM_SUFFIXES:
        return True
    if name.lower() in CHECKSUM_NAMES or name.upper().endswith("CHECKSUM"):
        return True
    return bool(ARCHIVE_RE.match(name))


class ConfigError(RuntimeError):
    """Raised when the configuration or a profile is invalid."""


def strip_jsonc(text: str) -> str:
    """Remove // and /* */ comments and trailing commas, respecting JSON strings."""
    out: list[str] = []
    i, n = 0, len(text)
    in_str = False
    escape = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            out.append(" ")
            continue
        out.append(ch)
        i += 1
    cleaned = "".join(out)
    # Strip trailing commas before } or ] (outside strings).
    cleaned = re.sub(r",\s*([}\]])", r"\1", cleaned)
    return cleaned


def load_jsonc(text: str) -> dict[str, Any]:
    """Parse JSONC text into a dictionary."""
    try:
        data = json.loads(strip_jsonc(text))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"invalid JSONC: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError("configuration root must be an object")
    return data


def example_config_text() -> str:
    """Return the bundled example configuration."""
    return (resources.files("vm_lab") / "data" / "config.example.jsonc").read_text(encoding="utf-8")


def parse_memory(value: str | int, *, unit: str = "MiB") -> int:
    """Parse '6G', '6144M', '6144' into an integer number of MiB.

    Bare integers are interpreted as MiB. A trailing 'G'/'GiB' means GiB;
    'M'/'MiB' means MiB; 'K'/'KiB' means KiB.
    """
    if isinstance(value, int):
        return value
    text = str(value).strip().lower().replace(" ", "")
    match = re.fullmatch(r"(\d+(?:\.\d+)?)(k|m|g|t|ki?b|mi?b|gi?b|ti?b)?", text)
    if not match:
        raise ConfigError(f"invalid memory size: {value!r}")
    number = float(match.group(1))
    suffix = match.group(2) or "m"
    factor = {"k": 1 / 1024, "m": 1, "g": 1024, "t": 1024 * 1024}.get(suffix[0], 1)
    return int(round(number * factor))


def parse_disk(value: str | int) -> int:
    """Parse '48G', '48', '49152M' into an integer number of GiB (bare int = GiB)."""
    if isinstance(value, int):
        gig = value
    else:
        mib = parse_memory(value)
        if mib % 1024:
            raise ConfigError(f"disk size must be a whole number of GiB: {value!r}")
        gig = mib // 1024
    if gig < 1:
        raise ConfigError(f"disk size must be >= 1 GiB: {value!r}")
    return gig


def expand_path(value: str | Path, *, base: Path | None = None) -> Path:
    """Expand ~ and resolve relative paths against an optional base."""
    p = Path(value).expanduser()
    if not p.is_absolute() and base is not None:
        p = base / p
    return p.resolve()


@dataclass
class Profile:
    name: str
    iso: str | None = None
    image: str | None = None
    os_variant: str = "generic"
    vcpu: int = 4
    ram: int = 6144
    disk: int = 48
    uefi: bool = True
    tpm: bool = False
    secure_boot: bool = False
    video: str = "virtio"
    unattended: str | None = None
    extra_isos: list[str] = field(default_factory=list)
    guest_user: str = "labuser"
    guest_password: str = "labpass"
    graphics: str = "spice"
    network: str = "default"
    kernel_args: str = ""
    liveimg: bool = False
    static_ip: str | None = None
    gateway: str | None = None
    dns: list[str] = field(default_factory=list)
    ssh_keys: list[str] = field(default_factory=list)
    locale: str = "en_US.UTF-8"
    timezone: str = "UTC"
    packages: list[str] = field(default_factory=list)
    desktop: str | None = None

    @property
    def kind(self) -> str:
        return "image" if self.image else "iso"

    @property
    def unattended_mode(self) -> str | None:
        """Return the resolved provisioning mode, auto-detecting when omitted."""
        if isinstance(self.unattended, str) and self.unattended:
            return self.unattended
        if self.unattended is False:
            return None
        return detect_unattended(self)


    def merged(self, *, vcpu: int | None = None, ram: str | int | None = None) -> "Profile":
        copy = Profile(**{f: (list(v) if isinstance(v, list) else v) for f, v in vars(self).items()})
        if vcpu is not None:
            copy.vcpu = vcpu
        if ram is not None:
            copy.ram = parse_memory(ram)
        return copy


def detect_unattended(profile: Profile) -> str | None:
    """Infer an unattended provisioning mode from image/ISO and OS variant."""
    blob = " ".join(str(x or "").lower() for x in
                    (profile.image, profile.iso, profile.os_variant, profile.name))
    if "win" in blob:
        return "autounattend"
    if "cloud" in blob or profile.image:
        return "cloud-init"
    if "fedora" in blob or "rhel" in blob:
        return "kickstart"
    if "ubuntu" in blob and ("server" in blob or "live" in blob):
        return "autoinstall"
    if "ubuntu" in blob or "mint" in blob or "debian" in blob:
        return "preseed"
    return None


@dataclass
class Config:
    os_dir: Path
    images_dir: Path
    shared_dir: Path
    assets_dir: Path
    libvirt_uri: str
    defaults: dict[str, Any]
    profiles: dict[str, Profile]
    config_path: Path | None = None

    @property
    def iso_dir(self) -> Path:
        return self.assets_dir / "isos"

    @property
    def generated_dir(self) -> Path:
        return self.assets_dir / "generated"

    @property
    def ephemeral_dir(self) -> Path:
        return self.assets_dir / "ephemeral"

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, config_path: Path | None = None) -> "Config":
        home = Path.home()
        defaults = dict(data.get("defaults") or {})
        raw_profiles = data.get("profiles") or {}
        if not isinstance(raw_profiles, dict):
            raise ConfigError("'profiles' must be an object")

        def profile_from(name: str, spec: dict[str, Any]) -> Profile:
            merged: dict[str, Any] = {
                "vcpu": defaults.get("vcpu", 4),
                "ram": parse_memory(defaults.get("ram", "6G")),
                "disk": parse_disk(defaults.get("disk", "48G")),
                "guest_user": defaults.get("guest_user", "labuser"),
                "guest_password": defaults.get("guest_password", "labpass"),
                "graphics": defaults.get("graphics", "spice"),
                "network": defaults.get("network", "default"),
                "locale": defaults.get("locale", "en_US.UTF-8"),
                "timezone": defaults.get("timezone", "UTC"),
                "ssh_keys": list(defaults.get("ssh_keys") or []),
                "packages": list(defaults.get("packages") or []),
                "desktop": defaults.get("desktop"),
            }
            for key in (
                "iso", "image", "os_variant", "uefi", "tpm", "secure_boot", "video",
                "unattended", "extra_isos", "guest_user", "guest_password",
                "graphics", "network", "kernel_args", "liveimg", "static_ip", "gateway", "dns",
                "ssh_keys", "locale", "timezone", "packages", "desktop",
            ):
                if key in spec:
                    merged[key] = spec[key]
            if isinstance(merged.get("ssh_keys"), str):
                merged["ssh_keys"] = [merged["ssh_keys"]]
            if isinstance(merged.get("packages"), str):
                merged["packages"] = [merged["packages"]]
            unattended = merged.get("unattended")
            if unattended is True:
                merged["unattended"] = detect_unattended(
                    Profile(name=name, iso=merged.get("iso"), image=merged.get("image"),
                            os_variant=str(merged.get("os_variant", "generic"))))
            elif unattended is False:
                merged["unattended"] = None
            for key in ("vcpu",):
                if key in spec:
                    merged[key] = int(spec[key])
            for key in ("ram",):
                if key in spec:
                    merged[key] = parse_memory(spec[key])
            for key in ("disk",):
                if key in spec:
                    merged[key] = parse_disk(spec[key])
            if not merged.get("iso") and not merged.get("image"):
                raise ConfigError(f"profile {name!r} requires 'iso' or 'image'")
            return Profile(name=name, **merged)

        profiles = {name: profile_from(name, spec) for name, spec in raw_profiles.items()
                    if isinstance(spec, dict)}
        return cls(
            os_dir=expand_path(data.get("os_dir", DEFAULT_OS_DIR), base=home),
            images_dir=expand_path(data.get("images_dir", DEFAULT_IMAGES_DIR), base=home),
            shared_dir=expand_path(data.get("shared_dir", DEFAULT_SHARED_DIR), base=home),
            assets_dir=expand_path(data.get("assets_dir", DEFAULT_ASSETS_DIR), base=home),
            libvirt_uri=str(data.get("libvirt_uri", DEFAULT_LIBVIRT_URI)),
            defaults=defaults,
            profiles=profiles,
            config_path=config_path,
        )

    @classmethod
    def load(cls, path: str | Path | None = None) -> "Config":
        cfg_path = expand_path(path or os.environ.get("VM_LAB_CONFIG") or DEFAULT_CONFIG_PATH)
        if cfg_path.is_file():
            data = load_jsonc(cfg_path.read_text(encoding="utf-8"))
            return cls.from_dict(data, config_path=cfg_path)
        return cls.from_dict(load_jsonc(example_config_text()))

    @classmethod
    def seed(cls, destination: str | Path | None = None, *, force: bool = False) -> Path:
        """Write config.jsonc from the bundled agnostic example."""
        dest = expand_path(destination or os.environ.get("VM_LAB_CONFIG") or DEFAULT_CONFIG_PATH)
        if dest.exists() and not force:
            return dest
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(example_config_text(), encoding="utf-8")
        return dest

    def resolve_asset(self, spec: str | Path) -> Path | None:
        """Resolve an asset spec against iso_dir, os_dir, or the filesystem."""
        p = Path(spec)
        if p.is_absolute():
            return p if p.is_file() else None
        candidates = [
            self.iso_dir / spec,
            self.iso_dir / p.name,
            self.os_dir / spec,
            self.os_dir / p.name,
        ]
        for cand in candidates:
            if cand.is_file():
                return cand
        # Fallback: search the normalized OS tree by basename.
        if self.os_dir.is_dir():
            matches = [p for p in self.os_dir.rglob(p.name) if p.is_file()]
            if len(matches) == 1:
                return matches[0]
        return None
