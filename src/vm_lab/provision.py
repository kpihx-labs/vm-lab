"""Guest provisioning: seed ISOs, declarative create, CoW clones, tuning and lifecycle."""

from __future__ import annotations

import shutil
from pathlib import Path

from .config import Config, ConfigError, Profile, parse_disk, parse_memory
from .libvirt import (
    CommandError,
    domain_disks,
    domain_exists,
    ensure_libvirt_access,
    is_running,
    run,
    trash,
    validate_name,
    virsh,
)

ISO_TOOLS = ("xorriso", "genisoimage", "mkisofs")


def _iso_builder() -> tuple[str, list[str]]:
    if shutil.which("xorriso"):
        return "xorriso", ["-as", "genisoimage"]
    for name in ("genisoimage", "mkisofs"):
        if shutil.which(name):
            return name, []
    raise ConfigError("no ISO builder found (install xorriso or genisoimage)")


def build_seed_iso(files: dict[str, str], label: str, output: Path) -> Path:
    """Create a small ISO containing the given files (used for cloud-init/ks/preseed/unattend)."""
    builder, prefix = _iso_builder()
    staging = output.parent / f"{output.stem}.src"
    if staging.exists():
        trash([staging])
    staging.mkdir(parents=True)
    try:
        for name, content in files.items():
            if "/" in name or name in (".", ".."):
                raise ConfigError(f"unsafe seed filename: {name!r}")
            (staging / name).write_text(content, encoding="utf-8")
        output.parent.mkdir(parents=True, exist_ok=True)
        if output.exists():
            trash([output])
        run([builder, *prefix, "-J", "-r", "-V", label, "-o", str(output), str(staging)],
            check=True, capture=True)
    finally:
        trash([staging])
    return output


def _cloud_init_files(name: str, profile: Profile, ssh_key: str | None = None) -> dict[str, str]:
    user = profile.guest_user
    password = profile.guest_password
    authorized = ""
    if ssh_key:
        authorized = f"  ssh_authorized_keys:\n    - {ssh_key.strip()}\n"
    user_data = f"""#cloud-config
hostname: {name}
manage_etc_hosts: true
users:
  - name: {user}
    groups: [adm, sudo]
    shell: /bin/bash
    sudo: ALL=(ALL) NOPASSWD:ALL
    lock_passwd: false
    plain_text_passwd: {password}
{authorized}ssh_pwauth: true
chpasswd:
  expire: false
package_update: false
packages:
  - qemu-guest-agent
  - spice-vdagent
  - curl
  - git
runcmd:
  - systemctl enable --now qemu-guest-agent || true
  - systemctl enable --now spice-vdagent || true
final_message: "vm-lab cloud-init complete for {name}"
"""
    meta_data = f"instance-id: {name}\nlocal-hostname: {name}\n"
    return {"user-data": user_data, "meta-data": meta_data}


def _kickstart_files(name: str, profile: Profile, *, liveimg: bool) -> dict[str, str]:
    user = profile.guest_user
    password = profile.guest_password
    install_line = (
        "liveimg --url=file:///run/install/repo/LiveOS/squashfs.img"
        if liveimg else ""
    )
    ks = f"""#version=RHEL9
text
reboot
lang en_US.UTF-8
keyboard --vckeymap=us --xlayouts='us'
timezone UTC
network --bootproto=dhcp --hostname={name} --device=link --activate
firewall --enabled --service=ssh
selinux --permissive
firstboot --disable
rootpw --plaintext {password}
user --name={user} --password={password} --plaintext --groups=wheel
bootloader --location=mbr
zerombr
clearpart --all --initlabel
autopart --type=lvm
{install_line}
%packages
@^workstation-product-environment
@guest-desktop-agents
spice-vdagent
qemu-guest-agent
openssh-server
curl
git
%end
%post --erroronfail
systemctl enable qemu-guest-agent.service || true
systemctl enable spice-vdagentd.service || true
echo '{user} ALL=(ALL) NOPASSWD:ALL' >/etc/sudoers.d/{user}
chmod 440 /etc/sudoers.d/{user}
GUEST_HOME="$(getent passwd {user} | cut -d: -f6)"
install -d -o {user} -g {user} -m 700 "${{GUEST_HOME}}/.config"
echo yes >"${{GUEST_HOME}}/.config/gnome-initial-setup-done"
chown {user}:{user} "${{GUEST_HOME}}/.config/gnome-initial-setup-done"
mkdir -p /etc/gdm
cat >/etc/gdm/custom.conf <<'EOF'
[daemon]
AutomaticLoginEnable=True
AutomaticLogin={user}
EOF
mkdir -p /mnt/shared
cat >/etc/systemd/system/mnt-shared.mount <<'EOF'
[Unit]
Description=Host shared folder (9p)
After=network.target
[Mount]
What=shared
Where=/mnt/shared
Type=9p
Options=trans=virtio,version=9p2000.L,_netdev
[Install]
WantedBy=multi-user.target
EOF
systemctl enable mnt-shared.mount || true
%end
"""
    return {"ks.cfg": ks}


def _preseed_files(name: str, profile: Profile) -> dict[str, str]:
    user = profile.guest_user
    password = profile.guest_password
    seed = f"""d-i debian-installer/locale string en_US.UTF-8
d-i keyboard-configuration/xkb-keymap select us
d-i console-setup/ask_detect boolean false
d-i time/zone string UTC
d-i clock-setup/utc boolean true
d-i netcfg/choose_interface select auto
d-i netcfg/get_hostname string {name}
d-i netcfg/get_domain string local
d-i mirror/country string manual
d-i mirror/http/hostname string archive.ubuntu.com
d-i mirror/http/directory string /ubuntu
d-i mirror/http/proxy string
d-i partman-auto/method string regular
d-i partman-auto/choose_recipe select atomic
d-i partman-partitioning/confirm_write_new_label boolean true
d-i partman/choose_partition select finish
d-i partman/confirm boolean true
d-i partman/confirm_nooverwrite boolean true
d-i passwd/user-fullname string Lab User
d-i passwd/username string {user}
d-i passwd/user-password password {password}
d-i passwd/user-password-again password {password}
d-i user-setup/allow-password-weak boolean true
d-i user-setup/encrypt-home boolean false
d-i pkgsel/include string spice-vdagent qemu-guest-agent openssh-server curl git tmux vim
d-i pkgsel/update-policy select none
d-i pkgsel/upgrade select none
ubiquity ubiquity/summary note
ubiquity ubiquity/reboot boolean true
ubiquity ubiquity/success_command string \\
  in-target bash -c 'echo "{user} ALL=(ALL) NOPASSWD:ALL" >/etc/sudoers.d/{user}; chmod 440 /etc/sudoers.d/{user}'; \\
  in-target systemctl enable qemu-guest-agent.service || true; \\
  in-target mkdir -p /mnt/shared; \\
  in-target bash -c 'printf "%s\\n" "shared /mnt/shared 9p trans=virtio,version=9p2000.L,_netdev,rw 0 0" >> /etc/fstab'
"""
    return {"preseed.cfg": seed}


def _autounattend_files(name: str, profile: Profile) -> dict[str, str]:
    user = profile.guest_user
    password = profile.guest_password
    xml = f"""<?xml version="1.0" encoding="utf-8"?>
<unattend xmlns="urn:schemas-microsoft-com:unattend"
  xmlns:wcm="http://schemas.microsoft.com/WMIConfig/2002/State">
  <settings pass="windowsPE">
    <component name="Microsoft-Windows-International-Core-WinPE" processorArchitecture="amd64"
      publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <SetupUILanguage><UILanguage>en-US</UILanguage></SetupUILanguage>
      <InputLocale>0409:00000409</InputLocale>
      <SystemLocale>en-US</SystemLocale>
      <UILanguage>en-US</UILanguage>
      <UserLocale>en-US</UserLocale>
    </component>
    <component name="Microsoft-Windows-Setup" processorArchitecture="amd64"
      publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <DiskConfiguration>
        <Disk wcm:action="add">
          <CreatePartitions>
            <CreatePartition wcm:action="add"><Order>1</Order><Type>EFI</Type><Size>100</Size></CreatePartition>
            <CreatePartition wcm:action="add"><Order>2</Order><Type>MSR</Type><Size>16</Size></CreatePartition>
            <CreatePartition wcm:action="add"><Order>3</Order><Type>Primary</Type><Extend>true</Extend></CreatePartition>
          </CreatePartitions>
          <ModifyPartitions>
            <ModifyPartition wcm:action="add"><Order>1</Order><PartitionID>1</PartitionID><Label>System</Label><Format>FAT32</Format></ModifyPartition>
            <ModifyPartition wcm:action="add"><Order>2</Order><PartitionID>2</PartitionID></ModifyPartition>
            <ModifyPartition wcm:action="add"><Order>3</Order><PartitionID>3</PartitionID><Label>Windows</Label><Letter>C</Letter><Format>NTFS</Format></ModifyPartition>
          </ModifyPartitions>
          <DiskID>0</DiskID><WillWipeDisk>true</WillWipeDisk>
        </Disk>
      </DiskConfiguration>
      <ImageInstall><OSImage>
        <InstallFrom><MetaData wcm:action="add"><Key>/IMAGE/NAME</Key><Value>Windows 11 Pro</Value></MetaData></InstallFrom>
        <InstallTo><DiskID>0</DiskID><PartitionID>3</PartitionID></InstallTo>
      </OSImage></ImageInstall>
      <UserData><AcceptEula>true</AcceptEula><FullName>Lab User</FullName><Organization>Lab</Organization></UserData>
    </component>
    <component name="Microsoft-Windows-PnpCustomizationsWinPE" processorArchitecture="amd64"
      publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <DriverPaths>
        <PathAndCredentials wcm:action="add" wcm:keyValue="1"><Path>E:\\viostor\\w11\\amd64</Path></PathAndCredentials>
        <PathAndCredentials wcm:action="add" wcm:keyValue="2"><Path>E:\\NetKVM\\w11\\amd64</Path></PathAndCredentials>
        <PathAndCredentials wcm:action="add" wcm:keyValue="3"><Path>E:\\Balloon\\w11\\amd64</Path></PathAndCredentials>
        <PathAndCredentials wcm:action="add" wcm:keyValue="4"><Path>E:\\vioserial\\w11\\amd64</Path></PathAndCredentials>
      </DriverPaths>
    </component>
  </settings>
  <settings pass="specialize">
    <component name="Microsoft-Windows-Shell-Setup" processorArchitecture="amd64"
      publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <ComputerName>{name.upper()}</ComputerName><TimeZone>UTC</TimeZone>
    </component>
  </settings>
  <settings pass="oobeSystem">
    <component name="Microsoft-Windows-International-Core" processorArchitecture="amd64"
      publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <InputLocale>0409:00000409</InputLocale><SystemLocale>en-US</SystemLocale>
      <UILanguage>en-US</UILanguage><UserLocale>en-US</UserLocale>
    </component>
    <component name="Microsoft-Windows-Shell-Setup" processorArchitecture="amd64"
      publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <OOBE>
        <HideEULAPage>true</HideEULAPage><HideOEMRegistrationScreen>true</HideOEMRegistrationScreen>
        <HideOnlineAccountScreens>true</HideOnlineAccountScreens><HideWirelessSetupInOOBE>true</HideWirelessSetupInOOBE>
        <ProtectYourPC>3</ProtectYourPC><SkipMachineOOBE>true</SkipMachineOOBE><SkipUserOOBE>true</SkipUserOOBE>
      </OOBE>
      <UserAccounts><LocalAccounts><LocalAccount wcm:action="add">
        <Name>{user}</Name><DisplayName>Lab User</DisplayName><Group>Administrators</Group>
        <Password><Value>{password}</Value><PlainText>true</PlainText></Password>
      </LocalAccount></LocalAccounts></UserAccounts>
      <AutoLogon><Enabled>true</Enabled><Username>{user}</Username>
        <Password><Value>{password}</Value><PlainText>true</PlainText></Password><LogonCount>1</LogonCount>
      </AutoLogon>
      <FirstLogonCommands><SynchronousCommand wcm:action="add"><Order>1</Order>
        <Description>VirtIO guest tools</Description>
        <CommandLine>cmd /c if exist E:\\virtio-win-guest-tools.exe (E:\\virtio-win-guest-tools.exe /quiet /norestart) else if exist D:\\virtio-win-guest-tools.exe (D:\\virtio-win-guest-tools.exe /quiet /norestart)</CommandLine>
      </SynchronousCommand></FirstLogonCommands>
    </component>
  </settings>
</unattend>
"""
    return {"Autounattend.xml": xml}


def make_seed_iso(cfg: Config, name: str, profile: Profile, *, ssh_key: str | None = None) -> Path | None:
    """Build the unattended seed ISO appropriate for the profile."""
    kind = profile.unattended
    if not kind:
        return None
    folder = cfg.generated_dir / name
    if kind == "cloud-init":
        return build_seed_iso(_cloud_init_files(name, profile, ssh_key), "cidata", folder / "cloud-init.iso")
    if kind == "kickstart":
        liveimg = bool(profile.iso and "live" in profile.iso.lower())
        return build_seed_iso(_kickstart_files(name, profile, liveimg=liveimg), "KS", folder / "kickstart.iso")
    if kind == "preseed":
        return build_seed_iso(_preseed_files(name, profile), "PRESEED", folder / "preseed.iso")
    if kind == "autounattend":
        return build_seed_iso(_autounattend_files(name, profile), "OEMDRV", folder / "unattend.iso")
    raise ConfigError(f"unknown unattended mode: {kind!r}")


def _hardware_args(cfg: Config, profile: Profile, disk_path: Path,
                   *, existing_disk: bool = False, start: bool = False) -> list[str]:
    """Common SPICE + VirtIO + shared-folder hardware arguments for virt-install."""
    disk_spec = f"path={disk_path},format=qcow2,bus=virtio,cache=writeback,discard=unmap"
    if not existing_disk:
        # Caller already created the file; virt-install imports it as-is.
        pass
    args = [
        "virt-install", "--connect", cfg.libvirt_uri,
        "--vcpus", str(profile.vcpu),
        "--memory", str(profile.ram),
        "--cpu", "host-passthrough",
        "--disk", disk_spec,
        "--os-variant", profile.os_variant,
        "--network", f"network={profile.network},model=virtio",
        "--graphics", f"{profile.graphics},listen=127.0.0.1",
        "--channel", "spicevmc",
        "--channel", "unix,target.type=virtio,name=org.qemu.guest_agent.0",
        "--video", profile.video,
        "--noautoconsole",
        "--wait=0" if start else "--wait=-1",
    ]
    if profile.uefi:
        args += ["--boot", "uefi"]
    if profile.tpm:
        args += ["--tpm", "emulator,model=tpm-crb,version=2.0"]
    if profile.secure_boot:
        args += ["--features", "smm=on,enrolled-keys=on,secure-boot=on"]
    if cfg.shared_dir.is_dir():
        args += ["--filesystem", f"type=mount,accessmode=squash,source={cfg.shared_dir},target=shared"]
    return args


def _extra_iso_args(paths: list[Path]) -> list[str]:
    out: list[str] = []
    for p in paths:
        out += ["--disk", f"path={p},device=cdrom,bus=sata"]
    return out


def create_vm(cfg: Config, profile_name: str, *, name: str | None = None,
              vcpu: int | None = None, ram: str | int | None = None,
              disk: str | int | None = None, unattended: bool = False,
              iso: str | Path | None = None, image: str | Path | None = None,
              start: bool = False, force: bool = False, ssh_key: str | None = None) -> dict:
    """Define a guest from a declarative profile (or custom ISO/qcow2 override)."""
    if profile_name not in cfg.profiles:
        raise ConfigError(f"unknown profile {profile_name!r}; available: {', '.join(sorted(cfg.profiles))}")
    profile = cfg.profiles[profile_name].merged(vcpu=vcpu, ram=ram)
    if disk is not None:
        profile.disk = parse_disk(disk)
    vm_name = validate_name(name or profile_name)
    if domain_exists(cfg, vm_name):
        if not force:
            raise ConfigError(f"domain {vm_name!r} already exists (use --force to replace)")
        if is_running(cfg, vm_name):
            virsh(cfg, "destroy", vm_name)
        virsh(cfg, "undefine", vm_name, "--nvram", check=False)
        virsh(cfg, "undefine", vm_name, check=False)

    cfg.images_dir.mkdir(parents=True, exist_ok=True)
    cfg.shared_dir.mkdir(parents=True, exist_ok=True)
    disk_path = cfg.images_dir / f"{vm_name}.qcow2"
    if disk_path.exists():
        if not force:
            raise ConfigError(f"disk {disk_path} exists (use --force to replace)")
        trash([disk_path])

    iso_path: Path | None = None
    image_path: Path | None = None
    if iso is not None:
        iso_path = cfg.resolve_asset(str(iso))
        if not iso_path:
            raise ConfigError(f"ISO not found: {iso}")
        profile.iso, profile.image = str(iso), None
    elif image is not None:
        image_path = cfg.resolve_asset(str(image))
        if not image_path:
            raise ConfigError(f"image not found: {image}")
        profile.image, profile.iso = str(image), None
    elif profile.image:
        image_path = cfg.resolve_asset(profile.image)
        if not image_path:
            raise ConfigError(f"profile image not found: {profile.image}")
    elif profile.iso:
        iso_path = cfg.resolve_asset(profile.iso)
        if not iso_path:
            raise ConfigError(f"profile ISO not found: {profile.iso}; run `vm-lab link-isos`")

    seed: Path | None = None
    extra_isos: list[Path] = []
    try:
        if unattended and profile.unattended:
            seed = make_seed_iso(cfg, vm_name, profile, ssh_key=ssh_key)
        for item in profile.extra_isos:
            extra = cfg.resolve_asset(item)
            if extra:
                extra_isos.append(extra)

        attached: list[Path] = []
        if image_path:
            # Instant CoW overlay: base cloud/disk image remains pristine.
            run(["qemu-img", "create", "-f", "qcow2", "-F", "qcow2",
                 "-b", str(image_path), str(disk_path)], check=True, capture=True)
        else:
            run(["qemu-img", "create", "-f", "qcow2", str(disk_path), f"{profile.disk}G"],
                check=True, capture=True)

        cmd = _hardware_args(cfg, profile, disk_path, start=start)
        if profile.name == "win11" or profile.os_variant == "win11":
            cmd += ["--clock", "hypervclock_present=yes"]
        else:
            cmd += ["--console", "pty,target_type=serial"]

        if iso_path:
            if unattended and seed and profile.unattended in ("kickstart", "preseed"):
                # Boot kernel/initrd directly from the ISO so seed kernel args apply.
                cmd += ["--location", str(iso_path)]
                if profile.unattended == "kickstart":
                    args = f"inst.ks=hd:LABEL=KS:/ks.cfg quiet"
                else:
                    args = "auto=true priority=critical preseed/file=/cdrom/preseed.cfg"
                cmd += ["--extra-args", args]
                attached.append(iso_path)
            else:
                cmd += ["--cdrom", str(iso_path)]
                attached.append(iso_path)
        if seed:
            cmd += ["--disk", f"path={seed},device=cdrom,bus=sata"]
            attached.append(seed)
        cmd += _extra_iso_args(extra_isos)
        attached += extra_isos

        ensure_libvirt_access(cfg, cfg.os_dir, cfg.images_dir, cfg.shared_dir,
                              cfg.generated_dir, disk_path, *attached)
        res = run(cmd, check=False)
        if res.returncode != 0:
            raise CommandError(cmd, res.returncode, res.stdout, res.stderr)
    except Exception:
        if disk_path.exists():
            trash([disk_path])
        raise

    return {"name": vm_name, "profile": profile_name, "disk": str(disk_path),
            "vcpu": profile.vcpu, "ram": profile.ram, "disk_gib": profile.disk,
            "iso": str(iso_path) if iso_path else None,
            "image": str(image_path) if image_path else None,
            "seed": str(seed) if seed else None, "started": start}


def resolve_base_image(cfg: Config, base: str) -> Path:
    """Resolve a VM name, disk filename, or absolute/relative qcow2 path."""
    if domain_exists(cfg, base):
        disks = [d for d in domain_disks(cfg, base) if d.device == "disk"]
        if not disks:
            raise ConfigError(f"domain {base!r} has no disk")
        return Path(disks[0].source)
    found = cfg.resolve_asset(base)
    if found:
        return found
    in_images = cfg.images_dir / base
    if in_images.is_file():
        return in_images
    raise ConfigError(f"base image or VM not found: {base!r}")


def _define_from_xml(cfg: Config, vm_name: str, cmd: list[str], *, ephemeral: bool) -> None:
    """Generate libvirt XML with virt-install --print-xml, then define or create it."""
    xml = run([*cmd, "--print-xml", "--dry-run"], check=True, capture=True).stdout
    xml_path = cfg.generated_dir / f"{vm_name}.xml"
    xml_path.parent.mkdir(parents=True, exist_ok=True)
    xml_path.write_text(xml, encoding="utf-8")
    try:
        virsh(cfg, "create" if ephemeral else "define", str(xml_path))
    finally:
        xml_path.unlink(missing_ok=True)


def clone_vm(cfg: Config, base: str, name: str, *, count: int = 1,
             ephemeral: bool = False, vcpu: int | None = None,
             ram: str | int | None = None, ssh_key: str | None = None) -> list[dict]:
    """Spawn instant CoW qcow2 overlay guests backed by an existing VM or image."""
    if count < 1 or count > 32:
        raise ConfigError("--count must be between 1 and 32")
    base_image = resolve_base_image(cfg, base).resolve()
    if not base_image.is_file():
        raise ConfigError(f"base image missing: {base_image}")
    root = validate_name(name)
    ram_mib = parse_memory(ram) if ram is not None else 6144
    target_dir = cfg.ephemeral_dir if ephemeral else cfg.images_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    cfg.shared_dir.mkdir(parents=True, exist_ok=True)
    ensure_libvirt_access(cfg, base_image, target_dir, cfg.shared_dir)

    created: list[dict] = []
    try:
        for i in range(1, count + 1):
            vm_name = root if count == 1 else f"{root}-{i:02d}"
            overlay = target_dir / f"{vm_name}.qcow2"
            if domain_exists(cfg, vm_name):
                raise ConfigError(f"domain {vm_name!r} already exists")
            if overlay.exists():
                trash([overlay])
            run(["qemu-img", "create", "-f", "qcow2", "-F", "qcow2",
                 "-b", str(base_image), str(overlay)], check=True, capture=True)
            cmd = [
                "virt-install", "--connect", cfg.libvirt_uri,
                "--name", vm_name, "--import",
                "--vcpus", str(vcpu or 4), "--memory", str(ram_mib),
                "--cpu", "host-passthrough",
                "--disk", f"path={overlay},format=qcow2,bus=virtio,cache=writeback,discard=unmap",
                "--os-variant", "generic",
                "--network", f"network=default,model=virtio",
                "--graphics", "spice,listen=127.0.0.1",
                "--channel", "spicevmc",
                "--channel", "unix,target.type=virtio,name=org.qemu.guest_agent.0",
                "--video", "virtio",
                "--boot", "uefi",
                "--noautoconsole",
            ]
            if cfg.shared_dir.is_dir():
                cmd += ["--filesystem", f"type=mount,accessmode=squash,source={cfg.shared_dir},target=shared"]
            # Cloud images get a fresh seed so each clone gets its own hostname/IP.
            if "cloud" in base_image.name.lower():
                cloud_profile = Profile(name=vm_name, image=str(base_image),
                                        unattended="cloud-init", guest_user="fedora")
                seed = make_seed_iso(cfg, vm_name, cloud_profile, ssh_key=ssh_key)
                if seed:
                    cmd += ["--disk", f"path={seed},device=cdrom,bus=sata"]
                    ensure_libvirt_access(cfg, seed)
            _define_from_xml(cfg, vm_name, cmd, ephemeral=ephemeral)
            created.append({"name": vm_name, "overlay": str(overlay),
                            "backing": str(base_image), "ephemeral": ephemeral})
    except Exception:
        for entry in created:
            if is_running(cfg, entry["name"]):
                virsh(cfg, "destroy", entry["name"], check=False)
            virsh(cfg, "undefine", entry["name"], "--nvram", check=False)
            if Path(entry["overlay"]).exists():
                trash([Path(entry["overlay"])])
        raise
    return created


def tune_vm(cfg: Config, vm: str, *, vcpu: int | None = None,
            ram: str | int | None = None) -> dict:
    validate_name(vm)
    if not domain_exists(cfg, vm):
        raise ConfigError(f"domain {vm!r} does not exist")
    running = is_running(cfg, vm)
    ram_mib = parse_memory(ram) if ram is not None else None
    if vcpu is not None:
        if vcpu < 1 or vcpu > 128:
            raise ConfigError("--vcpu must be between 1 and 128")
        args = ["setvcpus", vm, str(vcpu), "--config"]
        virsh(cfg, *args)
        if running:
            virsh(cfg, "setvcpus", vm, str(vcpu), "--live", check=False)
    if ram_mib is not None:
        virsh(cfg, "setmaxmem", vm, str(ram_mib), "--config")
        virsh(cfg, "setmem", vm, str(ram_mib), "--config")
        if running:
            virsh(cfg, "setmem", vm, str(ram_mib), "--live", check=False)
    return {"name": vm, "vcpu": vcpu, "ram_mib": ram_mib, "running": running}


def lifecycle(cfg: Config, action: str, vm: str) -> str:
    validate_name(vm)
    if not domain_exists(cfg, vm):
        raise ConfigError(f"domain {vm!r} does not exist")
    if action == "start":
        if is_running(cfg, vm):
            return "already running"
        virsh(cfg, "start", vm)
        return "started"
    if action == "stop":
        if not is_running(cfg, vm):
            return "already shut off"
        virsh(cfg, "shutdown", vm)
        return "shutdown requested"
    if action == "reboot":
        virsh(cfg, "reboot", vm)
        return "reboot requested"
    if action == "destroy":
        virsh(cfg, "destroy", vm, check=False)
        return "destroyed"
    raise ConfigError(f"unknown action: {action}")


def snapshots(cfg: Config, vm: str) -> list[str]:
    validate_name(vm)
    res = virsh(cfg, "snapshot-list", vm, "--name", check=False)
    return [ln.strip() for ln in res.stdout.splitlines() if ln.strip()] if res.returncode == 0 else []


def snapshot_create(cfg: Config, vm: str, name: str | None = None, *, live: bool = False) -> str:
    import datetime as dt
    validate_name(vm)
    snap = validate_name(name or f"snap-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}")
    args = ["snapshot-create-as", "--domain", vm, "--name", snap,
            "--description", f"vm-lab snapshot of {vm}"]
    if live and is_running(cfg, vm):
        args.append("--live")
    virsh(cfg, *args)
    return snap


def snapshot_revert(cfg: Config, vm: str, name: str | None = None) -> str:
    validate_name(vm)
    target = validate_name(name) if name else "--current"
    virsh(cfg, "snapshot-revert", vm, target)
    return name or "current"
