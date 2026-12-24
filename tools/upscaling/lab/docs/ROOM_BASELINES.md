# Neverhood Upscaling Research

> **Dated record.** Written on 2026-10-17/18, before this workspace moved into the
> main repository. Statements about what "has not been run" describe that date.
> Current status: [lab README](../README.md) and
> [restoration history](../../../../docs/RESTORATION_HISTORY.md).

Private, separate research project. Browser game: this repository (then the sibling `../neverhood`).
Do not publish or deploy `data/`, game footage, derived images, or reconstruction outputs.

## Scope And Task Split

As of 2026-10-18, this workspace owns Task 2:
[world reconstruction and HD video](../../../../docs/WORLD_3D_VIDEO.md).
Task 1, [HD backgrounds and sprites](../../../../docs/ROOM_HD_RESTORATION.md),
is independent and uses the browser project's private asset/compositor workflow.
Room restoration does not need to wait for world geometry. Within Task 2, direct
video restoration is a baseline and is not contingent on successful 3D recovery.

## Immediate Geometry Experiment

Organize original videos by location, prepare faithful inputs, and test **one** location with
[the official VGGT-Omega Space](https://huggingface.co/spaces/facebook/vggt-omega).
Omega estimates cameras/depth; it does not upscale images or automatically produce a textured mesh.
Its role here is to test whether geometry can help later consistent HD restoration.

## Run Locally

Requires Python 3 standard library, FFmpeg and ffprobe. No neural-model installation required.

```bash
python3 scripts/prepare.py
python3 scripts/prepare.py --prepare-pilot
python3 scripts/verify.py
```

Override the original project location with `--source-root /path/to/repository`.
The first command indexes all 550 unique streams / 551 logical video resources and snapshots prior measurements.
The second prepares only two measured approach shots, not the entire corpus.

Outputs per shot: lossless FFV1/MKV, H.264/MP4 preview, 25 original-resolution PNG keyframes,
and a manifest with hashes, original frame indices, source timestamps, FPS and verified output counts.
Research copies omit audio; originals remain intact. No AI upscaling, frame interpolation or cropping.
Verification compares every lossless-video RGB pixel and every selected PNG against the original decoded frames.

## What We Already Measured

- Unchanged HD fork fails Linux compilation at Windows-only `itoa`.
- Its isolated original Theora decoder decodes a real three-frame video, but reports zero frames and cannot seek/rewind. Full gameplay was not executed.
- Original 320x240 forward clips `008a0861` and `020c1001` support 44/45 screened depth points. Held-out middle-frame observations: 12/12 each within 2px.
- Two turning clips did not establish a reliable wider trajectory. Calibration, dense geometry and cross-shot alignment remain unproven.
- Exact numbers and reproducible source experiment paths are in `evidence/`. No Omega inference has been run.

## Pilot Choice

Start with **mushroom-approach / `020c1001`**, source frames 0 through 26, sampled to 25 PNGs.
It has stronger nonplanar support than the courtyard pair: 25 screened points outside the best planar warp versus 8.
Use courtyard only as a second independent test, not as additional views of the same location.
These labels describe observed shots; engine location IDs and neighboring-shot membership are not yet established.

See [GEOMETRY_PLAN.md](GEOMETRY_PLAN.md) for work gates and [OMEGA_SPACE.md](OMEGA_SPACE.md) for the inspected live interface.

## Room Graphics Baselines

Task 1 now has a CPU-only first-room experiment, separate from Omega. It uses the
scene palette, opaque background and all 12 lever resource frames, including
original frame metadata and flipped, padded runtime rasters. Requires Pillow,
NumPy and SciPy in addition to Python; no neural model or network call is used.

```bash
node ../../../scripts/prepare-room-baselines.mjs
python3 -m unittest discover -s scripts -p test_room_baselines.py -v
python3 scripts/room_baselines.py --run baseline-v1
python3 scripts/room_baselines.py --verify baseline-v1
```

Existing run names are never overwritten. Results are private in
`data/room-baselines/baseline-v1/`; open `index.html` directly in a browser.
The run contains 50 candidate PNGs, an animated four-way comparison, full-frame
contact sheets on light/dark/magenta, hashes, versions and alpha diagnostics.
Backgrounds are 2560x1920; padded lever replacements are 288x292. Variants are
nearest, bicubic RGB with nearest alpha, bicubic RGB/alpha, and bicubic RGB with
an interpolated signed-distance alpha contour. RGB edge extension avoids pulling
transparent background colors into filtered object edges.

The first run verified all PNGs and 12 animation frames. Both smoothed-mask variants
had maximum binary boundary displacement of 1 output pixel and unchanged component/
hole counts across the 12 frames. These are diagnostics relative to nearest, not
HD ground truth or automatic approval. Animation uses nominal metadata durations
(41 ms/tick, 984 ms total), not a recorded gameplay schedule; event pauses are not
simulated. Room crops include only the background and lever, not all scene layers.

### Neural And Straight-Shaft Follow-Up

`data/room-baselines/neural-v1/index.html` compares the old SDF baseline with a
lever-specific straight-shaft reconstruction, RealESRNet_x4plus, RealESRGAN_x4plus,
and GAN RGB combined with the straight-shaft alpha. Both public checkpoints ran
on all 12 frames in FP32 on CPU, not on the local GPU; no media was uploaded.
The 60 PNGs, nominal animation timing and source bindings were verified. Neural
alpha applies the RGB network to a grayscale mask; it is not native segmentation.

```bash
# Use an isolated CPU PyTorch environment; tested with torch 2.5.1+cpu.
python scripts/neural_sprite.py --download
python scripts/neural_sprite.py --run neural-v1 --frames 12
python scripts/verify_neural_sprites.py --run neural-v1
python -m unittest discover -s scripts -p 'test_*sprite.py' -v
```

The run took 78.77 seconds, peak process RSS 641600 KiB. Mean detrended boundary
RMS on the middle straight shaft was 0.7507 output pixels for old SDF, 0.2536 for
RealESRNet neural alpha, 0.2711 for GAN neural alpha and 0.0444 for fitted shaft
alpha. This measures straightness under an explicit straight-lever assumption,
not general sprite fidelity. The networks visibly change the knob and material;
full temporal quality is not approved. Official architecture equivalence passed
exactly for both checkpoints. Source URLs, hashes and code licenses are retained
privately in `data/room-baselines/models/`; no separate weight-rights clearance or
distribution permission is implied. No background neural inference was run here.

## Diverse Sprite Test Set

`data/sprite-tests/sprites-20-v1/index.html` presents 20 visually selected,
distinct animation resources, one frame each, not 20 poses of the same lever.
`contact-sheet.png` is the overview; `sprite-test-set.zip` contains the complete
private set. `inputs/` holds 20 flat native RGBA inputs for batch testing.

Each case retains the original indexed PNG, native index-zero RGBA, test RGBA,
edge-extended RGB, alpha mask, nearest 4x and bicubic 4x. The manifest records
source/palette hashes, exact frame IDs, dimensions, offsets, durations and features.
For four cases, test input additionally removes index 64 ground/shadow; this is
explicitly labeled and the native version is retained. It is not a universal
runtime transparency rule. Embedded palettes are used without edits; actual scene
palette fidelity and special rendering modes are not runtime-validated for this set.
Inputs use intrinsic unflipped frame canvases, not padded engine replacements.

The complete-animation comparison supersedes this static selection for temporal
review: `data/animation-tests/comparison-v1/index.html` contains all 20 full
sequences, 464 original frames, and 928 verified neural frames across
RealESRNet_x4plus and RealESRGAN_x4plus. Its three columns share frame index and
nominal source timing; pause, seek, frame stepping, and background controls were
browser-tested for all 20 players (1392 loaded frame images, no external requests).
This is not a claim that either independent-frame model passed temporal quality
review. Frame offsets are displayed around a fixed anchor; gameplay scripts and
event pauses are not simulated by the comparison viewer.

## Playable First-Room Pilot

The local private pack in `data/room1-hd/pack-v1/` contains two 2560x1920 backgrounds
and 1468 deduplicated runtime-key replacements from 754 neural jobs over 34 audited
resources. Frame metadata and mirrored/padded runtime surfaces are retained.
Gemini was resized from the supplied JPEG without cropping; the RealESRNet
background used bounded CPU tiling. Sprite predictions reuse completed CPU results
and resume missing jobs with bounded CUDA FP32. Per-job origins and memory settings
are recorded in `data/room1-hd/work-v1/gpu-run.json`.

```bash
python3 scripts/room_pack.py --verify
# In the browser project, enable local automatic loading:
NEVERHOOD_ROOM_PACK_DIR="$PWD/tools/upscaling/lab/data/room1-hd/pack-v1" npm run dev
```

The game presents only HD/Original and Gemini/RealESRNet selectors. Diagnostics
require `renderer-debug=1`; normal rendering avoids full parity reconstruction
on every frame. After cropped texture decoding, predictive loading and the small
cursor canvas, a headless normal-mode check measured 21.81 engine FPS in Original,
20.83 in cold HD and 21.30 in warmed HD. Median proxy work was 0.48 ms and p95
5.77 ms; the warmed sleeping cycle had zero actor cache misses. These are local
short-run measurements, not universal hardware guarantees. On-demand native parity
was exact. A separate functional DPR2 test checked waking, walking, source parity,
pointer coordinates and menu fallback while background inference was active; its
timing is not a clean performance benchmark. Native cursor pixels, animation,
hotspots and viewport clipping also passed the full renderer browser regression.
Menus and other views deliberately fall back to originals.

## Second-Room Preparation

`scripts/room2_sprites.py` prepares the source-audited Scene1002 dataset in
`data/room2-hd/baselines-v1/`: 69 requested resources, 106 capacity/state contexts,
3335 source-frame records and 2071 deduplicated neural inputs. The original
`neverhood.dat` navigation tables were decoded read-only and recorded in
`data/room2-hd/source-tables.json`; unused jump/front-back states were excluded.
Only main Klaymen has conservative normal and index64-to-zero state variants.
Ring capacities and synchronized partial-hand dependencies remain distinct.

```bash
# Resumable bounded CUDA FP32; identical first-room inputs may reuse verified predictions.
/tmp/kilo/neverhood-sr-cuda/bin/python scripts/room2_sprites.py --run
# Only after the run completes:
python3 scripts/room2_sprites.py --verify
python3 scripts/room2_sprites.py --gallery
```

The supplied Gemini image for resource `12c23307` is preserved unchanged. Its
2560x1920 RGB derivative is `data/room2-hd/baselines-v1/backgrounds/gemini.png`,
with source/output hashes and the tiny aspect adjustment recorded separately in
`backgrounds.json`. The dataset is a provisional frame-wise restoration baseline,
not approved animation quality and not yet enabled in the live second room.

The first full run completed all 2071 predictions. Its final gallery step initially
failed because static bitmaps have no animation duration counter; this was fixed
without recomputing predictions. Source hashes, output hashes, dimensions, state
metadata and the supplied background passed verification. The rebuilt gallery
passed browser checks over 106 contexts, including rings, flytrap, ladder/peek
hands and both Klaymen state variants. Only visible cards animate, with at most
four cached frame pairs per card; hidden cards release their images and backing.
Static previews use a display-only hold and never gain invented source counters.

The independent cursor study is in `data/cursor-study/index.html`; its contract
retains logical 32x32 sizing, all seven hotspots, live palettes and engine-driven
three-frame phase. No candidate cursor style has been enabled in gameplay.

```bash
python3 scripts/export_sprite_set.py --verify --name sprites-20-v1
# Reproduce into a new output directory, preserving the first export:
python3 scripts/export_sprite_set.py --selection data/sprite-tests/sprites-20-v1/selection.json --name sprites-20-v2
```

All 140 per-case PNGs, the 20 flat input copies and ZIP contents were verified.
The browser viewer loaded all 20 cases. No neural inference or upload was performed
while exporting this set; these are controlled inputs for the next comparison.
