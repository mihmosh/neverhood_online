# Research Lab

First sprite, room, cursor and video experiments, plus the world-reconstruction
pipeline. Until 2026-12-24 this was a separate, unversioned folder named
`neverhood-upscaling` beside the repository.

What was tried, what was chosen and where each direction stopped is in the
[restoration history](../../../docs/RESTORATION_HISTORY.md). Production tools live in
the neighbouring folders: [realesrnet](../realesrnet/README.md),
[gemini](../gemini/README.md), [static](../static/README.md) and
[hd-cursor](../../hd-cursor/README.md).

## Layout

| Path | Contents | In Git |
| --- | --- | --- |
| `scripts/` | Experiment code and tests | Yes |
| `evidence/` | Early geometry measurements, fork probe, original script hashes | Yes |
| `docs/` | Dated notes: [room baselines](docs/ROOM_BASELINES.md), [geometry plan](docs/GEOMETRY_PLAN.md), [Omega Space contract](docs/OMEGA_SPACE.md) | Yes |
| `data/` | Game-derived inputs, results, model weights, Python environments, about 37 GiB | **Never** |

`data/` exists only on the owner's machine and has no copy in this repository.
`git clean -x` would delete it. It contains game material: do not publish it.

## Scripts

| Prefix | Purpose |
| --- | --- |
| `prepare`, `verify`, `export_*` | Lossless inputs, backgrounds and the 390-video export |
| `room_baselines`, `neural_sprite`, `structural_sprite` | First lever comparison, classical versus neural |
| `animation_benchmark`, `compare_animations`, `gpu_sprite_smoke` | RealESRNet versus RealESRGAN on 20 full animations |
| `room_pack*`, `room2_*`, `webp_runtime_pack` | HD packs of the first two rooms |
| `*seedvr2*` | Hosted SeedVR2 probe |
| `cursor_*` | Cursor study and Blender model; maintained successor is `tools/hd-cursor` |
| `world_*` | Depth, cameras, stitching, surfaces and their viewers |

## Saved Comparisons

Open locally, under `data/`:

| Comparison | Page |
| --- | --- |
| Original / RealESRNet / RealESRGAN, 20 animations | `animation-tests/comparison-v1/index.html` |
| Original / RealESRNet / SeedVR2 3B / 7B | `aws-seedvr2-comparison-v1/analysis/index.html` |
| SeedVR2 7B, ordinary and tripled frames | `seedvr2-triplicate-v1/analysis7b/index.html` |
| Cursor variants | `cursor-study/index.html` |
| Last reconstruction, not accepted | `world-reconstruction/selected-zone-conditioned-z-review/` |

## Run The Tests

Run from this folder. No single saved environment covers everything:

```sh
# Needs torch and pycolmap. pycolmap is not in the saved environment: install it
# into a separate directory and add that directory to PYTHONPATH.
data/map-anything-gpu-py312/bin/python -m unittest discover -s scripts -p 'test_world_register.py'
# Needs open3d: test_world_tsdf, test_world_observed_support, test_webp_runtime_pack.
data/tsdf-py312/bin/python -m unittest discover -s scripts -p 'test_world_tsdf.py'
```

Many tests create temporary files in `/tmp/kilo`, which must exist. Some skip
themselves unless an environment variable points to a real result. These tests are
not part of `npm test`: they check program behaviour, not restoration quality.

## Paths And Provenance

- Saved reports contain absolute paths under the old folder. The owner's machine
  keeps a symbolic link there, so old reports and environments still resolve.
- Several Blender cursor scripts also hardcode the old folder. They were left
  unchanged and depend on that link.
- Hash-pinned video manifests name the repository as a sibling. The function
  `original_source` in `scripts/world_neighborhood.py` maps those paths.
- `evidence/original-scripts.sha256` lists every script before the move. A saved
  report's script hash should be compared with that list: scripts that located the
  repository as a sibling were edited afterwards.
