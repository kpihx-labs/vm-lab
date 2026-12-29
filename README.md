# vm-lab

Agnostic, declarative KVM/libvirt lab CLI built with **Typer** and **Rich**.

- **Zero hard-coded host paths.** Everything comes from `~/.config/vm-lab/config.jsonc`
  (JSONC, seeded from [`config.example.jsonc`](config.example.jsonc)) or an explicit
  `--config <file.jsonc>` on any command. Guest disks, shared files and the local
  asset inventory default to XDG-friendly `~/.local/share/vm-lab/{assets,images,shared}`,
  so `~/.config/vm-lab/` holds strictly `config.jsonc`.
- **Zero-click declarative installs.** A profile's `unattended` mode (or auto-detection
  from its ISO/image) plus `guest_user`, `guest_password`, `ssh_keys`, `locale`,
  `timezone`, `packages`, `desktop`, and `static_ip`/DHCP fully drives unattended
  provisioning — no CLI flags required. Use `--no-unattended` to opt out.
  - `cloud-init` (NoCloud `user-data`, `meta-data`, `network-config`) for Ubuntu/Fedora/Debian Cloud
  - `autoinstall` (Subiquity `autoinstall.yaml` NoCloud seed + `autoinstall` kernel arg) for Ubuntu Server/Live
  - `kickstart` (`ks.cfg` OEMDRV seed) for Fedora/RHEL
  - `preseed` for Debian/Ubuntu/Mint desktop ISOs
  - `autounattend` (`Autounattend.xml` OEMDRV seed) for Windows 11
- **Extensible OS profiles.** Shipped defaults cover Windows 11, Ubuntu 26.04/26.10
  Server, Fedora 44/45 Workstation, Fedora 44/45 Cloud, Mint 22.3/27, Ubuntu Cloud
  and Debian Cloud; add any custom ISO or qcow2 profile in your config or pass
  `--iso` / `--image` directly.
- **Instant CoW clones.** `vm-lab clone` creates qcow2 overlays backed by an existing
  VM disk or cloud image so many guests share one immutable base.
- **Trash-safe deletion.** Files are removed only via `trash-put`/`trash`/`gio trash`.

## Install

```bash
uv tool install --editable .
vm-lab init          # seeds config.jsonc, creates dirs, symlinks OS assets
vm-lab doctor        # checks KVM, libvirt, pools, ISO symlinks, host RAM
```

## Configuration

`~/.config/vm-lab/config.jsonc` defines `os_dir`, `images_dir`, `shared_dir`,
`libvirt_uri`, `assets_dir`, `defaults` and `profiles`. Use `--config <file.jsonc>`
or `VM_LAB_CONFIG` to select another configuration file.

```jsonc
{
  "defaults": {
    "guest_user": "labuser",
    "guest_password": "labpass",
    "locale": "en_US.UTF-8",
    "timezone": "UTC",
    "ssh_keys": ["ssh-ed25519 AAAA... lab@host"],
    "packages": ["tmux", "vim"],
    "desktop": null
  },
  "profiles": {
    "my-cloud": {
      "image": "cloud/my-cloud.qcow2",
      "unattended": "cloud-init",
      "guest_user": "clouduser",
      "desktop": "gnome-desktop",
      "static_ip": "192.168.122.50/24",
      "gateway": "192.168.122.1",
      "dns": ["1.1.1.1"]
    },
    "my-server": {
      "iso": "linux/ubuntu/ubuntu-server-26.04-amd64.iso",
      "unattended": "autoinstall"
    }
  }
}
```

`vm-lab link-isos` walks `os_dir` and symlinks all ISOs, qcow2 images and checksum
files into the gitignored `~/.local/share/vm-lab/assets/isos` inventory (`assets_dir/isos`
by default). Add `sha256.txt` there to have `vm-lab doctor` verify downloaded artifacts.

## Command surface

| Command | Purpose |
| --- | --- |
| `vm-lab [--config FILE] ...` | Select a declarative config.jsonc |
| `vm-lab init [--force] [--no-link]` | Seed config, create dirs, link OS assets |
| `vm-lab link-isos [--force]` | Refresh gitignored ISO/image symlinks |
| `vm-lab doctor` | Health checks (KVM, libvirt, pools, symlinks, RAM, checksums) |
| `vm-lab list` | Rich table: name, state, vCPU, RAM, disk, IP |
| `vm-lab create <profile> [--name N] [--vcpu N] [--ram 6G] [--disk 48G] [--unattended/--no-unattended] [--iso/--image PATH] [--start]` | Define a guest |
| `vm-lab clone <base-vm-or-image> <new-name> [--count N] [--ephemeral]` | CoW overlay clones |
| `vm-lab tune <vm> [--vcpu N] [--ram 6G]` | Resize vCPU/RAM |
| `vm-lab start\|stop\|reboot\|destroy <vm>` | Lifecycle |
| `vm-lab viewer\|console\|ssh <vm>` | SPICE viewer / serial console / SSH |
| `vm-lab snapshot <vm> [name]` / `revert <vm> [name]` / `snapshots <vm>` | Snapshot management |

All guests get SPICE graphics, VirtIO disk and network,
and read-only 9p access to `shared_dir` at `/mnt/shared` (when the directory exists)
plus a QEMU guest-agent channel.

## Development

```bash
uv run pytest -q --timeout=30
```

## License

[BUSL-1.1](LICENSE) — `vm-lab 1.1.1`, Change Date 2030-12-29,
Change License AGPL-3.0-only.
