# Work Plan

> **Dated record.** Written on 2026-10-17/18, before this workspace moved into the
> main repository. Statements about what "has not been run" describe that date.
> Current status: [lab README](../README.md) and
> [restoration history](../../../../docs/RESTORATION_HISTORY.md).

## Scope

This is Task 2, [world reconstruction and HD video](../../../../docs/WORLD_3D_VIDEO.md).
The separate [room backgrounds/sprites task](../../../../docs/ROOM_HD_RESTORATION.md)
does not depend on geometry. The numbered steps below describe the geometry pilot;
they are not a prerequisite for all image or video restoration experiments.

## 1. Preserve And Convert

Inventory all source videos with logical aliases, SHA-256, dimensions, rational FPS, exact frame counts and timestamps.
Keep originals immutable. Use FFV1/MKV for lossless working video, MP4 for viewing, and native PNGs for Omega.
Convert the pilot first; batch-convert the rest only when needed. Preserve audio separately before any restoration delivery.

## 2. Establish Location Groups

Generate contact sheets covering the beginning/middle/end of every shot.
Combine visual inspection with the original engine navigation/resource tables to establish actual location IDs.
Record each association's evidence and confidence; retain unresolved videos in `unassigned`.
Distinguish room/location, camera direction, world state, actor motion, transition, cinematic and non-gameplay footage.
Do not group by neighboring hashes or assume every shot within a room shares visible geometry.
Keep existing aliases and connections between location groups rather than duplicating source blobs.

Current inventory is complete, but only two provisional shot groups are assigned. This is not a completed all-location map.

## 3. One-Location Omega Test

Use the prepared mushroom approach: 25 PNGs, original 320x240, chronological order.
Check the live Space input path and license before submitting. Uploading sends proprietary source-derived imagery to a third-party service;
the user must explicitly approve that transfer. Do not treat a public Space as private local processing.
Use images to avoid the video uploader's sampling changing our selected source frames.
Do not mix the courtyard, moving characters, different world states, or unrelated camera segments into this run.
Record Space revision, exact input hashes/order, settings, preprocessing, timestamp, runtime/errors and download every available result.
The Space uses a different deployment revision from the previously audited upstream model repository.

## 4. Decide From Output

Pass only if camera order/motion matches the source and static surfaces form coherent depth without repeated/ghost structures.
Compare against the measured CPU geometry and project landmarks into a held-out source image where export permits it.
Record uncertainty if only a GLB point visualization is exported; do not claim a textured mesh or quantitative pose validation without supporting data.
Wrong camera trajectory or collapsed depth means failure even if the preview looks attractive.
On failure: stop expansion, inspect calibration/overlap, then compare with local sparse SfM before trying more models.
On success: add neighboring same-location shots using recorded overlap, then assess whether geometry actually improves consistent 2D HD reconstruction.

## 5. Video Restoration And Geometry Comparison

Room still/layer and sprite restoration belongs to Task 1 and may proceed independently.
Establish a direct temporally consistent video-restoration baseline without requiring 3D.
Only after geometry passes, compare a geometry-guided candidate on the same shot against
that baseline. A geometry pass alone does not establish useful HD video restoration.
Preserve silhouettes, palette context, transparency, frame count, timing and gameplay event alignment.
Use native inputs for geometry before testing whether upscaled inputs help; invented detail must not become geometric evidence.
Heavy restoration/model evaluation belongs on the planned 3090/L4 environment, not the local 4GB GPU.
Keep restored assets private and integrate into the browser only after a small reviewed pack passes visual/gameplay tests.
