# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, Ambiq
"""Pack discovery, source selection and cache integrity through NSX's public entry points."""

import hashlib
from dataclasses import replace
from io import BytesIO

import pytest

from neuralspotx import NSXConfigError, clean_cache, cli, fetch_pack, list_packs
from neuralspotx._device_packs import APOLLO_DFP
from neuralspotx.operations import _packs


@pytest.fixture
def release(tmp_path, monkeypatch):
    payload = b"synthetic DFP"
    pin = replace(APOLLO_DFP, size=len(payload), sha256=hashlib.sha256(payload).hexdigest())
    monkeypatch.setitem(_packs.PACKS, "apollo", pin)
    monkeypatch.setenv("NSX_CACHE_DIR", str(tmp_path / "cache"))
    return pin, payload


def test_fetch_sources_share_pin_and_survive_bad_replacement(release, tmp_path, monkeypatch):
    pin, payload = release
    requests = []

    def download(url, *, timeout):
        requests.append(url)
        return BytesIO(payload)

    monkeypatch.setattr(_packs, "urlopen", download)
    assert not list_packs()[0].cached
    path = fetch_pack("apollo")
    assert path == pin.cache_path and path.read_bytes() == payload
    mirror = "https://mirror.example.com/packs/custom-name.pack"
    assert fetch_pack("apollo", url=mirror) == path
    source = tmp_path / "source.pack"
    source.write_bytes(payload[::-1])
    with pytest.raises(NSXConfigError, match="SHA-256"):
        fetch_pack("apollo", file=source)
    assert path.read_bytes() == payload
    path.write_bytes(b"bad")
    assert not list_packs()[0].cached
    with pytest.raises(NSXConfigError, match="nsx pack fetch apollo"):
        pin.cached_bytes()
    source.write_bytes(payload)
    assert cli.main(["pack", "fetch", "apollo", "--file", str(source)]) == 0
    assert list_packs()[0].cached
    assert requests == [pin.upstream_url, mirror]
    assert clean_cache(dry_run=True).removed_count == 1
    assert pin.cache_path.exists()
    assert clean_cache().removed_count == 1
    assert not pin.cache_path.exists()


def test_invalid_sources_fail_before_network(release, tmp_path, monkeypatch):
    monkeypatch.setattr(_packs, "urlopen", lambda *a, **k: pytest.fail("unexpected network"))
    with pytest.raises(NSXConfigError, match="one pack source"):
        fetch_pack("apollo", url="https://example.com", file=tmp_path)
    with pytest.raises(NSXConfigError, match="Unknown pack"):
        fetch_pack("../unknown")
    with pytest.raises(NSXConfigError, match="HTTP"):
        fetch_pack("apollo", url="file:///packs/test.pack")
    assert cli.main(["pack", "list"]) == 0
