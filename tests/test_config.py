from __future__ import annotations

from pathlib import Path

import pytest

from vm_lab.config import (
    DEFAULT_ASSETS_DIR,
    Config,
    ConfigError,
    example_config_text,
    load_jsonc,
    parse_disk,
    parse_memory,
    strip_jsonc,
)


def test_strip_jsonc_comments_and_trailing_commas():
    src = '''{
      // line comment
      "url": "https://example.com/a//b",
      /* block
         comment */
      "opts": [1, 2,],
    }'''
    assert load_jsonc(src) == {"url": "https://example.com/a//b", "opts": [1, 2]}


def test_example_config_is_valid_and_agnostic():
    text = example_config_text()
    data = load_jsonc(text)
    assert "profiles" in data
    for expected in ("win11", "ubuntu-26.04", "ubuntu-26.10", "fedora-44",
                     "mint-22.3", "fedora-cloud"):
        assert expected in data["profiles"]
    assert "/home/" not in text
    assert "π" not in text
    assert data["assets_dir"] == "~/.local/share/vm-lab/assets"
    assert DEFAULT_ASSETS_DIR == Path("~/.local/share/vm-lab/assets")
    assert Config.from_dict(data).assets_dir == Path.home() / ".local/share/vm-lab/assets"


@pytest.mark.parametrize(("raw", "expected"), [
    ("6G", 6144), ("6GiB", 6144), ("6144M", 6144), ("6144", 6144), ("1.5G", 1536), (4096, 4096)
])
def test_parse_memory(raw, expected):
    assert parse_memory(raw) == expected


def test_parse_disk():
    assert parse_disk("48G") == 48
    assert parse_disk(48) == 48
    assert parse_disk("49152M") == 48
    with pytest.raises(ConfigError):
        parse_disk("1500M")
    with pytest.raises(ConfigError):
        parse_disk("nonsense")


def test_seed_and_reload(tmp_path):
    dest = tmp_path / "sub" / "config.jsonc"
    path = Config.seed(dest)
    assert path == dest and dest.is_file()
    assert "profiles" in load_jsonc(dest.read_text())
    before = dest.read_text()
    assert Config.seed(dest) == dest
    assert dest.read_text() == before  # no clobber without --force
    Config.seed(dest, force=True)
    assert dest.read_text() == example_config_text()


def test_custom_profile_and_resolve_asset(cfg: Config):
    iso = cfg.os_dir / "linux" / "custom.iso"
    iso.parent.mkdir(parents=True)
    iso.write_bytes(b"ISO")
    data = load_jsonc(example_config_text())
    data["os_dir"] = str(cfg.os_dir)
    data["profiles"]["custom"] = {"iso": "linux/custom.iso", "os_variant": "generic"}
    custom = Config.from_dict(data, config_path=cfg.config_path)
    assert custom.profiles["custom"].kind == "iso"
    assert custom.profiles["custom"].vcpu == 4
    assert custom.resolve_asset("linux/custom.iso") == iso
    assert custom.resolve_asset("custom.iso") == iso
    assert custom.resolve_asset("missing.iso") is None
    assert custom.profiles["fedora-cloud"].kind == "image"
    assert custom.profiles["fedora-cloud"].guest_user == "fedora"


def test_profile_merged_overrides(cfg: Config):
    p = cfg.profiles["fedora-44"].merged(vcpu=8, ram="8G")
    assert p.vcpu == 8
    assert p.ram == 8192
    assert cfg.profiles["fedora-44"].vcpu == 4
