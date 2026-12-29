"""Guest provisioning: seed ISOs, declarative create, CoW clones, tuning and lifecycle."""

from __future__ import annotations

import ipaddress
import json
import secrets
import shutil
import subprocess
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


def random_mac() -> str:
    """Generate a locally administered virtio MAC address."""
    return "52:54:00:" + ":".join(f"{b:02x}" for b in secrets.token_bytes(3))


def _yaml_str(value: object) -> str:
    """Quote a scalar safely for YAML (JSON strings are valid YAML scalars)."""
    return json.dumps(str(value))


def hash_password(password: str) -> str:
    """Produce a SHA-512 crypt ($6$) hash for autoinstall/kickstart seeds."""
    salt = secrets.token_hex(8)[:16]
    proc = subprocess.run(["openssl", "passwd", "-6", "-salt", salt, "--", password],
                          text=True, capture_output=True)
    hashed = proc.stdout.strip()
    if proc.returncode != 0 or not hashed.startswith("$6$"):
        raise ConfigError("openssl is required to hash provisioning passwords")
    return hashed


def _ssh_keys(profile: Profile, ssh_key: str | None = None) -> list[str]:
    keys = [k.strip() for k in profile.ssh_keys if str(k).strip()]
    if ssh_key and ssh_key.strip():
        keys.append(ssh_key.strip())
    return keys


def _packages(profile: Profile, defaults: list[str] | None = None) -> list[str]:
    pkgs = list(defaults or []) + [str(p).strip() for p in profile.packages if str(p).strip()]
    if profile.desktop and str(profile.desktop).strip():
        pkgs.append(str(profile.desktop).strip())
    return list(dict.fromkeys(pkgs))


def _network_config(profile: Profile, mac: str | None = None) -> str:
    match_block = f'      macaddress: "{mac}"\n' if mac else '      name: "en*"\n'
    if profile.static_ip:
        routes = f"    routes:\n      - to: default\n        via: {profile.gateway}\n" if profile.gateway else ""
        nameservers = ""
        if profile.dns:
            addresses = "\n".join(f"        - {_yaml_str(ns)}" for ns in profile.dns)
            nameservers = f"    nameservers:\n      addresses:\n{addresses}\n"
        return (
            "version: 2\n"
            "renderer: NetworkManager\n"
            "ethernets:\n"
            "  primary:\n"
            "    match:\n"
            f"{match_block}"
            "    dhcp4: false\n"
            f"    addresses: [{_yaml_str(profile.static_ip)}]\n"
            f"{routes}{nameservers}"
        )
    # Explicit DHCP for the guest NIC so NetworkManager brings the link up
    # even when the cloud image ships no default connection profile.
    return (
        "version: 2\n"
        "renderer: NetworkManager\n"
        "ethernets:\n"
        "  primary:\n"
        "    match:\n"
        f"{match_block}"
        "    dhcp4: true\n"
        "    dhcp6: false\n"
    )


def _autoinstall_files(name: str, profile: Profile, ssh_key: str | None = None,
                       mac: str | None = None) -> dict[str, str]:
    """Subiquity autoinstall.yaml + NoCloud user-data/meta-data seed."""
    user = profile.guest_user
    password = profile.guest_password
    keys = _ssh_keys(profile, ssh_key)
    packages = _packages(profile, ["qemu-guest-agent", "spice-vdagent",
                                   "openssh-server", "curl", "git"])
    pkg_lines = "\n".join(f"    - {_yaml_str(p)}" for p in packages)
    key_lines = "\n".join(f"    - {_yaml_str(k)}" for k in keys)
    ssh_block = f"  authorized-keys:\n{key_lines}\n" if keys else ""
    network_yaml = "\n".join("  " + line for line in _network_config(profile, mac).splitlines())
    user_data = "\n".join([
        "#cloud-config",
        f"hostname: {name}",
        f"locale: {_yaml_str(profile.locale)}",
        f"timezone: {_yaml_str(profile.timezone)}",
        "runcmd:",
        "  - mkdir -p /mnt/shared",
        '  - grep -q " /mnt/shared " /etc/fstab || echo "shared /mnt/shared 9p trans=virtio,version=9p2000.L,_netdev,rw 0 0" >> /etc/fstab',
        "  - mount -a || true",
        "",
    ])
    autoinstall = f"""version: 1
locale: {_yaml_str(profile.locale)}
keyboard:
  layout: us
timezone: {_yaml_str(profile.timezone)}
network:
{network_yaml}
storage:
  layout:
    method: guided
    type: lvm
identity:
  realname: "Lab User"
  username: {_yaml_str(user)}
  hostname: {name}
  password: {_yaml_str(hash_password(password))}
ssh:
  allow-pw: true
{ssh_block}packages:
{pkg_lines}
late-commands:
  - 'curtin in-target --target=/target -- systemctl enable qemu-guest-agent.service || true'
  - 'curtin in-target --target=/target -- systemctl enable spice-vdagentd.service || true'
  - 'mkdir -p /target/mnt/shared'
  - 'echo "shared /mnt/shared 9p trans=virtio,version=9p2000.L,_netdev,rw 0 0" >> /target/etc/fstab'
user-data:
  hostname: {name}
  timezone: {_yaml_str(profile.timezone)}
"""
    meta_data = f"instance-id: {name}\nlocal-hostname: {name}\n"
    return {"autoinstall.yaml": autoinstall, "user-data": user_data, "meta-data": meta_data}


def _cloud_init_files(name: str, profile: Profile, ssh_key: str | None = None,
                      mac: str | None = None) -> dict[str, str]:
    user = profile.guest_user
    password = profile.guest_password
    keys = _ssh_keys(profile, ssh_key)
    authorized = ""
    if keys:
        items = "\n".join(f"      - {_yaml_str(k)}" for k in keys)
        authorized = f"    ssh_authorized_keys:\n{items}\n"
    packages = _packages(profile)
    packages_block = ""
    if packages:
        items = "\n".join(f"  - {_yaml_str(p)}" for p in packages)
        packages_block = f"packages:\n{items}\n"
    fallback_cmds = ""
    if profile.static_ip:
        if mac:
            fallback_cmds = (
                f'  - IFACE="$(grep -li "{mac}" /sys/class/net/*/address | cut -d/ -f5 | head -1)"; '
                f'ip -4 addr replace {profile.static_ip} dev "$IFACE" || true\n'
            )
        else:
            fallback_cmds = (
                f'  - IFACE="$(ls /sys/class/net | grep "^en" | head -1)"; '
                f'ip -4 addr replace {profile.static_ip} dev "$IFACE" || true\n'
            )
        if profile.gateway:
            fallback_cmds += f"  - ip route replace default via {profile.gateway} || true\n"
    user_data = f"""#cloud-config
hostname: {name}
manage_etc_hosts: true
locale: {_yaml_str(profile.locale)}
timezone: {_yaml_str(profile.timezone)}
users:
  - name: {_yaml_str(user)}
    groups: [adm, sudo]
    shell: /bin/bash
    sudo: ALL=(ALL) NOPASSWD:ALL
    lock_passwd: false
    plain_text_passwd: {_yaml_str(password)}
{authorized}ssh_pwauth: true
chpasswd:
  expire: false
package_update: false
{packages_block}runcmd:
  - systemctl enable --now NetworkManager || true
  - systemctl enable --now qemu-guest-agent || true
  - systemctl enable --now spice-vdagent || true
  - mkdir -p /mnt/shared
  - mount -t 9p -o trans=virtio,version=9p2000.L shared /mnt/shared || true
  - grep -q " /mnt/shared " /etc/fstab || echo "shared /mnt/shared 9p trans=virtio,version=9p2000.L,_netdev,rw 0 0" >> /etc/fstab
{fallback_cmds}final_message: "vm-lab cloud-init complete for {name}"
"""
    meta_data = f"instance-id: {name}\nlocal-hostname: {name}\n"
    return {"user-data": user_data, "meta-data": meta_data,
            "network-config": _network_config(profile, mac)}


def _kickstart_files(name: str, profile: Profile, *, liveimg: bool) -> dict[str, str]:
    user = profile.guest_user
    password = profile.guest_password
    install_line = (
        "liveimg --url=file:///run/install/repo/LiveOS/squashfs.img"
        if liveimg else ""
    )
    if profile.static_ip:
        net = ipaddress.IPv4Network(profile.static_ip, strict=False)
        ip = profile.static_ip.split("/")[0]
        dns = ",".join(profile.dns) if profile.dns else (profile.gateway or "1.1.1.1")
        network_line = (f"network --bootproto=static --ip={ip} --netmask={net.netmask} "
                        f"--gateway={profile.gateway or ip} --nameserver={dns} "
                        f"--hostname={name} --device=link --activate")
    else:
        network_line = f"network --bootproto=dhcp --hostname={name} --device=link --activate"
    packages = _packages(profile, ["@guest-desktop-agents", "spice-vdagent",
                                   "qemu-guest-agent", "openssh-server", "curl", "git"])
    if not profile.desktop:
        packages.insert(0, "@^workstation-product-environment")
    pkg_lines = "\n".join(packages)
    keys = _ssh_keys(profile)
    post = ""
    if keys:
        quoted = "\n".join(f'echo {_yaml_str(k)} >> "${{GUEST_HOME}}/.ssh/authorized_keys"' for k in keys)
        post = (f'install -d -o {user} -g {user} -m 700 "${{GUEST_HOME}}/.ssh"\n'
                f'{quoted}\n'
                f'chmod 600 "${{GUEST_HOME}}/.ssh/authorized_keys"\n'
                f'chown -R {user}:{user} "${{GUEST_HOME}}/.ssh"\n')
    ks = f"""#version=RHEL9
text
reboot
lang {profile.locale}
keyboard --vckeymap=us --xlayouts='us'
timezone {profile.timezone}
{network_line}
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
{pkg_lines}
%end
%post --erroronfail
systemctl enable qemu-guest-agent.service || true
systemctl enable spice-vdagentd.service || true
echo '{user} ALL=(ALL) NOPASSWD:ALL' >/etc/sudoers.d/{user}
chmod 440 /etc/sudoers.d/{user}
GUEST_HOME="$(getent passwd {user} | cut -d: -f6)"
{post}install -d -o {user} -g {user} -m 700 "${{GUEST_HOME}}/.config"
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
    netcfg = ""
    if profile.static_ip:
        net = ipaddress.IPv4Network(profile.static_ip, strict=False)
        ip = profile.static_ip.split("/")[0]
        dns = " ".join(profile.dns) if profile.dns else (profile.gateway or "1.1.1.1")
        netcfg = "\n".join([
            "d-i netcfg/disable_dhcp boolean true",
            f"d-i netcfg/get_ipaddress string {ip}",
            f"d-i netcfg/get_netmask string {net.netmask}",
            f"d-i netcfg/get_gateway string {profile.gateway or ip}",
            f"d-i netcfg/get_nameservers string {dns}",
            "d-i netcfg/confirm_static boolean true",
        ]) + "\n"
    pkgs = " ".join(_packages(profile, ["spice-vdagent", "qemu-guest-agent",
                                        "openssh-server", "curl", "git", "tmux", "vim"]))
    keys = _ssh_keys(profile)
    key_cmd = ""
    if keys:
        quoted = "; ".join(f'echo {_yaml_str(k)} >> /home/{user}/.ssh/authorized_keys' for k in keys)
        key_cmd = (f"in-target mkdir -p /home/{user}/.ssh; in-target chmod 700 /home/{user}/.ssh; "
                   f"{quoted}; in-target chmod 600 /home/{user}/.ssh/authorized_keys; "
                   f"in-target chown -R {user}:{user} /home/{user}/.ssh; ")
    seed = f"""d-i debian-installer/locale string {profile.locale}
d-i keyboard-configuration/xkb-keymap select us
d-i console-setup/ask_detect boolean false
d-i time/zone string {profile.timezone}
d-i clock-setup/utc boolean true
d-i netcfg/choose_interface select auto
{netcfg}d-i netcfg/get_hostname string {name}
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
d-i pkgsel/include string {pkgs}
d-i pkgsel/update-policy select none
d-i pkgsel/upgrade select none
ubiquity ubiquity/summary note
ubiquity ubiquity/reboot boolean true
ubiquity ubiquity/success_command string \\
  in-target bash -c 'echo "{user} ALL=(ALL) NOPASSWD:ALL" >/etc/sudoers.d/{user}; chmod 440 /etc/sudoers.d/{user}'; \\
  in-target systemctl enable qemu-guest-agent.service || true; \\
  {key_cmd}in-target mkdir -p /mnt/shared; \\
  in-target bash -c 'printf "%s\\n" "shared /mnt/shared 9p trans=virtio,version=9p2000.L,_netdev,rw 0 0" >> /etc/fstab'
"""
    return {"preseed.cfg": seed}


def _autounattend_files(name: str, profile: Profile, ssh_key: str | None = None) -> dict[str, str]:
    from xml.sax.saxutils import escape as xml_escape

    user = profile.guest_user
    password = profile.guest_password
    win_locale = profile.locale.split(".")[0].replace("_", "-")
    keys = _ssh_keys(profile, ssh_key)
    ssh_command = ""
    if keys:
        lines = " &amp; echo ".join(xml_escape(k) for k in keys)
        ssh_command = (f'<SynchronousCommand wcm:action="add"><Order>2</Order>'
                       f'<Description>Authorized SSH keys</Description>'
                       f'<CommandLine>cmd /c mkdir "%PROGRAMDATA%\\ssh" '
                       f'{lines} &gt;&gt; "%PROGRAMDATA%\\ssh\\administrators_authorized_keys"</CommandLine>'
                       f'</SynchronousCommand>')
    xml = f"""<?xml version="1.0" encoding="utf-8"?>
<unattend xmlns="urn:schemas-microsoft-com:unattend"
  xmlns:wcm="http://schemas.microsoft.com/WMIConfig/2002/State">
  <settings pass="windowsPE">
    <component name="Microsoft-Windows-International-Core-WinPE" processorArchitecture="amd64"
      publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <SetupUILanguage><UILanguage>{win_locale}</UILanguage></SetupUILanguage>
      <InputLocale>0409:00000409</InputLocale>
      <SystemLocale>{win_locale}</SystemLocale>
      <UILanguage>{win_locale}</UILanguage>
      <UserLocale>{win_locale}</UserLocale>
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
      <ComputerName>{name.upper()}</ComputerName><TimeZone>{profile.timezone}</TimeZone>
    </component>
  </settings>
  <settings pass="oobeSystem">
    <component name="Microsoft-Windows-International-Core" processorArchitecture="amd64"
      publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <InputLocale>0409:00000409</InputLocale><SystemLocale>{win_locale}</SystemLocale>
      <UILanguage>{win_locale}</UILanguage><UserLocale>{win_locale}</UserLocale>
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
      </SynchronousCommand>{ssh_command}</FirstLogonCommands>
    </component>
  </settings>
</unattend>
"""
    return {"Autounattend.xml": xml}


def make_seed_iso(cfg: Config, name: str, profile: Profile, *, ssh_key: str | None = None,
                  mac: str | None = None) -> Path | None:
    """Build the unattended seed ISO appropriate for the profile."""
    kind = profile.unattended_mode
    if not kind:
        return None
    folder = cfg.generated_dir / name
    if kind == "cloud-init":
        return build_seed_iso(_cloud_init_files(name, profile, ssh_key, mac),
                              "cidata", folder / "cloud-init.iso")
    if kind == "autoinstall":
        return build_seed_iso(_autoinstall_files(name, profile, ssh_key, mac),
                              "CIDATA", folder / "autoinstall.iso")
    if kind == "kickstart":
        liveimg = profile.liveimg or bool(profile.iso and "live" in profile.iso.lower())
        return build_seed_iso(_kickstart_files(name, profile, liveimg=liveimg),
                              "OEMDRV", folder / "kickstart.iso")
    if kind == "preseed":
        return build_seed_iso(_preseed_files(name, profile), "OEMDRV", folder / "preseed.iso")
    if kind == "autounattend":
        return build_seed_iso(_autounattend_files(name, profile, ssh_key),
                              "OEMDRV", folder / "unattend.iso")
    raise ConfigError(f"unknown unattended mode: {kind!r}")


def _extract_autoinstall_boot(cfg: Config, name: str, iso: Path) -> Path | None:
    """Extract casper kernel/initrd from an Ubuntu installer ISO for --extra-args."""
    if not shutil.which("xorriso"):
        return None
    boot = cfg.generated_dir / name / "boot"
    boot.mkdir(parents=True, exist_ok=True)
    listing = run(["xorriso", "-indev", str(iso), "-find", "/"], check=False, capture=True).stdout
    kernel = next((p for p in ("/casper/vmlinuz", "/install/vmlinuz", "/boot/vmlinuz")
                   if p in listing), None)
    initrd = next((p for p in ("/casper/initrd", "/install/initrd.gz", "/boot/initrd.img")
                   if p in listing), None)
    if not kernel or not initrd:
        return None
    for src, dst in ((kernel, "vmlinuz"), (initrd, "initrd.img")):
        res = run(["xorriso", "-indev", str(iso), "-extract", src, "-target", "DIRECTORY",
                   "-outdir", str(boot)], check=False, capture=True)
        if res.returncode != 0 or not (boot / dst).is_file():
            return None
        extracted = boot / Path(src).name
        if extracted != boot / dst:
            extracted.replace(boot / dst)
    return boot


def _hardware_args(cfg: Config, profile: Profile, disk_path: Path,
                   *, vm_name: str, mac: str | None = None,
                   start: bool = False) -> list[str]:
    """Common SPICE + VirtIO + shared-folder hardware arguments for virt-install."""
    disk_spec = f"path={disk_path},format=qcow2,bus=virtio,cache=writeback,discard=unmap"
    args = [
        "virt-install", "--connect", cfg.libvirt_uri,
        "--name", vm_name,
        "--vcpus", str(profile.vcpu),
        "--memory", str(profile.ram),
        "--cpu", "host-passthrough",
        "--disk", disk_spec,
        "--os-variant", profile.os_variant,
        "--network", f"network={profile.network},model=virtio" + (f",mac={mac}" if mac else ""),
        "--graphics", f"{profile.graphics},listen=127.0.0.1",
        "--channel", "spicevmc",
        "--channel", "unix,target.type=virtio,name=org.qemu.guest_agent.0",
        "--video", profile.video,
        "--noautoconsole",
        *(["--wait=0"] if start else []),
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


def metadata_path(cfg: Config, vm: str) -> Path:
    return cfg.assets_dir / "vms" / f"{validate_name(vm)}.json"


def write_metadata(cfg: Config, vm: str, *, profile: str | None = None,
                   guest_user: str | None = None) -> None:
    """Persist non-secret guest hints (profile/user) for CLI ergonomics."""
    path = metadata_path(cfg, vm)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"profile": profile, "guest_user": guest_user}, indent=2),
                    encoding="utf-8")


def read_metadata(cfg: Config, vm: str) -> dict:
    path = metadata_path(cfg, vm)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def get_guest_user(cfg: Config, vm: str) -> str:
    """Resolve the SSH user for a domain from metadata, profile, or defaults."""
    user = (read_metadata(cfg, vm).get("guest_user") or "").strip()
    if user:
        return user
    return str(cfg.defaults.get("guest_user") or "labuser")


def _custom_profile(cfg: Config, name: str, *, iso: str | Path | None,
                    image: str | Path | None) -> Profile:
    """Build an ad-hoc profile from --iso/--image when no named profile exists."""
    defaults = cfg.defaults

    def _default(key: str, fallback):
        return defaults.get(key, fallback)

    ssh_keys = _default("ssh_keys", [])
    packages = _default("packages", [])
    return Profile(
        name=name,
        iso=str(iso) if iso is not None else None,
        image=str(image) if image is not None else None,
        os_variant=str(_default("os_variant", "generic")),
        vcpu=int(_default("vcpu", 4)),
        ram=parse_memory(_default("ram", "6G")),
        disk=parse_disk(_default("disk", "48G")),
        guest_user=str(_default("guest_user", "labuser")),
        guest_password=str(_default("guest_password", "labpass")),
        graphics=str(_default("graphics", "spice")),
        network=str(_default("network", "default")),
        locale=str(_default("locale", "en_US.UTF-8")),
        timezone=str(_default("timezone", "UTC")),
        ssh_keys=[ssh_keys] if isinstance(ssh_keys, str) else list(ssh_keys or []),
        packages=[packages] if isinstance(packages, str) else list(packages or []),
        desktop=_default("desktop", None),
    )


def create_vm(cfg: Config, profile_name: str, *, name: str | None = None,
              vcpu: int | None = None, ram: str | int | None = None,
              disk: str | int | None = None, unattended: bool | None = None,
              iso: str | Path | None = None, image: str | Path | None = None,
              start: bool = False, force: bool = False, ssh_key: str | None = None) -> dict:
    """Define a guest from a declarative profile (or custom ISO/qcow2 override)."""
    if profile_name not in cfg.profiles:
        if iso is not None or image is not None:
            base_profile = _custom_profile(cfg, profile_name, iso=iso, image=image)
            base_profile = base_profile.merged(vcpu=vcpu, ram=ram)
            if disk is not None:
                base_profile.disk = parse_disk(disk)
        else:
            raise ConfigError(
                f"unknown profile {profile_name!r}; available: {', '.join(sorted(cfg.profiles))} "
                "(or pass --iso/--image for an ad-hoc guest)"
            )
        profile_name = base_profile.name
        profile = base_profile
    else:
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
    mac = random_mac()
    mode = profile.unattended_mode
    # Zero-click declarative installs: profiles with a provisioning mode seed
    # automatically unless the caller explicitly opts out (--no-unattended).
    want_seed = (mode is not None) if unattended is None else unattended
    try:
        if want_seed and mode:
            seed = make_seed_iso(cfg, vm_name, profile, ssh_key=ssh_key, mac=mac)
        for item in profile.extra_isos:
            extra = cfg.resolve_asset(item)
            if extra:
                extra_isos.append(extra)

        attached: list[Path] = []
        if image_path:
            # Instant CoW overlay: base cloud/disk image remains pristine.
            run(["qemu-img", "create", "-f", "qcow2", "-F", "qcow2",
                 "-b", str(image_path), str(disk_path)], check=True, capture=True)
            # Grow the overlay to the profile disk size; cloud-init growpart
            # expands the root filesystem on first boot.
            run(["qemu-img", "resize", str(disk_path), f"{profile.disk}G"], check=False, capture=True)
        else:
            run(["qemu-img", "create", "-f", "qcow2", str(disk_path), f"{profile.disk}G"],
                check=True, capture=True)

        cmd = _hardware_args(cfg, profile, disk_path, vm_name=vm_name, mac=mac, start=start)
        if image_path:
            cmd += ["--import"]
        if profile.name == "win11" or profile.os_variant == "win11":
            cmd += ["--clock", "hypervclock_present=yes"]
        else:
            cmd += ["--console", "pty,target_type=serial"]

        if iso_path:
            if mode == "autoinstall" and seed:
                # Subiquity needs the 'autoinstall' kernel argument; boot the
                # extracted casper kernel/initrd with the ISO as install media.
                boot_dir = _extract_autoinstall_boot(cfg, vm_name, iso_path)
                extra_args = "autoinstall"
                if profile.kernel_args:
                    extra_args += f" {profile.kernel_args}"
                if boot_dir:
                    cmd += ["--location", str(boot_dir), "--extra-args", extra_args]
                    cmd += ["--disk", f"path={iso_path},device=cdrom,bus=sata"]
                else:
                    cmd += ["--cdrom", str(iso_path)]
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
        if start:
            res = run(cmd, check=False)
            if res.returncode != 0:
                raise CommandError(cmd, res.returncode, res.stdout, res.stderr)
        else:
            _define_from_xml(cfg, vm_name, cmd, ephemeral=False)
    except Exception:
        if disk_path.exists():
            trash([disk_path])
        raise

    write_metadata(cfg, vm_name, profile=profile_name, guest_user=profile.guest_user)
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
    import re
    raw = run([*cmd, "--print-xml", "--dry-run"], check=True, capture=True).stdout
    # virt-install may emit several XML docs (pre-install and post-install with
    # CD-ROMs ejected). Keep the first one so installation media stays attached.
    match = re.search(r"<domain\b.*?</domain>", raw, re.S)
    if not match:
        raise ConfigError(f"virt-install produced no domain XML for {vm_name}")
    xml = match.group(0)
    xml_path = cfg.generated_dir / f"{vm_name}.xml"
    xml_path.parent.mkdir(parents=True, exist_ok=True)
    xml_path.write_text(xml, encoding="utf-8")
    try:
        virsh(cfg, "create" if ephemeral else "define", str(xml_path))
    finally:
        xml_path.unlink(missing_ok=True)


def _profile_for_image(cfg: Config, image: Path) -> Profile | None:
    for profile in cfg.profiles.values():
        if profile.image and Path(profile.image).name == image.name:
            return profile
    return None


def _domain_uses_uefi(cfg: Config, base: str) -> bool | None:
    """Inspect a base domain's firmware; None when base is not a domain."""
    if not domain_exists(cfg, base):
        return None
    xml = virsh(cfg, "dumpxml", "--inactive", base, check=False).stdout or ""
    return "<loader" in xml or "firmware='efi'" in xml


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

    # Inherit firmware from a base domain; image bases fall back to their matching
    # profile (BIOS for cloud images, UEFI when a profile asks for it).
    uefi = _domain_uses_uefi(cfg, base)
    if uefi is None:
        source_profile = _profile_for_image(cfg, base_image)
        uefi = bool(source_profile.uefi) if source_profile else False
    source_profile = _profile_for_image(cfg, base_image)
    guest_user = (read_metadata(cfg, base).get("guest_user")
                  or (source_profile.guest_user if source_profile else None)
                  or str(cfg.defaults.get("guest_user") or "labuser"))
    is_cloud = (source_profile is not None and source_profile.unattended == "cloud-init") \
        or "cloud" in base_image.name.lower()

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
                "--os-variant", source_profile.os_variant if source_profile else "generic",
                "--network", "network=default,model=virtio",
                "--graphics", "spice,listen=127.0.0.1",
                "--channel", "spicevmc",
                "--channel", "unix,target.type=virtio,name=org.qemu.guest_agent.0",
                "--video", "virtio",
                "--noautoconsole",
            ]
            if uefi:
                cmd += ["--boot", "uefi"]
            if cfg.shared_dir.is_dir():
                cmd += ["--filesystem", f"type=mount,accessmode=squash,source={cfg.shared_dir},target=shared"]
            # Cloud images get a fresh seed so each clone gets its own hostname.
            if is_cloud:
                cloud_profile = (source_profile.merged() if source_profile else
                                 Profile(name=vm_name, image=str(base_image)))
                cloud_profile.name = vm_name
                cloud_profile.image = str(base_image)
                cloud_profile.unattended = "cloud-init"
                cloud_profile.guest_user = guest_user
                # Clones use DHCP to avoid duplicate static addresses.
                cloud_profile.static_ip = None
                cloud_profile.gateway = None
                seed = make_seed_iso(cfg, vm_name, cloud_profile, ssh_key=ssh_key, mac=random_mac())
                if seed:
                    cmd += ["--disk", f"path={seed},device=cdrom,bus=sata"]
                    ensure_libvirt_access(cfg, seed)
            _define_from_xml(cfg, vm_name, cmd, ephemeral=ephemeral)
            write_metadata(cfg, vm_name, profile=source_profile.name if source_profile else None,
                           guest_user=guest_user)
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
        # virsh setmaxmem/setmem take KiB unless a unit suffix is given.
        kib = str(ram_mib * 1024)
        virsh(cfg, "setmaxmem", vm, kib, "--config")
        virsh(cfg, "setmem", vm, kib, "--config")
        if running:
            virsh(cfg, "setmem", vm, kib, "--live", check=False)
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
