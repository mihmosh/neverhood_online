# Restoration History

What was tried for the HD version, what was chosen, what was dropped and where each
direction stopped. Reconstructed on 2026-12-24 from the project's working-session
logs, saved reports, stored result files and Git history. Times are UTC.

"Selected" means the owner chose it. "Technically verified" means files, hashes,
dimensions and timing were checked, not that the picture was approved.

## Status

| Direction | Method | State |
| --- | --- | --- |
| Browser game | ScummVM compiled to WebAssembly | Public |
| Sprite animation | RealESRNet_x4plus, frame by frame | Selected; 4458 images; flicker unsolved |
| Room backgrounds | Gemini Nano Banana 2.1, strict preservation prompt | Selected; 150 originals covered; used in the demo |
| Static layers and props | Image-guided contours | Partial; needs review |
| Cursor | Modelled in Blender | All 7 shapes, 21 sprites |
| Game movies | SeedVR2 7B | **Incomplete:** 481 of 550 videos, 29% of frames; not approved |
| World reconstruction | MapAnything, structure from motion, multi-view stereo | **Not accepted** |

## Timeline

| Date | Event |
| --- | --- |
| 10-16 | Installer unpacked, original game confirmed in ScummVM, browser version built and published |
| 10-17 | 8192 frames and 551 video resources cataloged; existing 4K fork audited; first two-view geometry tests |
| 10-18 | Classical and neural sprite baselines; 20-animation comparison; first HD room in the game; cursor modelled in Blender |
| 10-19 | Two-room HD demo published |
| 10-21 | SeedVR2 tested and rejected for sprites; all animations and backgrounds processed; full-game demo with room streaming published; movie batch started |
| 10-22 | Movie batch stopped at the end of its second window |
| 10-24 to 10-25 | World reconstruction attempted and not accepted |

## Sprite Animation

1. **Classical scaling** of a 12-frame lever left visible stair steps. The owner
   rejected it as pointless without a neural network.
2. **RealESRNet_x4plus and RealESRGAN_x4plus** were run on 20 complete animations,
   464 frames each. RealESRNet was smoother; the GAN emphasised texture. The owner
   saw no clear winner and leaned towards RealESRNet.
3. **In the game** the owner found that frame-by-frame results flicker, and asked to
   process animation as video in future.
4. **SeedVR2** was tested on one 32-frame character animation. Hosted 3B worked. Two
   hosted 7B services failed: one ran out of memory, one lacked a video dependency.
   Both sizes then ran on an AWS L4.
5. **Ghosting:** SeedVR2 mixed the next pose into the current frame. The input video
   was ruled out as the cause; the ghost was already in the raw model output.
6. **Tripled frames**, the owner's idea: repeat each frame three times and keep the
   middle result. The measured ghost fell from 8.24 to 4.85 for 3B and from 16.82 to
   2.36 for 7B. It did not disappear, and stability on held poses did not improve.
7. **Decision, 10-21 09:12:** after RealESRNet was added to the same comparison, the
   owner chose it for every animation.
8. **Full batch:** 6813 physical frames became 4458 unique images in 617 seconds.
   Transparency masks are not sent through the network; they are enlarged with nearest
   neighbour and stay binary.

The choice was one method for all animations. No per-animation selection file was
found. SeedVR2 was compared on that one animation, not on the 20-animation set.

Details: [RealESRNet handoff](../tools/upscaling/realesrnet/HANDOFF.md),
[ghosting investigation](../tools/upscaling/realesrnet/benchmarks/issues/seedvr2-temporal-ghosting.md).

## Room Backgrounds

- Sixteen trial images compared Nano Banana 2.1 with Gemini 3 Pro Image, two prompts,
  and runs with and without backstage photographs. The photographs shifted colour and
  shapes, so they were dropped. Pixel error was a poor judge: the best score belonged
  to an image that had changed an object.
- The selected policy is Nano Banana 2.1, the strict preservation prompt and the
  original image alone.
- 150 unique original views and palette states have results. These are not 150 rooms.
- The model returns 2400x1792, not the 2560x1920 the game needs, so an explicit resize
  is part of the pipeline.
- Review exports from 10-21 are kept privately. The owner's last export has 149
  approved, 4 to rework and 23 undecided entries. Entries are candidate versions, not
  rooms.

Details: [Gemini handoff](../tools/upscaling/gemini/README.md).

## Cursor

An inflated silhouette and separately fitted frames were both rejected. The accepted
model is a rounded clay cone with a tapering tail and one shared shape for all frames.
It was extended to 7 shapes with 3 frames each. The tail swing is authored, not
recovered from the original.

Details: [HD cursor](../tools/hd-cursor/README.md).

## Game Movies

The corpus is 550 unique videos, 55,270 frames, 66.6 minutes. A subset of 390 was
exported for research with lossless masters and previews.

- **Topaz**, run by the owner on Replicate, is the embedded study on the demo page.
  Colour and texture drift, and lens flares are handled poorly.
- **SeedVR2 7B pilot:** two 49-frame clips, about three minutes of inference each. The
  written review found duplicated edges and altered texture, and advised against
  processing everything.
- **Full batch:** the owner requested it after viewing the pilot. It ran shortest
  videos first, in 12-hour windows.
- **Where it stopped:** 481 videos and 16,055 frames were complete when the second
  window ended on 10-22. The cloud login had expired, so the third was never started.
  Of the other 69, one failed its audio check, one was cut off and 67 had not started.
- **State on 2026-12-24:** the 481 masters, previews and manifests are present in
  private storage. The worker used for the batch no longer exists. Their visual quality
  has not been reviewed.

No restored movie is used in the game. FlashVSR, BasicVSR++ and Upscale-A-Video were
considered and their sources saved; no run of any of them was found.

Details: [movie tools](../tools/upscaling/realesrnet/experiments/seedvr2/README.md#game-movie-pilot).

## World Reconstruction

The goal was one continuous model of the area outside the second room, from 34 videos
the owner selected. VGGT-Omega was planned but never run: its weights needed access
approval.

| Attempt | Result |
| --- | --- |
| Classical stereo, one clip | 16-19% of the held-out images covered |
| MapAnything surface, one clip | About 95% covered, but holes from the side |
| Whole-game run | Stopped by the owner in favour of one area |
| Automatic stitching of 34 videos | 21 separate pieces |
| Joint camera solution | One cloud from all 34 videos; 41 of 68 held-out frames passed |
| Screenshots of that cloud | Torn, stretched fragments; not a recognisable place |
| Later dense attempts | 20, then 14, then 11 of 34 held-out frames passed |

One cause of doubled objects was demonstrated: two almost identical views (98.39% of
pixels) were assigned camera rotations 11.42 degrees apart. Correcting cameras fixed
those pairs, not the whole scene. The last free-view check still showed repeated walls,
gaps and detached pieces. Passing held-out frames did not predict a usable model, so
look at the scene from new angles before trusting a score.

Details: [task definition](WORLD_3D_VIDEO.md), [lab](../tools/upscaling/lab/README.md).

## Game Integration

- The first HD room was drawn over the unchanged engine, with originals as fallback.
- WebP at quality 90 reduced the two-room pack from 1155 to 94 MiB. The full-game
  release later used lossless PNG archives per room.
- Room streaming reduced the original data needed before the first HD frame from
  638 MB to 22.7 MB.
- A full playthrough has not been verified.

Details: [architecture](ARCHITECTURE.md), [deployment](DEPLOYMENT.md).

## Open Problems

1. **Flicker in sprite animation.** No tested method solves it. Aligning and averaging
   neighbouring frames before scaling, and training on clay textures, were not found
   among the experiments.
2. **Movies.** Judge the finished 481 before paying for the remaining 71% of frames.
3. **Coverage.** Not every palette, state and layer has a verified HD replacement.
4. **World model.** Camera consistency across videos is unsolved.

A fair test of a new animation method should reuse the 20-animation set. For movies,
reuse the two pilot clips, so results compare directly with SeedVR2.

## Where The Evidence Is

| Evidence | Location | In Git |
| --- | --- | --- |
| Lab data and comparison pages | `tools/upscaling/lab/data/` | No |
| Animation batch, background reviews, cloud records | `private-assets/upscaling/` | No |
| Movie pilot and batch records | `private-research/video-pilot/`, `private-research/video-bulk/` | No |
| Finished movie files | Private S3, prefix recorded in the batch records | No |
| Working-session logs | Owner's machine | No |
