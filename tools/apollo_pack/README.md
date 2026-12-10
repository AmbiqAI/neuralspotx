# Apollo device pack intake

NSX pins the upstream CMSIS archive in `src/neuralspotx/_device_packs.py`.
Users can download it with `nsx pack fetch apollo` or import the identical file
with `--file`. To reproduce the offline intake with a local archive and a
helia-platforms checkout containing the pinned commit, run from the repository root:

```sh
uv run --locked --extra pyocd python tools/apollo_pack/inspect_intake.py "$archive" "$catalog"
uv run --locked --extra pyocd --group test pytest -q tools/apollo_pack
```

The report joins exact catalog names to the pack inventory. A missing or shadowed part requires review. Pack-only rows include legacy devices; NSX qualification covers Apollo3 onward. The algorithms column identifies the selected pack FLM or the built-in pyOCD target and flash region. It reports the start and length of each region. For each pack part a flash profile uses (`EXPECTED_LOADERS`), the intake also runs pyOCD’s flash algorithm finalizer offline. It requires the reviewed loader and range, the resulting workspace to fit in declared executable RAM, and the programmable sectors to cover the loader's whole region. `EXECUTED_ON_SILICON` names the one RAM region per part that the pack marks non-executable but where the loader ran on hardware. Intake also cross-checks each NSX SoC policy: every listed part must belong to the SoC in the catalog and have a flash profile, and the application interval must fit inside each profile's verified pack loader. The interval and the profiles' floor must equal the catalog's application window of every board fitted with a listed part (from the default boot configuration's application start up to the first image slot in that memory), and fit inside the window of every other catalog part of the SoC. Each profile's MCUCTRL base, the register offsets the worker reads and the Apollo5 secure-boot test must match the pack SVD. Hardware qualification is recorded separately for each bench board and probe. Review catalog revisions, algorithm changes and redistribution notices on each intake.
