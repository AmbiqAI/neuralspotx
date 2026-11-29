# Apollo device pack intake

This optional pack project is maintained alongside NSX. It stages a local candidate wheel from a separately supplied Ambiq Apollo DFP. The base NSX wheel and its dependencies are independent. Flash integration is tracked in [#387](https://github.com/AmbiqAI/neuralspotx/issues/387).

From the repository root, with a local archive and a helia-platforms checkout containing the commit pinned in `inspect_intake.py`, run:

```sh
uv run --locked --project tools/apollo_pack python tools/apollo_pack/inspect_intake.py "$archive" "$catalog"
uv run --locked --project tools/apollo_pack python tools/apollo_pack/build_wheel.py "$archive" "$wheelhouse"
uv run --locked --project tools/apollo_pack pytest -q tools/apollo_pack
```

The report joins exact catalog names to the pack inventory. A missing or shadowed part requires review. Pack-only rows include legacy devices; NSX qualification covers Apollo3 onward. The algorithms column identifies the selected pack FLM or the built-in pyOCD target and flash region. It reports the start and length of each region. For Apollo3 Plus KBR, the intake also runs pyOCD’s flash algorithm finalizer offline. It requires the resulting workspace to fit in declared RAM and the programmable sectors to cover the complete application interval from `0xC000` through `0x1FFFFF`. Intake also cross-checks the NSX board policy against the catalog’s fitted part and requires its application interval to fit inside the verified loader range. Hardware qualification is recorded separately for each board and probe. Review catalog revisions, algorithm changes and redistribution notices on each intake.

Each candidate wheel has an adjacent `.requirements.txt` with its exact version and wheel hash. Install in a clean environment using `uv pip install --offline --no-index --find-links "$wheelhouse" --require-hashes -r "$wheel_lock"`. Pass the independently pinned **archive** digest to the accessor:

```python
from ambiq_device_packs import verified_pack

with verified_pack(expected_sha256=expected_archive_sha256) as archive:
    inspect(archive)
```

The candidate version is `0.1.0.dev0`. Public distribution requires a designated release owner, documented permission and applicable notices for both release asset and wheel. Compare the published asset and installed resource with the pinned original, then verify installation from the advertised index. CI builds synthetic fixtures only.
