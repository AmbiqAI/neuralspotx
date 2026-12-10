"""Offline intake tests using synthetic device packs."""

from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import inspect_intake as intake
import pytest

AP3 = "AMA3B2KK-KBR"
AP3_LOADER = intake.FlashAlgorithm("Flash/Apollo3p.FLM", 0xC000, 0x1F4000)
AP3_WINDOW = {"apollo3p_evb": (0xC000, 0x200000)}
AP3_PART_WINDOW = {"AMA3B2KK-KBR": (0xC000, 0x200000)}
# The catalog SoC facts that give the AP3 window
AP3_SOC = (
    "socs: {apollo3p: {memories: {flash: {base: 0, size: 2M}}, default_boot: {value: sbl},"
    " boot_configs: {sbl: {reserved: {sbl: {region: flash, offset: 0, size: 48K}},"
    " app_start: {region: flash, offset: 48K}}}}}\n"
)


def mcuctrl_svd(base=0x40020000, offsets=None, secbootfeature="[27:26]", enabled=1):
    """A pack SVD fragment with the MCUCTRL registers the worker uses."""
    offsets = {"CHIPPN": 0, "CHIPID0": 4, "CHIPID1": 8, "BOOTLOADER": 0x1B8, "SCRATCH0": 0x1C0} | (
        offsets or {}
    )
    registers = "".join(
        f"<register><name>{name}</name><addressOffset>{offset:#x}</addressOffset>"
        + (
            "<fields><field><name>SECBOOT</name><bitRange>[29:28]</bitRange></field>"
            f"<field><name>SECBOOTFEATURE</name><bitRange>{secbootfeature}</bitRange>"
            "<enumeratedValues><enumeratedValue><name>ENABLED</name>"
            f"<value>{enabled}</value></enumeratedValue></enumeratedValues></field></fields>"
            if name == "BOOTLOADER"
            else ""
        )
        + "</register>"
        for name, offset in offsets.items()
        if offset is not None
    )
    return (
        "<device><peripherals><peripheral><name>GPIO</name><baseAddress>0x40010000</baseAddress>"
        "</peripheral><peripheral><name>MCUCTRL</name>"
        f"<baseAddress>{base:#X}</baseAddress><registers>{registers}</registers>"
        "</peripheral></peripherals></device>"
    ).encode()


@pytest.fixture
def ap3_only(tmp_path, monkeypatch):
    """Limit intake to the AP3 policy, profile and loader for fixture packs without AP4."""
    policy = intake.POLICY_ROOT / "apollo3p.json"
    root = tmp_path / "policies"
    root.mkdir()
    (root / policy.name).write_bytes(policy.read_bytes())
    monkeypatch.setattr(intake, "POLICY_ROOT", root)
    monkeypatch.setattr(intake, "FLASH_PROFILES", {AP3: intake.FLASH_PROFILES[AP3]})
    monkeypatch.setattr(intake, "EXPECTED_LOADERS", {AP3: AP3_LOADER})
    return root


def test_exact_provider_and_algorithm(monkeypatch):

    region = SimpleNamespace(is_flash=True, flm=object(), start=0x1000, length=0x2000)
    dev = SimpleNamespace(
        part_number="Fixture-PLUS",
        memory_map=[region],
        algorithm_names={region.flm: "Flash/Fixture.FLM"},
    )
    key = "fixture_plus"
    monkeypatch.setattr(intake, "TARGET", {})
    monkeypatch.setattr(intake, "BUILTIN_TARGETS", {})
    monkeypatch.setattr(
        intake.PackTargets,
        "populate_device",
        lambda dev: intake.TARGET.update({key: SimpleNamespace(_pack_device=dev)}),
    )
    assert intake.inspect_device(dev, key) == intake.Device(
        "pack", (intake.FlashAlgorithm("Flash/Fixture.FLM", 0x1000, 0x2000),)
    )
    assert key not in intake.TARGET
    intake.TARGET[key] = object()
    assert intake.inspect_device(dev, key) == intake.Device("shadowed")

    class BuiltinTarget:
        MEMORY_MAP = [
            SimpleNamespace(
                is_flash=True, algo={"instructions": [1]}, name="flash", start=0x1000, length=0x2000
            )
        ]

    intake.BUILTIN_TARGETS[key] = intake.TARGET[key] = BuiltinTarget
    builtin = intake.inspect_device(dev, key)
    assert builtin.provider == "builtin"
    assert builtin.algorithms[0].name.endswith("BuiltinTarget:flash")


def test_intake_requires_documented_apollo3_plus_match(monkeypatch, ap3_only):
    devices = {AP3: intake.Device("pack", (AP3_LOADER,))}
    monkeypatch.setattr(intake, "inspect_devices", lambda _: devices)
    monkeypatch.setattr(
        intake,
        "read_catalog",
        lambda _: intake.Catalog(
            {"unknown-part": "apollo3", "AMA3B2KK-KBR": "apollo3p"},
            {"apollo3p_evb": "AMA3B2KK-KBR"},
            AP3_WINDOW,
            AP3_PART_WINDOW,
        ),
    )
    assert intake.report(Path(), Path())["parts"]["unknown-part"]["provider"] == "missing"
    devices["AMA3B2KK-KBR"] = intake.Device("builtin")
    with pytest.raises(ValueError, match="Intake failed"):
        intake.report(Path(), Path())


@pytest.mark.parametrize(
    ("layout", "error"),
    [
        ("complete", None),
        ("adjacent sectors", None),
        ("short FLM", "coverage"),
        ("cross-boundary erase", "geometry"),
        ("cross-boundary page", "geometry"),
        ("no sectors", "coverage"),
        ("no workspace", "finalize"),
        ("unmapped workspace", "declared RAM"),
        ("non-executable workspace", "declared RAM"),
        ("workspace executed on silicon", None),
        ("workspace executed on silicon elsewhere", "declared RAM"),
        ("MCUCTRL elsewhere in the SVD", "MCUCTRL addresses"),
        ("no SVD", "does not define MCUCTRL"),
    ],
)
def test_pinned_git_tree_and_cmsis_loader(tmp_path, monkeypatch, layout, error, ap3_only):
    from pyocd.target.pack import cmsis_pack

    # Exercise the real registry, PDSC selection, memory map and catalog join.
    # Replace only binary decoding so the fixture contains no vendor machine code.
    class SyntheticFLM(cmsis_pack.PackFlashAlgo):
        def __init__(self, stream):
            name = stream.read()
            self.flash_info = SimpleNamespace(name=name, value_empty=255)
            self.flash_start = 0x800 if name == b"B" else 0xC000
            self.flash_size = 0x1000 if name == b"B" else 0x1F4000
            if layout == "short FLM":
                self.flash_size -= 0x2000
            self.sector_sizes = [(0, 0x2000)]
            if layout == "adjacent sectors":
                self.sector_sizes.append((0x4000, 0x1000))
            if layout == "no sectors":
                self.sector_sizes.clear()
            if layout == "cross-boundary erase":
                self.sector_sizes = [(0, 0x10000)]
            self.page_size = 0x1800 if layout == "cross-boundary page" else 0x2000
            self.algo_data = bytes(64)
            self.rw_start = 0
            self.symbols = {}

    monkeypatch.setattr(cmsis_pack, "PackFlashAlgo", SyntheticFLM)
    ram = '<memory id="IRAM1" start="0x10000000" size="0xc0000" default="1"/>'
    if layout.startswith(("non-executable", "workspace executed")):
        ram = '<memory name="IRAM1" access="rwn" start="0x10000000" size="0xc0000" default="1"/>'
    if layout.startswith("workspace executed"):
        # Only the exact recorded region is admitted; the same name elsewhere is not.
        size = 0x80000 if layout.endswith("elsewhere") else 0xC0000
        evidence = {AP3: ("IRAM1", 0x10000000, size)}
        monkeypatch.setattr(intake, "EXECUTED_ON_SILICON", evidence)
    archive = tmp_path / "fixture.pack"
    with ZipFile(archive, "w") as z:
        z.writestr("Flash/Apollo3p.FLM", b"fixture")
        z.writestr("Flash/B.FLM", b"B")
        base = 0x4000A800 if layout == "MCUCTRL elsewhere in the SVD" else 0x40020000
        z.writestr("SVD/apollo3p.svd", mcuctrl_svd(base=base))
        z.writestr(
            "Fixture.pdsc",
            f"""<package schemaVersion="1.6.0"><name>Fixture</name><vendor>NSX</vendor>
<releases><release version="1.0.0"/></releases><devices><family Dfamily="Fixture" Dvendor="NSX">
<processor Dcore="Cortex-M4"/><device Dname="AMA3B2KK-KBR">
{"" if layout == "no SVD" else '<debug svd="SVD/apollo3p.svd"/>'}
<memory id="IROM1" start="0xc000" size="0x1f4000" startup="1"/>
{ram}
<algorithm name="Flash/Apollo3p.FLM" start="0xc000" size="0x1f4000" default="1"
 RAMstart="{0x20000000 if layout == "unmapped workspace" else 0x10000000:#x}"
 RAMsize="{0x40 if layout == "no workspace" else 0x4000:#x}"/>
</device><device Dname="Fixture-PLUS"><memory id="IROM1" start="0" size="0x1000" startup="1"/>
<algorithm name="Flash/Apollo3p.FLM" start="0" size="0x1000" default="1"/>
<algorithm name="Flash/B.FLM" start="0x800" size="0x1000" default="1"/>
</device><device Dname="AMA3B1KK-KBR"/></family></devices></package>""",
        )
    monkeypatch.setattr(
        intake,
        "APOLLO_DFP",
        replace(
            intake.APOLLO_DFP,
            filename=archive.name,
            size=archive.stat().st_size,
            sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
        ),
    )
    repo = tmp_path / "catalog"
    folder = repo / "src/helia_platforms/data/socs"
    folder.mkdir(parents=True)
    catalog = folder / "apollo3p.yaml"
    catalog.write_text(
        "parts: {AMA3B2KK-KBR: {}, unmatched: {}}\nboards: {apollo3p_evb: {part: AMA3B2KK-KBR}}\n"
        + AP3_SOC,
        encoding="utf-8",
    )

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

    git("init", "-q")
    git("add", ".")
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "fixture",
    )
    monkeypatch.setattr(intake, "CATALOG_REV", git("rev-parse", "HEAD"))
    catalog.write_text("parts: {}\n", encoding="utf-8")
    if error:
        with pytest.raises(ValueError, match=error):
            intake.report(archive, repo)
        return
    rows = intake.report(archive, repo)["parts"]
    assert rows["AMA3B2KK-KBR"]["provider"] == "pack"
    assert rows["AMA3B1KK-KBR"]["provider"] == "builtin"
    assert rows["unmatched"]["provider"] == "missing"
    assert [algo["name"] for algo in rows["Fixture-PLUS"]["algorithms"]] == [
        "Flash/Apollo3p.FLM",
        "Flash/B.FLM",
    ]


@pytest.mark.parametrize(
    ("change", "catalog_change", "error"),
    [
        ({}, {}, None),
        ({"application_start": 0xE000, "application_end": 0x10000}, {}, "profile floor"),
        ({"application_end": 0x1FE000}, {}, "catalog window"),
        ({"soc": "apollo3"}, {}, "does not name this SoC"),
        ({"parts": []}, {}, "does not name this SoC"),
        ({"parts": AP3}, {}, "does not name this SoC"),
        ({"parts": [AP3, AP3]}, {}, "does not name this SoC"),
        ({"parts": ["AMA3B1KK-KBR"]}, {}, "no qualified flash algorithm"),
        ({"application_start": "0xC000"}, {}, "programmable range"),
        ({"application_start": 0xBFFF}, {}, "programmable range"),
        ({"application_end": 0x200001}, {}, "programmable range"),
        ({"application_end": 0xC000}, {}, "programmable range"),
        # The catalog fits the part to another SoC.
        ({}, {"part_socs": {AP3: "apollo3"}}, "catalog part AMA3B2KK-KBR is not this SoC"),
        # No catalog board carries the part, so no window confirms the policy's.
        ({}, {"board_parts": {}}, "no catalog board is fitted"),
        # Every catalog board fitted with the part must have the policy's window.
        (
            {},
            {
                "board_parts": {"apollo3p_evb": AP3, "apollo3p_evb_cygnus": AP3},
                "board_windows": AP3_WINDOW | {"apollo3p_evb_cygnus": (0xC000, 0x1FE000)},
            },
            "catalog window",
        ),
        (
            {},
            {
                "board_parts": {"apollo3p_evb": AP3, "apollo3p_evb_cygnus": AP3},
                "board_windows": AP3_WINDOW | {"apollo3p_evb_cygnus": (0xC000, 0x200000)},
            },
            None,
        ),
        # Any board naming the SoC flashes through its policy, so the interval must also
        # fit every other catalog part of the SoC, fitted on a catalog board or not.
        (
            {},
            {
                "part_socs": {AP3: "apollo3p", "AMA3B2KK-XXX": "apollo3p"},
                "part_windows": AP3_PART_WINDOW | {"AMA3B2KK-XXX": (0xC000, 0x1F0000)},
            },
            "outside the catalog window of AMA3B2KK-XXX",
        ),
        (
            {},
            {"part_socs": {AP3: "apollo3p", "AMA3B2KK-XXX": "apollo3p"}},
            "outside the catalog window of AMA3B2KK-XXX",
        ),
        ({}, {"part_windows": {AP3: (0xE000, 0x200000)}}, "outside the catalog window of AMA3"),
        (
            {},
            {
                "part_socs": {AP3: "apollo3p", "AMA3B2KK-XXX": "apollo3p"},
                "part_windows": AP3_PART_WINDOW | {"AMA3B2KK-XXX": (0xC000, 0x200000)},
            },
            None,
        ),
    ],
)
def test_soc_binding_against_pack(monkeypatch, change, catalog_change, error, ap3_only):
    path = ap3_only / "apollo3p.json"
    path.write_text(json.dumps(json.loads(path.read_bytes()) | change), encoding="utf-8")
    catalog = replace(
        intake.Catalog({AP3: "apollo3p"}, {"apollo3p_evb": AP3}, AP3_WINDOW, AP3_PART_WINDOW),
        **catalog_change,
    )
    devices = {AP3: intake.Device("pack", (AP3_LOADER,))}
    if error:
        with pytest.raises(ValueError, match=error):
            intake.verify_soc_policies(catalog, devices)
    else:
        intake.verify_soc_policies(catalog, devices)


KXR, KBR = "AMA4B2KP-KXR", "AMA4B2KP-KBR"
KBR_LOADER = intake.FlashAlgorithm("Flash/Apollo4.FLM", 0x18000, 0x1E8000)
AP510 = "AP510NFA-CBR"
AP510_LOADER = intake.FlashAlgorithm("Flash/Apollo330P_510L.FLM", 0x410000, 0x3F0000)
AP330 = "AP330MPA-CBR"
AP330_LOADER = intake.FlashAlgorithm("Flash/Apollo330P_510L.FLM", 0x410000, 0x1F0000)
AP4L, AP510B, AP510DL, AP4P = "AMA4B2KL-KXR", "AP510BFA-CBR", "AP510DLA-CBR", "AMAP42KP-KBR"
NEW_SOCS = {AP4L: "apollo4l", AP510B: "apollo510b", AP510DL: "apollo510L", AP4P: "apollo4p"}


BASE_CATALOG = intake.Catalog(
    {
        KXR: "apollo4p",
        KBR: "apollo4p",
        AP3: "apollo3p",
        AP510: "apollo510",
        AP330: "apollo330P",
    }
    | NEW_SOCS,
    {
        "apollo4p_blue_kxr_evb": KXR,
        "apollo3p_evb": AP3,
        "apollo510_evb": AP510,
        "apollo330mP_evb": AP330,
        "apollo4l_blue_evb": AP4L,
        "apollo510b_evb": AP510B,
        "apollo510dL_evb": AP510DL,
        "apollo4p_evb": AP4P,
    },
    {
        "apollo4p_blue_kxr_evb": (0x18000, 0x200000),
        "apollo3p_evb": (0xC000, 0x200000),
        "apollo510_evb": (0x410000, 0x800000),
        "apollo330mP_evb": (0x410000, 0x594000),
        "apollo4l_blue_evb": (0x18000, 0x200000),
        "apollo510b_evb": (0x410000, 0x800000),
        "apollo510dL_evb": (0x410000, 0x594000),
        "apollo4p_evb": (0x18000, 0x200000),
    },
    {
        KXR: (0x18000, 0x200000),
        KBR: (0x18000, 0x200000),
        AP4P: (0x18000, 0x200000),
        AP4L: (0x18000, 0x200000),
        AP3: (0xC000, 0x200000),
        AP510: (0x410000, 0x800000),
        AP510B: (0x410000, 0x800000),
        AP330: (0x410000, 0x594000),
        AP510DL: (0x410000, 0x594000),
    },
)


@pytest.mark.parametrize(
    ("catalog_change", "devices_change", "error"),
    [
        ({}, {}, None),
        (
            {"part_socs": {KBR: "apollo3p"}, "part_windows": {KBR: (0xC000, 0x200000)}},
            {},
            "same SoC",
        ),
        # An unlisted Apollo330P variant whose radio firmware starts lower: its chip would
        # pass the AP330MPA-CBR check, so the policy must not reach its firmware.
        (
            {
                "part_socs": {"AP330MPA-XXX": "apollo330P"},
                "part_windows": {"AP330MPA-XXX": (0x410000, 0x580000)},
            },
            {},
            "outside the catalog window of AP330MPA-XXX",
        ),
        ({}, {KBR: intake.Device("pack", (replace(KBR_LOADER, start=0x10000),))}, "range"),
        ({}, {KBR: intake.Device("pack", (replace(KBR_LOADER, name="Flash/Other.FLM"),))}, "range"),
        ({}, {AP510: intake.Device("pack", (replace(AP510_LOADER, start=0x400000),))}, "range"),
        ({}, {AP330: intake.Device("pack", (replace(AP330_LOADER, size=0x100000),))}, "range"),
        (
            {"board_windows": {"apollo330mP_evb": (0x410000, 0x600000)}},
            {},
            "catalog window",
        ),
        # The apollo4p policy covers both Apollo4 Plus boards; each must have its window.
        (
            {"board_windows": {"apollo4p_evb": (0x18000, 0x1FE000)}},
            {},
            "catalog window of a AMAP42KP-KBR board",
        ),
    ],
)
def test_packaged_policies_use_their_profile_pack_loaders(catalog_change, devices_change, error):
    """Each packaged policy validates against the pack entry its flash profiles name; both
    Apollo4 Plus parts use the KBR entry."""
    catalog = replace(
        BASE_CATALOG,
        **{key: getattr(BASE_CATALOG, key) | value for key, value in catalog_change.items()},
    )
    devices = {
        AP3: intake.Device("pack", (AP3_LOADER,)),
        KBR: intake.Device("pack", (KBR_LOADER,)),
        AP510: intake.Device("pack", (AP510_LOADER,)),
        AP330: intake.Device("pack", (AP330_LOADER,)),
        AP4L: intake.Device("pack", (KBR_LOADER,)),
        AP510B: intake.Device("pack", (AP510_LOADER,)),
        AP510DL: intake.Device("pack", (AP330_LOADER,)),
    } | devices_change
    if error:
        with pytest.raises(ValueError, match=error):
            intake.verify_soc_policies(catalog, devices)
    else:
        intake.verify_soc_policies(catalog, devices)


@pytest.mark.parametrize("version", [3, 1, 2, True])
def test_policy_schema_version_is_checked(tmp_path, monkeypatch, version):
    source = intake.POLICY_ROOT / "apollo3p.json"
    path = tmp_path / source.name
    policy = json.loads(source.read_bytes()) | {"schema_version": version}
    path.write_text(json.dumps(policy), encoding="utf-8")
    monkeypatch.setattr(intake, "POLICY_ROOT", tmp_path)
    catalog = intake.Catalog({AP3: "apollo3p"}, {"apollo3p_evb": AP3}, AP3_WINDOW, AP3_PART_WINDOW)
    devices = {AP3: intake.Device("pack", (AP3_LOADER,))}
    if version == 3:
        intake.verify_soc_policies(catalog, devices)
    else:
        with pytest.raises(ValueError, match="does not name this SoC"):
            intake.verify_soc_policies(catalog, devices)


def test_policy_for_an_unprofiled_part_is_refused(tmp_path, monkeypatch):
    path = tmp_path / "apollo4p.json"
    policy = json.loads((intake.POLICY_ROOT / path.name).read_bytes()) | {"parts": [KBR]}
    path.write_text(json.dumps(policy), encoding="utf-8")
    monkeypatch.setattr(intake, "POLICY_ROOT", tmp_path)
    catalog = intake.Catalog(
        {KBR: "apollo4p"},
        {"apollo4p_blue_kbr_evb": KBR},
        {"apollo4p_blue_kbr_evb": (0x18000, 0x200000)},
    )
    with pytest.raises(ValueError, match="no qualified flash algorithm"):
        intake.verify_soc_policies(catalog, {KBR: intake.Device("pack", (KBR_LOADER,))})


def test_catalog_board_part_may_carry_provenance(tmp_path, monkeypatch):
    repo = tmp_path / "catalog"
    folder = repo / "src/helia_platforms/data/socs"
    folder.mkdir(parents=True)
    (folder / "apollo4p.yaml").write_text(
        f"parts: {{{KXR}: {{}}}}\nboards: {{apollo4p_blue_kxr_evb: {{part: {{value: {KXR}}}}}}}\n"
        "socs: {apollo4p: {memories: {mram: {base: 0, size: {value: 2M}}}, default_boot: sbl,"
        " boot_configs: {sbl: {app_start: {region: mram, offset: 96K}}}}}\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=F",
            "-c",
            "user.email=f@example.com",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "fixture",
        ],
        check=True,
    )
    rev = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    monkeypatch.setattr(intake, "CATALOG_REV", rev)
    catalog = intake.read_catalog(repo)
    assert catalog.board_parts == {"apollo4p_blue_kxr_evb": KXR}
    assert catalog.board_windows == {"apollo4p_blue_kxr_evb": (0x18000, 0x200000)}
    assert catalog.part_windows == {KXR: (0x18000, 0x200000)}


def test_policy_below_the_profile_floor_is_refused(monkeypatch, ap3_only):
    """The loader range alone would accept 0xC000; the profile floor must refuse it."""
    raised = replace(intake.FLASH_PROFILES[AP3], floor=0xE000)
    monkeypatch.setattr(intake, "FLASH_PROFILES", {AP3: raised})
    catalog = intake.Catalog({AP3: "apollo3p"}, {"apollo3p_evb": AP3}, AP3_WINDOW)
    with pytest.raises(ValueError, match="programmable range"):
        intake.verify_soc_policies(catalog, {AP3: intake.Device("pack", (AP3_LOADER,))})


# Apollo330P catalog facts (helia-platforms apollo330P.yaml): the SoC's radio-core slot,
# and the larger slot the AP330MPA-CBR part declares under the same name.
AP330_SOC = {
    "memories": {"mram": {"base": 0x400000, "size": "2M"}},
    "default_boot": {"value": "sbl", "provenance": {}},
    "boot_configs": {
        "sbl": {
            "reserved": {"sbl": {"region": "mram", "offset": 0, "size": "64K"}},
            "app_start": {"region": "mram", "offset": "64K"},
        }
    },
    "image_slots": {
        "nvm_m41": {
            "core": "radio_m4",
            "region": "mram",
            "offset": {"value": "2032K"},
            "size": "16K",
        }
    },
}
AP330_PART = {
    "image_slots": {
        "nvm_m41": {
            "core": "radio_m4",
            "region": "mram",
            "offset": {"value": "1616K", "provenance": {}},
            "size": {"value": "432K"},
        }
    }
}


def test_application_window_stops_below_vendor_image_slots():
    assert intake.application_window(AP330_SOC, AP330_PART) == (0x410000, 0x594000)
    # Without the part's slot, the SoC's slot bounds the window.
    assert intake.application_window(AP330_SOC, {}) == (0x410000, 0x5FC000)
    # No slots: the window runs to the end of the memory.
    bare = {k: v for k, v in AP330_SOC.items() if k != "image_slots"}
    assert intake.application_window(bare, {}) == (0x410000, 0x600000)


@pytest.mark.parametrize(
    "slot",
    [
        {"region": "mram", "offset": "32K", "size": "64K"},  # straddles the application start
        {"region": "mram", "offset": "2040K", "size": "16K"},  # past the end of MRAM
    ],
)
def test_application_window_refuses_overlaps(slot):
    with pytest.raises(ValueError, match="not free"):
        intake.application_window(AP330_SOC, {"image_slots": {"nvm_m41": slot}})


def test_application_window_rejects_unknown_quantities():
    part = {"image_slots": {"nvm_m41": {"region": "mram", "offset": "1616KB", "size": "432K"}}}
    with pytest.raises(ValueError, match="quantity"):
        intake.application_window(AP330_SOC, part)


@pytest.mark.parametrize(
    ("svd", "error"),
    [
        (mcuctrl_svd(), None),
        (None, "does not define MCUCTRL"),
        (mcuctrl_svd(base=0x4000A800), "MCUCTRL addresses"),
        (mcuctrl_svd(offsets={"CHIPID1": 0xC}), "MCUCTRL addresses"),
        (mcuctrl_svd(offsets={"SCRATCH0": 0x1B0}), "MCUCTRL addresses"),
        (mcuctrl_svd(offsets={"BOOTLOADER": None}), "MCUCTRL addresses"),
        (mcuctrl_svd(secbootfeature="[29:28]"), "secure-boot test"),
        (mcuctrl_svd(enabled=2), "secure-boot test"),
    ],
)
def test_registers_match_the_pack_svd(svd, error):
    profile = intake.FLASH_PROFILES[AP510]
    if error:
        with pytest.raises(ValueError, match=error):
            intake.verify_registers(profile, svd)
    else:
        intake.verify_registers(profile, svd)


def test_ap330_registers_match_its_svd_base():
    profile = intake.FLASH_PROFILES[AP330]
    intake.verify_registers(profile, mcuctrl_svd(base=0x4000A800))
    with pytest.raises(ValueError, match="MCUCTRL addresses"):
        intake.verify_registers(profile, mcuctrl_svd())


def test_registers_without_handoff_ignore_bootloader_fields():
    """AP3 and KXR read only CHIPPN and CHIPID through MCUCTRL."""
    svd = mcuctrl_svd(offsets={"BOOTLOADER": None, "SCRATCH0": 0x1B0})
    intake.verify_registers(intake.FLASH_PROFILES[AP3], svd)
