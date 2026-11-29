# Optional Apollo flash worker

This private candidate distribution lives alongside the Apollo pack candidate. Its first profile is Linux, Apollo3 Blue Plus KBR on the revision 2 EVB, the onboard J-Link over SWD at 400 kHz, pyOCD 0.46.1 and Apollo DFP 1.6.0. The installed NSX CLI integration is tracked in [#387](https://github.com/AmbiqAI/neuralspotx/issues/387).

Build the wheel from the repo root with `uv run --project tools/apollo_pack --locked python tools/pyocd_flash/build_wheel.py /path/to/wheelhouse`. Install it in the caller's Python environment alongside the [verified pack candidate](../apollo_pack/README.md), pyOCD and a host SEGGER J-Link library. The worker wheel includes the canonical NSX board policy directly from its source file.

Call `ambiq_pyocd_flash.flash(FlashRequest(...), timeout=60)`. Construct each `FlashSpan(address, path, size, sha256)` from a captured ELF load span and stage its bytes in a regular file with an absolute path. Supply the board, revision, policy digest and half-open application interval from the selected build. The worker checks them against its installed policy and the effective flash map. An optional probe UID selects by exact text. The returned `FlashResult` records the selected probe, target, pack, algorithm, bytes verified, sectors changed and reset outcome.

Target identification checks the MCUCTRL family, flash size, RAM size and BGA package. The board schematic and bench inventory establish the EVB revision and ordering code. These register fields cannot identify the PCB or every ordering-code character.

The worker reads the affected sectors directly, overlays the requested bytes and programs changed sectors only. It verifies the entire sectors over SWD, then pulses the probe's hardware reset line and checks that it has deasserted. A boot marker is application-specific and is observed separately during hardware qualification. A timeout or device error is an incomplete operation. After an interrupted erase, recovery of neighboring data may require a prior sector backup.
