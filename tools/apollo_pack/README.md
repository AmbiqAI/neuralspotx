# Apollo device pack intake

NSX pins the upstream CMSIS archive in `src/neuralspotx/_device_packs.py`.
Users can download it with `nsx pack fetch apollo` or import the identical file
with `--file`. To reproduce the offline intake with a local archive and a
helia-platforms checkout containing the pinned commit, run from the repository root:

```sh
uv run --locked --extra pyocd python tools/apollo_pack/inspect_intake.py "$archive" "$catalog"
uv run --locked --extra pyocd --group test pytest -q tools/apollo_pack
```

The report joins exact catalog names to the pack inventory. A missing or shadowed part requires review. Pack-only rows include legacy devices; NSX qualification covers Apollo3 onward. The algorithms column identifies the selected pack FLM or the built-in pyOCD target and flash region. It reports the start and length of each region. For Apollo3 Plus KBR, the intake also runs pyOCD’s flash algorithm finalizer offline. It requires the resulting workspace to fit in declared RAM and the programmable sectors to cover the complete application interval from `0xC000` through `0x1FFFFF`. Intake also cross-checks the NSX board policy against the catalog’s fitted part and requires its application interval to fit inside the verified loader range. Hardware qualification is recorded separately for each board and probe. Review catalog revisions, algorithm changes and redistribution notices on each intake.
