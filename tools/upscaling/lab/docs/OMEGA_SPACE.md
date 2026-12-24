# VGGT-Omega Space: One-Location Pilot

Verified read-only on **2026-10-17 UTC**, against public Space revision `2597ec6a276ea34d26206087a511f517e2a0024f`. No assets uploaded, inference invoked, or credentials accessed. This is a 3D reconstruction experiment, **not a video upscaler**.

## Availability

Hugging Face metadata reported public, ungated, enabled, `RUNNING`, one replica on `zero-a10g`, with its domain `READY`. The live Gradio API description responded. This verifies metadata/API availability, not a successful GPU inference run. Queue capacity is 20; shared ZeroGPU quotas, waiting, runtime failures, or memory limits may still prevent a run. No service-level guarantee or measured capacity is established here.

## Accepted Inputs and Limits

| Item | Verified contract |
| --- | --- |
| Images | **Upload Images** accepts multiple individual files (`gr.File(file_count="multiple")`), with no extension allowlist. Actual model inputs must decode through Pillow as images; native PNG or ordinary JPEG is suitable. The unrestricted picker is not evidence that PDFs, ZIPs, folders, or arbitrary files work. No archive extraction is implemented. |
| Video | **Upload Video** accepts one Gradio video, decoded with OpenCV `VideoCapture`; shipped examples are MP4. Actual codec/container support depends on Gradio/OpenCV; no exhaustive supported-format list or AVI/SMK guarantee is supplied. Audio is not used by reconstruction. |
| Mixed input | Both widgets can be populated and their frames combined, but use **images only** for this pilot. Files are copied by basename, so duplicate names, including names colliding with video-generated frames, can overwrite each other. |
| Order | Inference reads every file in `images/`, sorted lexicographically. Give frames unique zero-padded names such as `000001.png`; selection order is not authoritative. |
| Video sampling | UI default **1.0 FPS**, range **0.5-2.0**, step **0.1**. The handler saves frame zero, then every `max(round(source_fps / requested_fps), 1)` frames, using source FPS 1 if unavailable and clamping the requested value to at least 0.1 internally. This is approximate sampling, not an exact timestamp sampler. |
| Maximum views | **No explicit input-view cap, subsampling cap, or batching is implemented in app.py.** Every saved frame enters one model call. There is no verified safe maximum. Long videos can create far too many views even at 1 FPS. |
| Model preprocessing | Fixed `image_resolution=512`, default `balanced` mode: roughly 512 squared pixels per view, not necessarily a 512-pixel longest edge. Dimensions are multiples of 16; extreme width/height ratios outside 0.5-2.0 are center-cropped. RGBA is composited on white, then RGB; differing shapes are padded with white. Native inputs will still be resized internally. |

The read-only API schema lists `/update_gallery_on_upload` (also `_1` and `_2`) with `(input_video, input_images, video_sample_fps=1.0)`, returning viewer reset, server target directory, preview gallery, and status. `/gradio_demo` takes `(target_dir, conf_thres, mask_black_bg, mask_white_bg, show_cam, mask_sky, max_points_k)` and returns GLB FileData plus status. `/update_visualization` takes the same visualization parameters and returns GLB plus status without model inference. These are descriptions, not requests executed during this inspection; a client would need uploaded server files and the returned target directory, not a local directory path. Live schema/UI confidence default is **50**, despite the Python function signature default of 20.

## Recommended Pilot and Exact UI Steps

1. Locally select **25 native-resolution PNG keyframes** from a single connected location with overlapping static scenery and genuinely different camera positions. Expand toward **50** only after a successful, useful first run. These are conservative pilot targets, not official capacity guarantees. Do not mix unrelated rooms, hard cuts, fades, near-duplicate frames, or character-only action. Prefer clean frames without moving characters and without added sharpening or AI detail.
2. Use unique zero-padded basenames, preserve aspect ratio, and retain local source/frame mapping. Do not pre-upscale: invented detail cannot recover missing geometry. A fixed-camera animation, pure pan, or strongly stylized/pre-rendered scene may not provide sufficient consistent parallax, even with 50 frames.
3. Open <https://huggingface.co/spaces/facebook/vggt-omega>. Use **Clear** if previous inputs remain. Leave **Upload Video** empty and choose all pilot PNGs in **Upload Images**. Upload already transfers data to the external service, before Reconstruct.
4. Wait for **Preview** and the status **Upload complete. Click Reconstruct.** Check count, ordering, and that every frame belongs to the same location. **Video Sampling FPS** is irrelevant for images; leave it at 1.0. Changing input or sampling creates a new upload working directory and resets the reconstruction viewer, so finish input changes first.
5. Set **Confidence Threshold (%) = 50**, **Max Points (K points) = 1000**, **Show Camera = on**. Leave **Filter Sky**, **Filter Black Background**, and **Filter White Background** off: clay scenery, dark interiors, or bright walls can be incorrectly removed.
6. Click **Reconstruct** once; wait for **Reconstruction complete: N frames.** Inspect the point cloud and camera markers by rotating, panning, and zooming. Download the GLB using the viewer's download control and retain the input list, revision, settings, and observations locally.
7. If too sparse, set confidence to **20** and click **Update Visual**. If too noisy, raise confidence, e.g. to **70**, then **Update Visual**. Keep the point cap at 1000 initially; 500 can ease viewer load. Update Visual reuses saved predictions, whereas Reconstruct reruns inference. Do not change inputs between these comparisons.
8. Accept only if overlapping walls and landmarks align across views and the camera arrangement is plausible, without duplicated/floating scene layers or severe warping. Record failure honestly; a plausible-looking individual view is not proof of reusable geometry. Only expand toward 50 views if the first run passes this check and resources permit it.

## Output Interpretation

- The downloadable **GLB contains a colored point cloud and optional camera-marker meshes**, not a textured surface reconstruction, production mesh, restored frame sequence, or HD video. Geometry and camera poses are estimates; do not assume metric scale or game-engine coordinates.
- The server also saves `predictions.npz`, including predictions and derived extrinsic/intrinsic matrices and depth-unprojected world points. The inspected UI/API returns the GLB, **not a dedicated NPZ download**. Do not promise raw depth/pose downloads from this UI or probe private server paths.
- **Confidence Threshold (%) is a percentile cutoff of confidence values**, not a calibrated probability: 50 rejects values below the median before other filtering; 20 retains more. App handlers clamp it to at least 3 even though the slider starts at 2. Default visualization also rejects depth discontinuities, with relative-depth threshold 0.03.
- **Max Points** defaults to 1000 K = **1,000,000 exported points**, range 500-10000 K in steps of 500 K. It deterministically subsamples the filtered cloud; it does **not** reduce input images, inference resolution, or inference GPU memory. Empty filtering can produce a placeholder single white point, not successful reconstruction.

## Privacy and Licensing

Uploads, decoded frames, predictions, and GLBs are processed/stored on an external Hugging Face-hosted public demo in the US region according to Space metadata. A public Space does not establish that every upload is automatically published in its Git repository, but it is **not a confidentiality guarantee**. The app creates timestamped `demo_outputs/` directories; no application-level deletion, retention period, per-user access-control check, or privacy promise is implemented in the inspected source. **Clear resets UI components; it does not delete those directories.** Do not upload confidential material or assume guaranteed deletion. Hosting/cache behavior and operator access require separate policy review.

The Space is under **FAIR Noncommercial Research License v1**, not a permissive commercial-use license. Section 1.b.i explicitly restricts **both Research Materials and their outputs/results** to Noncommercial Research Uses. Research publication requires acknowledgment; redistribution of Research Materials/derivatives requires the agreement, and the incorporated acceptable-use policy also applies. Treat this pilot as noncommercial research only, not authorization to ship its outputs in a commercial remaster. Independently establish rights to upload/process the original game imagery and distribute derivatives; using the demo does not grant those rights. This is an operational caution, not legal advice.

## Primary Sources

- Space and UI: <https://huggingface.co/spaces/facebook/vggt-omega>
- Availability metadata: <https://huggingface.co/api/spaces/facebook/vggt-omega>
- Live API description (GET only inspected): <https://facebook-vggt-omega.hf.space/gradio_api/info>
- Pinned app contract: <https://huggingface.co/spaces/facebook/vggt-omega/blob/2597ec6a276ea34d26206087a511f517e2a0024f/app.py>
- Pinned preprocessing: <https://huggingface.co/spaces/facebook/vggt-omega/blob/2597ec6a276ea34d26206087a511f517e2a0024f/vggt_omega/utils/load_fn.py>
- Pinned visualization: <https://huggingface.co/spaces/facebook/vggt-omega/blob/2597ec6a276ea34d26206087a511f517e2a0024f/visual_util.py>
- Pinned license and acceptable-use policy: <https://huggingface.co/spaces/facebook/vggt-omega/blob/2597ec6a276ea34d26206087a511f517e2a0024f/LICENSE>
- Upstream project: <https://github.com/facebookresearch/vggt-omega>; checkpoint: <https://huggingface.co/facebook/VGGT-Omega>
