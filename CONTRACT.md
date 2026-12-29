# vm-lab contract (v1.1.0)

1. **Agnosticism.** The published package, example config, docs and tests contain no
   personal host paths, no machine-specific identifiers and no project-specific jargon.
   Every path is resolved from `~/.config/vm-lab/config.jsonc` or an explicit CLI flag
   (`--config`). Disk/shared defaults follow the XDG data home. The licensor name appears
   only in `pyproject.toml` authors and `LICENSE`.
2. **Trash-safe deletion.** File removal goes exclusively through
   `trash-put` / `trash` / `gio trash`. Never `/usr/bin/rm`.
3. **Non-destructive defaults.** `create`, `clone`, `tune`, `start`, `stop` and
   snapshot operations never touch another domain's disk. `create --force` and
   `clone` require an explicit name; base images used by `clone` and image-backed
   profiles are opened read-only through qcow2 backing files.
4. **Deterministic naming.** Domain and snapshot names match `[A-Za-z0-9._-]+`.
   Symlink names mirror the normalized `os_dir` basenames; collisions are
   disambiguated with the parent directory name.
5. **Idempotent seeding.** `vm-lab init` writes `config.jsonc` only when absent
   unless `--force` is given, and `link-isos` refreshes symlinks without deleting
   regular files unless `--force` is given.
6. **Hardware baseline.** Guests are defined with SPICE graphics, VirtIO disk and
   NIC, guest-agent channel, and 9p `shared_dir` mounted at `/mnt/shared` when the
   directory exists. UEFI/TPM are per-profile.
7. **Declarative zero-click provisioning.** Profiles declare cloud-init, autoinstall,
   kickstart, preseed or Autounattend settings (user, password, ssh_keys, locale,
   timezone, packages, desktop, static_ip/DHCP). Seeds are generated automatically from
   config unless `--no-unattended` is given.
8. **License.** BUSL-1.1 (`vm-lab 1.1.0`, Change Date 2030-12-29,
   Change License AGPL-3.0-only).
