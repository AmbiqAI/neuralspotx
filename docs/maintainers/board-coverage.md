# Board Coverage

This document tracks the built-in board definitions currently supported by NSX.

## Built-In Boards

The tooling package currently includes built-in board definitions for:

- `apollo2_evb`
- `apollo3_evb`
- `apollo3_evb_cygnus`
- `apollo3p_evb`
- `apollo3p_evb_cygnus`
- `apollo4l_evb`
- `apollo4l_blue_evb`
- `apollo4p_evb`
- `apollo4p_blue_kbr_evb`
- `apollo4p_blue_kxr_evb`
- `apollo4p_evb_disp_shield_rev2`
- `apollo5b_evb`
- `apollo510_evb`
- `apollo510b_evb`
- `apollo510dL_evb`
- `apollo330mP_evb`
- `atomiq110_fpga_turbo` (preview channel; Atomiq110 FPGA bring-up target)

- `corstone300_fvp_u55` (Arm Corstone-300/U55 FVP, Cortex-M55, GCC)

These descriptors are registered in the packaged board table and available to
the generated-app flow. Run `nsx board list --registered-only` for the
authoritative list in the installed version, or add `--json` for structured
board, SoC, provider, CPU, and toolchain data. Boards marked *preview* are
published on the registry's `preview` channel (`board_profiles` in
`registry.lock.yaml`); preview boards may track in-flight bring-up, and no
additional gating is applied by `nsx create-app`.

## Implementation Notes

- All Apollo-class boards (Apollo2 through Apollo510/Apollo330P) resolve through
  the single provider `nsx-ambiqsuite`
- The Corstone board resolves through `nsx-corstone-sdk`. Each additional model
  needs its own startup, memory layout, console and guest-exit qualification.
- board definitions are built into the tooling repo and vendored into generated
  apps as required by their declared targets
- modules are resolved from the packaged registry, cloned from their upstream
  repos, and vendored into generated apps by NSX

## AT110 Ownership Across NSX and SDK

`neuralspotx` owns the explicit packaged registry binding and app-facing board
module for `nsx-board-atomiq110-fpga-turbo`. `nsx-ambiq-sdk` retains its standalone
board descriptor and concrete HAL/BSP integration. Neither directory discovery
nor the existence of two manifests changes the default registry owner. Explicit
app registry overrides and app-local vendoring retain their normal precedence.

The SDK owns the cross-repository checker and immutable NSX manifest snapshot in
`tools/check_at110_board_compatibility.py` and
`tests/fixtures/board-compatibility/at110-nsx.json`. Normal SDK CI compares its
current manifest with this local fixture; NSX tests guard the explicit registry
owner, app overrides, and descriptor/manifest agreement. There is no implicit
sibling checkout or network dependency in either test suite.

Before promoting a shared AT110 metadata change, the changing maintainer runs
this command from the SDK checkout being adopted:

```sh
uv run --group ci python tools/check_at110_board_compatibility.py \
  --nsx-repo /explicit/neuralspotx/checkout --revision FULL_NSX_COMMIT_SHA
```

The exact commit must come from the trusted upstream. The command reads committed
Git objects; uncommitted files are not checked. The promotion reviewer verifies
this evidence. Add `--refresh` only to prepare a reviewed SDK fixture update after
a compatible check. A snapshot cannot detect later changes in the other repository
without this explicit promotion check. See the SDK's contributing guide for the
field contract and refresh procedure.

For AT110, shared support sets must match regardless of order. Independent module
versions need not match. This is a manifest compatibility check; existing board
CMake/configure, closure and vendoring tests remain necessary. It does not establish
hardware qualification. Other board pairs differ in identity/support and require
classification before extending this check. Shared-fact authorship and the
helia-platforms boundary remain in the joint #154/#152 proposal; this does not
introduce a catalog dependency or migrate board ownership.

### Apollo flash image handoff

Stock single-configuration Ninja/GCC builds for a board whose SoC has a flash policy publish
`<build>/nsx/flash/<target>/image.json` after a successful link. The schema-1
record identifies the build, SoC policy and hashes of the linked ELF and any
generated BIN. The private reader captures immutable ELF load spans using
physical addresses. A flat BIN must match those spans from the application
origin. Holes between spans, such as the alignment after Apollo510's ITCM code,
must be zero in the BIN, as objcopy fills them, and are not programmed. The J-Link context has its own reader and schema.

The `apollo3p` policy was qualified on the Apollo3 Blue Plus EVB schematic AMA3B2EVB
revision 2 (AMA3B2KK-KBR). For that part the Apollo DFP 1.6.0 declares
`Flash/Apollo3p.FLM` at `0xC000` with length `0x1F4000` and 8 KiB erase
sectors. The SDK v5.2.33 GCC linker script independently places ROMEM in the
same interval. The producer and reader select the policy by the board descriptor's SoC in
`cmake/flash/<soc>.json`. Pack intake checks each listed part against the pinned
catalog and the entire application interval against the verified loader. A board may
reserve space within that interval of programmable memory. Erase geometry comes from
the pack. The manifest identifies the intended build target. A hardware runner must still
identify the connected device and validate whole erase units before programming.

[Rev 2 schematic](https://contentportal.ambiq.com/en/home/welcome/-/asset_publisher/airy/document/id/5604829) ·
[Part catalog](https://github.com/AmbiqAI/helia-platforms/blob/2226fde786e39e3dea198b837673de4372c7a627/src/helia_platforms/data/socs/apollo3p.yaml) ·
[SDK linker script](https://github.com/AmbiqAI/nsx-ambiq-sdk/blob/v5.2.33/modules/nsx-core/src/apollo3p/gcc/linker_script.ld) ·
[Ambiq DFP 1.6.0](https://download.ambiq.com/packs/AmbiqMicro.Apollo_DFP.1.6.0.pack)

The `apollo4p` policy lists the Apollo4 Blue Plus KXR (AMA4B2KP-KXR), qualified on its
EVB revision 2, application interval `0x18000`–`0x1FFFFF`. DFP 1.6.0 has no
AMA4B2KP-KXR device entry, so the pyOCD flash profile in `_pyocd/_flash_profile.py` maps
exactly this part to the pack's AMA4B2KP-KBR entry: the same Apollo4 Plus die
(CHIPPN PN 8, REVMAJ C), 2 MiB MRAM, `Flash/Apollo4.FLM` at `0x18000` with length
`0x1E8000` and 8 KiB sectors. The pack's package metadata is not evidence; its
AMA4B2KL-KXR entry claims BGA81, while that part's silicon reports SIP. The worker
selects a policy by its SHA-256 from the packaged index and requires a connect
profile and a flash profile for each of its parts. Before opening the probe it refuses a
policy or pack flash region that starts below the profile's floor, which keeps
the secure bootloader out of reach.

After a reset the worker notifies pyOCD of it, as pyOCD's own resets do: the Apollo4
Blue Plus reset clears the AHB-AP CSW, and a cached CSW turns
the DHCSR word read into a byte read with three stale bytes. It then waits up to 10 s
for DHCSR to show that the core left halt, handling each debug fault once; an AP3 that
locks up after the reset faults debug reads for about 5 s (#400).

On Apollo3 and Apollo4 the connect profile names a generic J-Link core (`Cortex-M4`),
so pyOCD uses J-Link's block memory path instead of one CoreSight transfer per word:
about 3× faster at the AP3's 400 kHz and 8× at the KXR's 4 MHz (#399). pylink's
connect selects J-Link's automatic speed, so the worker sets the profile clock again
straight after it, before target discovery. pyOCD's block path raises pylink errors
unconverted; the worker converts them as pyOCD does on its CoreSight path ("Unspecified
error." to a transfer fault, anything else to a probe error), so pyOCD's own fault
handling still applies. J-Link's connect writes DEMCR and DWT_CTRL and probes CPACR; it
does not halt or reset the core. No vendor J-Link script runs. The Apollo510 keeps the
per-word path: pyOCD offers the block path only for an ADIv5 AP 0, and its debug port
is ADIv6.

[#387 bench and proposal](https://github.com/AmbiqAI/neuralspotx/issues/387#issuecomment-7348104637)

The `apollo510` policy covers the Apollo510 (AP510NFA-CBR), qualified on its EVB
revision 2.2, application
interval `0x410000`–`0x7FFFFF`, the DFP's exact `AP510NFA-CBR` entry with
`Flash/Apollo330P_510L.FLM` and 8 KiB sectors. The CHIPPN check covers the part
number, MRAM, SRAM, major revision, package and pin count. The loader's erase calls
boot-ROM helpers that are unreachable while an application runs, so the flash
profile sets `bootloader_handoff`. Before programming, `_pyocd/_apollo5.py` follows
Ambiq's J-Link reset script: on a secure part it sets `MCUCTRL_SCRATCH0` bit 0 so the
secure bootloader halts when it finishes; otherwise it sets the reset vector catch.
It then requests a system reset and waits for a settled halt. After verification it
boots with a system reset, because the probe's reset line does not restart this EVB,
and waits up to 10 s for the core to leave halt: a changed image the bootloader
rejects kept debug unreachable for about 5.5 s on the bench. After such an image has
been flashed twice, the next attach can report "Target not detected" for about 4 s,
so the Apollo5 connect profile tries the attach up to four times, 2 s apart. The
pack declares the loader's DTCM workspace non-executable (`rwn`); the intake accepts
that one region for this part because the loader ran there on silicon.

[#387 AP510 bench](https://github.com/AmbiqAI/neuralspotx/issues/387#issuecomment-7496695817)

The `apollo330P` policy covers the Apollo330P (AP330MPA-CBR), qualified on the
AP330MPEVB revision 2.0,
application interval `0x410000`–`0x593FFF`. It uses the DFP's exact entry with the
Apollo510's loader, 8 KiB sectors and the bootloader handoff. The catalog reserves
`0x594000`–`0x5FFFFF` for this part's vendor radio-core firmware. The SDK v5.2.33 linker
script also ends the application there, but the pack loader reaches `0x5FFFFF`, so the
policy is what keeps the runner out. This part's MCUCTRL block is at `0x4000A800`, not
`0x40020000`, with the same register offsets, so each flash profile names its MCUCTRL base.
The check ignores CHIPPN DEVTYPE, which the SVD calls "510L" (0) or "330P" (1): boards
with CHIPREV `0x0E9511` read 0 and boards with `0x0E9512` read 1. The Apollo330P and
Apollo510L SVDs define the same CHIPPN fields, so the check cannot tell this part from the
Apollo510L EVB's AP510DLA-CBR. The catalog gives both parts the same loader and the same
window.

[#387 AP330P bench](https://github.com/AmbiqAI/neuralspotx/issues/387#issuecomment-7520301941)

Three more SoC policies use the pack's exact entry for their part:
- **Apollo4 Blue Lite EVB** (AMA4B2KL-KXR), `0x18000`–`0x1FFFFF`: `Flash/Apollo4.FLM`,
  the Apollo4 connect profile and the system reset. CHIPPN reads PN 9 (Apollo4 Lite),
  REVMAJ A and package SIP.
- **Apollo510B EVB** (AP510BFA-CBR), `0x410000`–`0x7FFFFF`: the Apollo510's loader, DTCM
  workspace and bootloader handoff. CHIPPN differs from the Apollo510 only in its SIP
  package.
- **Apollo510 Lite EVB** (AP510DLA-CBR), `0x410000`–`0x593FFF`: the Apollo330P's
  loader, window, MCUCTRL base and CHIPPN check, ending below the radio-core firmware
  at `0x594000`. The bench board reads DEVTYPE 0.

[#387 family bench](https://github.com/AmbiqAI/neuralspotx/issues/387#issuecomment-7574961617)

The Apollo4 Plus (AMAP42KP-KBR, the Apollo4 Plus EVB's part) joins the KXR in the
`apollo4p` policy. Its CHIPPN reads the KXR's die (PN 8, REVMAJ C) in a BGA package, so
the package field tells the two apart. The pack's AMAP42KP-KBR entry has the same memory
map and loader as its AMA4B2KP-KBR entry, so both parts use the latter. The check may not
tell this part from the Apollo4 Blue Plus KBR (AMA4B2KP-KBR), whose CHIPPN has not been
read; the pack gives both the same loader and window. The EVB's on-board probe is an
OB-K22, whose reset line does not reach the chip: a pin pulse leaves DHCSR
`S_RESET_ST` clear, and a halted core stays halted.

Every Apollo4 part therefore boots with a system reset, using the Apollo5 boot sequence
(clear the reset vector catch, run, SYSRESETREQ), announced to pyOCD as the pin reset
is. On the Apollo4 an AIRCR reset is a software POR (`RSTGEN_STAT.SWRSTAT`), and it does
not depend on how a board wires the probe's reset line. Apollo3 keeps the pin reset.

[#387 Apollo4 Plus EVB bench](https://github.com/AmbiqAI/neuralspotx/issues/387#issuecomment-7596415464) ·
[#387 SoC policy bench](https://github.com/AmbiqAI/neuralspotx/issues/387#issuecomment-7601983100)

The worker accepts any USB J-Link: each flash checks the chip's CHIPPN, the write
window, the sector readback and the reset outcome itself. A pin reset that does not
reach the chip leaves the core halted, and the flash fails. A J-Link PLUS Compact passed
the standard run on the Apollo330P and Apollo4 Blue Plus KXR EVBs, and a J-Link EDU Mini
on the Apollo3 Blue Plus EVB, each with the board's on-board probe still attached.

[#387 general-purpose J-Link bench](https://github.com/AmbiqAI/neuralspotx/issues/387#issuecomment-7717680900)

A policy (schema 3) names a SoC, its qualified parts and the application interval; it
names no board. The worker opens the session before it reads the chip, so the parts of
one SoC must share every connect and flash setting except the CHIPPN check; it then
requires exactly one part to match. Any board whose descriptor names the SoC, such as
an EVB variant or a custom board, flashes through its policy. A CHIPPN check names a
class of chips, not every variant (the Apollo330P and Apollo510 Lite read alike), so the
result names the listed part whose check passed, and pack intake requires the interval
to fit the catalog window of every part of the SoC. A pending sector recovery is bound to
the policy's digest, so finish an interrupted flash with the NSX version that started it. Each bench record names
the boards it ran on.

Pack intake derives every address fact from its source rather than trusting a copy:
- **Policy interval and profile floor:** must equal the catalog window of every catalog
  board fitted with one of the policy's parts, and fit inside the window of every other
  catalog part of the SoC. That window
  starts at the default boot configuration's application start and ends below the
  first image slot in that memory, where a part's slot replaces the SoC's of the same
  name, or at the end of the memory.
- **MCUCTRL base, register offsets and secure-boot test:** must match the pack SVD of
  the profile's pack part. The worker reads CHIPPN and CHIPID0/1 at these offsets. The
  Apollo5 handoff uses BOOTLOADER, SCRATCH0 and the SECBOOTFEATURE test.
