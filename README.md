# vm-lab

Agnostic, declarative KVM/libvirt lab CLI built with **Typer** and **Rich**.

- **Zero hard-coded host paths.** Everything comes from `~/.config/vm-lab/config.jsonc`
  (JSONC, seeded from [`config.example.jsonc`](config.example.jsonc)).
- **Extensible OS profiles.** Shipped defaults cover Windows 11, Ubuntu 26.04/26.10,
  Fedora 44 Workstation, Linux Mint 22.3 and Fedora Cloud; add any custom ISO or qcow2
  profile in your config or pass `--iso` / `--image` directly.
- **Instant CoW clones.** `vm-lab clone` creates qcow2 overlays backed by an existing
  VM disk or cloud image so many guests share one immutable base.
- **Unattended installs.** Cloud-init (NoCloud), Kickstart, preseed and Windows
  Autounattend seed ISOs are generated on demand.
- **Trash-safe deletion.** Files are removed only via `trash-put`/`trash`/`gio trash`.

## Install

```bash
uv tool install --editable .
vm-lab init          # seeds config.jsonc, creates dirs, symlinks OS assets
vm-lab doctor        # checks KVM, libvirt, pools, ISO symlinks, host RAM
```

## Configuration

`~/.config/vm-lab/config.jsonc` defines `os_dir`, `images_dir`, `shared_dir`,
`libvirt_uri`, `assets_dir`, `defaults` and `profiles`. Environment overrides:
`VM_LAB_CONFIG` (config path), `LIBVIRT_URI` is taken from the config.

Add a custom profile by editing your local config:

```jsonc
{
  "profiles": {
    "my-distro": {
      "iso": "linux/custom/my-distro.iso",
      "os_variant": "generic",
      "uefi": true
    },
    "my-cloud": {
      "image": "cloud/my-cloud.qcow2",
      "unattended": "cloud-init",
      "guest_user": "clouduser"
    }
  }
}
```

`vm-lab link-isos` walks `os_dir` and symlinks all ISOs, qcow2 images and checksum
files into the gitignored `assets_dir/isos` inventory. Add `sha256.txt` there to have
`vm-lab doctor` verify downloaded artifacts.

## Command surface

| Command | Purpose |
| --- | --- |
| `vm-lab init [--force] [--no-link]` | Seed config, create dirs, link OS assets |
| `vm-lab link-isos [--force]` | Refresh gitignored ISO/image symlinks |
| `vm-lab doctor` | Health checks (KVM, libvirt, pools, symlinks, RAM, checksums) |
| `vm-lab list` | Rich table: name, state, vCPU, RAM, disk, IP |
| `vm-lab create <profile> [--name N] [--vcpu N] [--ram 6G] [--disk 48G] [--unattended] [--iso/--image PATH] [--start]` | Define a guest |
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

[BUSL-1.1](LICENSE) — `vm-lab 1.0.0`, Change Date 2030-12-29,
Change License AGPL-3.0-only.
