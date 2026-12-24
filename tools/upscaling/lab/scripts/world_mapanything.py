#!/usr/bin/env python3
"""Private, bounded MapAnything Apache CPU experiment; no media uploads."""
import argparse
import gc
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import resource
import signal
import subprocess
import sys
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "data/map-anything-source"
REVISION = "00f9c245bbcb60522d1ed7f9e9d88462c6e3f38a"
SOURCE_REVISION = "3d10cf7a3016fc0f9bb13a071ee66c47b10be0d9"
WEIGHTS_SHA256 = "fa06c0fdccefc5048e072c85935d5789b1e36b307f3859033c17f9dcb9fd5201"
DINO_REVISION = "7764ea0f912e53c92e82eb78a2a1631e92725fc8"
PILOT = ROOT / "data/locations/mushroom-approach/020c1001"


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def select_samples(manifest, mode):
    assert len({s["file"] for s in manifest["samples"]}) == len(manifest["samples"]), "Duplicate filename"
    assert all(type(s["sourceFrame"]) is int and s["sourceFrame"] >= 0 for s in manifest["samples"])
    assert len({s["sourceFrame"] for s in manifest["samples"]}) == len(manifest["samples"]), "Duplicate sourceFrame"
    assert all(s.get("sourceClipHash") and type(s.get("sourceVideoFrame")) is int and s["sourceVideoFrame"] >= 0
               for s in manifest["samples"] if s["sourceFrame"] >= 100000), "Extra clips require original frame provenance"
    heldout = [s for s in manifest["samples"] if 11 <= s["sourceFrame"] <= 15]
    train = [s for s in manifest["samples"] if not 11 <= s["sourceFrame"] <= 15]
    assert len(train) >= 2 and len(heldout) == 5
    return ([train[0], train[-1]] if mode == "probe" else train), heldout


def test_select_samples():
    samples = [{"file": f"{i}.png", "sourceFrame": i} for i in [0, 26, 11, 12, 13, 14, 15]]
    extra = {"file": "extra.png", "sourceFrame": 100039, "sourceClipHash": "80005041", "sourceVideoFrame": 39}
    assert len(select_samples({"samples": samples}, "train")[0]) == 2
    assert select_samples({"samples": samples + [extra]}, "probe")[0] == [samples[0], extra]
    assert select_samples({"samples": samples + [extra]}, "train")[0][-1] == extra
    for invalid in [samples + [samples[0]], samples + [{**extra, "file": "0.png"}],
                    samples + [{**extra, "sourceFrame": 26}], samples[:-1], samples[1:],
                    samples + [{"file": "extra.png", "sourceFrame": 100039}]]:
        try:
            select_samples({"samples": invalid}, "train")
        except AssertionError:
            continue
        raise AssertionError("Invalid manifest accepted")


def summarize(values):
    import numpy as np
    values = np.asarray(values)
    values = values[np.isfinite(values)]
    return {"count": int(values.size), "median": float(np.median(values)),
            "p90": float(np.percentile(values, 90))} if values.size else {"count": 0}


def resolution_geometry(native_wh, processed_wh):
    width, height = processed_wh
    native_width, native_height = native_wh
    if width * native_height != height * native_width:
        raise ValueError("This no-crop pilot requires exact aspect preservation; use size336 or another multiple of56")
    sx, sy = width / native_width, height / native_height
    return {"mode": "longest_side", "patch_size": 14, "native_wh": list(native_wh),
            "processed_wh": list(processed_wh), "source_to_processed_matrix": [[sx, 0, 0], [0, sy, 0], [0, 0, 1]],
            "pixel_center_matrix": [[sx, 0, (sx - 1) / 2], [0, sy, (sy - 1) / 2], [0, 0, 1]],
            "crop": None, "interpolation": "BICUBIC" if sx >= 1 else "LANCZOS",
            "note": "Exact aspect ratio; no crop. Resize does not recover detail absent from the source."}


def diagnostics(arrays, rgb, native_wh):
    """Descriptive consistency, not an independent accuracy benchmark."""
    import cv2
    import numpy as np
    poses, intrinsics = arrays["camera_poses"], arrays["intrinsics"]
    height, width = rgb.shape[1:3]
    result = {"finite_cameras": bool(np.isfinite(poses).all() and np.isfinite(intrinsics).all()),
              "rotation_determinants": np.linalg.det(poses[:, :3, :3]).tolist(),
              "focal_lengths": intrinsics[:, [0, 1], [0, 1]].tolist(),
              "depth_positive_fraction": float(np.mean(arrays["depth_z"] > 0)),
              "interpretation": "Internal depth consistency and independent 2D feature matches; no ground truth or scene-quality acceptance implied.",
              "pairs": []}
    if not result["finite_cameras"]:
        return result
    sift = cv2.SIFT_create(nfeatures=1500)
    features = [sift.detectAndCompute(cv2.cvtColor(im, cv2.COLOR_RGB2GRAY), None) for im in rgb]
    for i, j in sorted(set([(0, len(rgb) - 1)] + [(k, k + 1) for k in range(len(rgb) - 1)])):
        world_to_camera = np.linalg.inv(poses[j])
        yy, xx = np.mgrid[0:height:4, 0:width:4]
        points = arrays["pts3d"][i, yy, xx].reshape(-1, 3)
        camera = points @ world_to_camera[:3, :3].T + world_to_camera[:3, 3]
        projected = camera @ intrinsics[j].T
        uv = projected[:, :2] / projected[:, 2:3]
        valid = np.isfinite(uv).all(1) & (camera[:, 2] > 0)
        valid &= (uv[:, 0] >= 0) & (uv[:, 0] < width - 1) & (uv[:, 1] >= 0) & (uv[:, 1] < height - 1)
        uv = uv[valid]
        target = cv2.remap(arrays["depth_z"][j, ..., 0], uv[:, 0].astype("float32").reshape(1, -1),
                           uv[:, 1].astype("float32").reshape(1, -1), cv2.INTER_LINEAR).ravel() if len(uv) else np.array([])
        relative = np.abs(camera[valid, 2] - target) / np.maximum(np.abs(target), 1e-6)
        kp1, des1 = features[i]
        kp2, des2 = features[j]
        errors, native_errors = [], []
        if des1 is not None and des2 is not None:
            pairs = cv2.BFMatcher().knnMatch(des1, des2, k=2)
            for pair in pairs:
                if len(pair) != 2 or pair[0].distance >= .75 * pair[1].distance:
                    continue
                match = pair[0]
                x, y = kp1[match.queryIdx].pt
                point = arrays["pts3d"][i, min(round(y), height - 1), min(round(x), width - 1)]
                cam = world_to_camera[:3, :3] @ point + world_to_camera[:3, 3]
                if cam[2] <= 0 or not np.isfinite(cam).all():
                    continue
                pixel = intrinsics[j] @ cam
                residual = pixel[:2] / pixel[2] - kp2[match.trainIdx].pt
                errors.append(np.linalg.norm(residual))
                native_errors.append(np.linalg.norm(residual * (np.array(native_wh) / [width, height])))
        result["pairs"].append({"views": [i, j], "depth_relative_error": summarize(relative),
                                "feature_reprojection_pixels_processed": summarize(errors),
                                "feature_reprojection_pixels_native": summarize(native_errors),
                                "in_bounds_fraction": float(np.mean(valid))})
    result["heldout"] = {"evaluated": False, "reason": "Heldout images excluded from model; no independently validated localization or novel-view renderer in this runner."}
    return result


def evaluate_existing(directory):
    """Localize untouched heldout views with disjoint fit/test feature IDs."""
    import cv2
    import numpy as np
    from PIL import Image
    cv2.setNumThreads(2)
    directory = Path(directory).resolve()
    assert directory.parent == (ROOT / "data/world-reconstruction").resolve()
    report = json.loads((directory / "run.json").read_text())
    pilot = Path(report.get("input_pilot", str(PILOT))).resolve()
    assert report["status"] == "completed" and report["mode"] == "train"
    assert sha256(directory / "predictions.npz") == report["artifacts"]["predictions.npz"]["sha256"]
    with np.load(directory / "predictions.npz", allow_pickle=False) as archive:
        arrays = {key: archive[key] for key in archive.files}
    count, height, width = arrays["rgb"].shape[:3]
    native_wh = report["resolution"]["native_wh"]
    geometry = resolution_geometry(native_wh, [width, height])
    native_scale = np.array(native_wh) / [width, height]
    assert count == len(report["samples"]) and arrays["camera_poses"].shape == (count, 4, 4)
    assert arrays["source_frames"].tolist() == [s["sourceFrame"] for s in report["samples"]]
    assert arrays["pts3d"].shape == (count, height, width, 3)
    assert all(np.isfinite(value).all() for value in arrays.values())
    assert np.isfinite(arrays["camera_poses"]).all()
    assert np.max(np.abs(np.linalg.det(arrays["camera_poses"][:, :3, :3]) - 1)) < 1e-4
    assert not set(arrays["source_frames"].tolist()) & set(range(11, 16))
    cloud = __import__("trimesh").load(directory / "pointcloud.ply", process=False)
    valid = np.isfinite(arrays["pts3d"].reshape(-1, 3)).all(1) & (arrays["depth_z"].reshape(-1) > 0)
    if report["pointcloud"]["sampling"] == "every fourth valid input pixel":
        valid &= arrays["non_ambiguous_mask"].reshape(-1).astype(bool)
        expected = arrays["pts3d"].reshape(-1, 3)[valid][::4]
    else:
        expected = arrays["pts3d"].reshape(-1, 3)[valid]
    np.testing.assert_allclose(cloud.vertices, expected, rtol=0, atol=0)
    for i, pose in enumerate(arrays["camera_poses"]):
        transformed = arrays["pts3d_cam"][i] @ pose[:3, :3].T + pose[:3, 3]
        np.testing.assert_allclose(transformed, arrays["pts3d"][i], rtol=1e-5, atol=1e-5)
        np.testing.assert_array_equal(arrays["pts3d_cam"][i, ..., 2:3], arrays["depth_z"][i])
    sift = cv2.SIFT_create(nfeatures=2000)
    features = [sift.detectAndCompute(cv2.cvtColor(im, cv2.COLOR_RGB2GRAY), None) for im in arrays["rgb"]]
    calibration = np.median(arrays["intrinsics"], axis=0).astype("float64")
    result = {"input_run": str(directory), "input_pilot": str(pilot), "input_run_sha256": sha256(directory / "run.json"),
              "script_sha256": sha256(__file__), "artifact_audit_passed": True,
              "method": "SIFT ratio0.75 to four nearest train views; one best match per heldout feature; feature_id modulo3==0 is test, rest fit. PnP RANSAC on fit only. No neural inference on heldout.",
              "intrinsics": calibration.tolist(), "intrinsics_assumption": "Fixed median training prediction, not known camera calibration or optimized heldout intrinsics",
              "limits": "Conditional heldout localization/reprojection, not ground-truth pose/depth, rendering, or metric accuracy. Unfiltered test outliers retained; no acceptance claim.",
              "frames": []}
    result["audit_checks"] = ["NPZ hash matches run", f"{count} train / {len(report['heldout'])} excluded source-frame split",
                              "all raw arrays finite", "camera rotation determinant within1e-4",
                              "PLY vertices exactly equal declared raw subset",
                              "world points match camera points and camera poses",
                              "camera Z exactly equals raw Z-depth", "disjoint fit/test heldout feature IDs"]
    result["resolution_transform"] = geometry
    resample = Image.Resampling.BICUBIC if geometry["interpolation"] == "BICUBIC" else Image.Resampling.LANCZOS
    for sample in report["heldout"]:
        assert sha256(pilot / "images" / sample["file"]) == sample["sha256"]
        rgb = np.asarray(Image.open(pilot / "images" / sample["file"]).convert("RGB").resize((width, height), resample))
        kp, des = sift.detectAndCompute(cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY), None)
        best = {}
        neighbors = np.argsort(np.abs(arrays["source_frames"] - sample["sourceFrame"]))[:4]
        if des is not None:
            for index in neighbors:
                train_kp, train_des = features[index]
                if train_des is None:
                    continue
                for pair in cv2.BFMatcher().knnMatch(des, train_des, k=2):
                    if len(pair) != 2 or pair[0].distance >= .75 * pair[1].distance:
                        continue
                    match = pair[0]
                    if match.queryIdx in best and best[match.queryIdx][0] <= match.distance:
                        continue
                    x, y = train_kp[match.trainIdx].pt
                    point = arrays["pts3d"][index, min(round(y), height - 1), min(round(x), width - 1)]
                    if np.isfinite(point).all():
                        best[match.queryIdx] = (match.distance, point, int(index))
        ids = np.array(sorted(best), dtype=np.int32)
        points = np.array([best[i][1] for i in ids], dtype="float64").reshape(-1, 3)
        pixels = np.array([kp[i].pt for i in ids], dtype="float64").reshape(-1, 2)
        test = ids % 3 == 0
        fit = ~test
        frame = {"sample": sample, "feature_ids": ids.tolist(), "fit_ids": ids[fit].tolist(),
                  "test_ids": ids[test].tolist(), "points3d": points.tolist(), "observations_processed": pixels.tolist(),
                 "train_view_indices": [best[i][2] for i in ids], "localized": False}
        if fit.sum() >= 6 and test.sum() >= 6:
            cv2.setRNGSeed(20261024)
            success, rvec, tvec, inliers = cv2.solvePnPRansac(points[fit], pixels[fit], calibration, None,
                iterationsCount=1000, reprojectionError=3.0 / native_scale[0], confidence=.999, flags=cv2.SOLVEPNP_EPNP)
            if success and inliers is not None and len(inliers) >= 6:
                rotation, _ = cv2.Rodrigues(rvec)
                camera_points = points @ rotation.T + tvec.ravel()
                projected = cv2.projectPoints(points, rvec, tvec, calibration, None)[0].reshape(-1, 2)
                errors = np.linalg.norm(projected - pixels, axis=1)
                native_errors = np.linalg.norm((projected - pixels) * native_scale, axis=1)
                frame.update({"localized": True, "world_to_camera_rotation": rotation.tolist(),
                              "world_to_camera_translation": tvec.ravel().tolist(), "fit_inliers": len(inliers),
                              "test_errors_processed": errors[test].tolist(), "test_errors_native": native_errors[test].tolist(),
                              "test_depths": camera_points[test, 2].tolist(),
                              "test_summary_native": summarize(native_errors[test]),
                              "test_rmse_native": float(np.sqrt(np.mean(native_errors[test] ** 2))),
                              "test_under3_native": float(np.mean(native_errors[test] < 3)),
                              "test_positive_depth_fraction": float(np.mean(camera_points[test, 2] > 0))})
        assert not set(frame["fit_ids"]) & set(frame["test_ids"])
        result["frames"].append(frame)
    destination = directory
    if (directory / "heldout-evaluation.json").exists():
        destination = directory / ("evaluation-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + f"-{os.getpid()}")
        destination.mkdir(exist_ok=False)
    (destination / "heldout-evaluation.json").write_text(json.dumps(result, indent=2, allow_nan=False))
    provenance = {"script_sha256": sha256(__file__), "source_revision": SOURCE_REVISION,
                  "dinov2_revision": DINO_REVISION, "checkpoint_revision": REVISION,
                  "checkpoint_sha256": WEIGHTS_SHA256,
                  "packages": {d.metadata["Name"]: d.version for d in importlib.metadata.distributions()},
                  "artifacts": {p.name: {"bytes": p.stat().st_size, "sha256": sha256(p)}
                                for p in directory.iterdir() if p.is_file() and p.name != "evaluation-provenance.json"}}
    (destination / "evaluation-provenance.json").write_text(json.dumps(provenance, indent=2))
    print(json.dumps({"artifact_audit_passed": True, "output": str(destination / "heldout-evaluation.json"),
                      "heldout": [{"sourceFrame": f["sample"]["sourceFrame"], "localized": f["localized"],
                                   "summary": f.get("test_summary_native"), "rmse": f.get("test_rmse_native")}
                                  for f in result["frames"]]}, indent=2))


def run(args, output, report):
    import numpy as np
    import torch
    from accelerate import init_empty_weights
    from huggingface_hub import hf_hub_download
    from PIL import Image
    from safetensors.torch import load_file
    sys.path.insert(0, str(SOURCE))
    from mapanything.models import MapAnything
    from mapanything.utils.image import load_images

    torch.set_num_threads(2)
    torch.set_num_interop_threads(2)
    import cv2
    cv2.setNumThreads(2)
    report["packages"] = {name: importlib.metadata.version(name) for name in
                          ["torch", "torchvision", "numpy", "uniception", "safetensors", "accelerate", "huggingface-hub"]}
    actual_revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=SOURCE, text=True).strip()
    assert actual_revision == SOURCE_REVISION, actual_revision
    report["source_revision"] = actual_revision
    report["source_diff"] = subprocess.check_output(["git", "diff", "--stat"], cwd=SOURCE, text=True)
    pilot = Path(report["input_pilot"])
    manifest_path = pilot / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    samples, heldout = select_samples(manifest, args.mode)
    report.update({"samples": samples, "heldout": heldout, "manifest_sha256": sha256(manifest_path)})
    originals = manifest.get("originals") or [{"path": manifest["sourcePath"], "sha256": manifest["source"]["sourceSHA256"]}]
    report["originals"] = [{**s, "path": str((pilot / s["path"]).resolve())} for s in originals]
    assert all(sha256(s["path"]) == s["sha256"] for s in report["originals"]), "Original hash mismatch before run"
    for sample in manifest["samples"]:
        assert sha256(pilot / "images" / sample["file"]) == sample["sha256"], sample["file"]
    cache = ROOT / "data/model-cache"
    report["stage"] = "checkpoint"
    config_path, weights_path = [Path(hf_hub_download("facebook/map-anything-apache", name, revision=REVISION,
                                    cache_dir=str(cache), token=False, local_files_only=True))
                                 for name in ("config.json", "model.safetensors")]
    report["checkpoint"] = {"repo": "facebook/map-anything-apache", "revision": REVISION,
                            "license": "Apache-2.0", "bytes": weights_path.stat().st_size,
                            "sha256": sha256(weights_path), "config_sha256": sha256(config_path)}
    assert report["checkpoint"]["sha256"] == WEIGHTS_SHA256
    config = json.loads(config_path.read_text())
    config["encoder_config"]["torch_hub_pretrained"] = False
    torch.hub.set_dir(str(cache / "torch-hub"))
    # Pin the architecture source fetched by UniCeption without changing its implementation.
    dino_revision = DINO_REVISION
    report["dinov2_revision"] = dino_revision
    original_hub_load = torch.hub.load
    def pinned_hub(repo, *positional, **kwargs):
        if repo == "facebookresearch/dinov2":
            repo += ":" + dino_revision
        return original_hub_load(repo, *positional, trust_repo=True, **kwargs)
    torch.hub.load = pinned_hub
    report["stage"] = "construct_meta_model"
    started = time.monotonic()
    try:
        with init_empty_weights():
            model = MapAnything(**config)
    finally:
        torch.hub.load = original_hub_load
    report["stage"] = "assign_mmap_weights"
    state = load_file(str(weights_path), device="cpu")
    # HF safetensors omits aliases of shared modules. Restore only identity-proven
    # aliases before strict loading, never invent missing parameter values.
    aliases = {}
    for name, parameter in model.named_parameters(remove_duplicate=False):
        aliases.setdefault(id(parameter), []).append(name)
    restored = {}
    for names in aliases.values():
        present = next((name for name in names if name in state), None)
        if present is not None:
            for name in names:
                if name not in state:
                    state[name] = state[present]
                    restored[name] = present
    report["restored_shared_parameter_aliases"] = restored
    incompatibility = model.load_state_dict(state, strict=True, assign=True)
    report["load_state"] = str(incompatibility)
    del state
    gc.collect()
    assert not any(p.is_meta for p in model.parameters())
    model.eval()
    report["load_seconds"] = time.monotonic() - started
    print("Model loaded", report["load_seconds"], "seconds", flush=True)
    paths = [str(pilot / "images" / s["file"]) for s in samples]
    views = load_images(paths, resize_mode="longest_side", size=args.size, norm_type="dinov2", patch_size=14)
    height, width = views[0]["img"].shape[-2:]
    native_wh = Image.open(paths[0]).size
    assert all(Image.open(path).size == native_wh for path in paths), "Mixed native dimensions would crop views"
    report["resolution"] = resolution_geometry(native_wh, [width, height])
    report["resolution"]["size"] = args.size
    assert all(tuple(v["img"].shape[-2:]) == (height, width) for v in views)
    print("Inference resolution", width, height, "no crop", flush=True)
    report["stage"] = "forward"
    (output / "run.json").write_text(json.dumps(report, indent=2))
    def timeout_handler(signum, frame):
        raise TimeoutError("CPU forward exceeded 600 seconds")
    signal.signal(signal.SIGALRM, timeout_handler)
    signal.alarm(600)
    started = time.monotonic()
    try:
        predictions = model.infer(views, memory_efficient_inference=True, minibatch_size=1,
                                  use_amp=False, apply_mask=False, mask_edges=False)
    finally:
        report["forward_seconds"] = time.monotonic() - started
        signal.alarm(0)
    print("Forward completed", report["forward_seconds"], "seconds", flush=True)
    keys = ["camera_poses", "intrinsics", "depth_z", "conf", "pts3d", "pts3d_cam", "non_ambiguous_mask"]
    arrays = {key: np.concatenate([p[key].detach().cpu().numpy() for p in predictions], axis=0) for key in keys}
    resample = Image.Resampling.BICUBIC if report["resolution"]["interpolation"] == "BICUBIC" else Image.Resampling.LANCZOS
    rgb = np.stack([np.asarray(Image.open(path).convert("RGB").resize((width, height), resample)) for path in paths])
    arrays["rgb"] = rgb
    arrays["source_frames"] = np.array([s["sourceFrame"] for s in samples], dtype=np.int32)
    np.savez_compressed(output / "predictions.npz", **arrays)
    del predictions, model, views
    gc.collect()
    report["stage"] = "diagnostics"
    report["finite_arrays"] = {key: bool(np.isfinite(value).all()) for key, value in arrays.items()}
    report["diagnostics"] = diagnostics(arrays, rgb, native_wh)
    import trimesh
    points = arrays["pts3d"].reshape(-1, 3)
    valid = np.isfinite(points).all(1) & (arrays["depth_z"].reshape(-1) > 0)
    cloud = trimesh.points.PointCloud(points[valid], colors=rgb.reshape(-1, 3)[valid])
    cloud.export(output / "pointcloud.ply")
    report["pointcloud"] = {"points": len(cloud.vertices), "sampling": "all finite positive-depth pixels; no confidence or ambiguity filtering", "surface_mesh": False}
    pixel_valid = valid.reshape(len(samples), height, width)
    report["dense_coverage"] = {"pixels_total": int(pixel_valid.size), "valid_pixels": int(valid.sum()),
                                "valid_fraction": float(valid.mean()), "per_view_fraction": pixel_valid.mean(axis=(1, 2)).tolist(),
                                "meaning": "Image-view depth coverage, not independent surface accuracy or unseen-scene coverage"}
    report["input_hashes_unchanged"] = all(sha256(pilot / "images" / s["file"]) == s["sha256"] for s in manifest["samples"])
    report["original_hashes_unchanged"] = all(sha256(s["path"]) == s["sha256"] for s in report["originals"])
    assert report["input_hashes_unchanged"] and report["original_hashes_unchanged"]
    report["artifacts"] = {p.name: {"sha256": sha256(p), "bytes": p.stat().st_size} for p in output.iterdir() if p.name != "run.json"}
    report["status"] = "completed"
    report["stage"] = "complete"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["probe", "train"])
    parser.add_argument("--evaluate-run", type=Path)
    parser.add_argument("--size", type=int, default=224)
    parser.add_argument("--pilot", type=Path, default=PILOT)
    args = parser.parse_args()
    for name in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS"):
        os.environ[name] = "2"
    os.environ["HF_HUB_DISABLE_IMPLICIT_TOKEN"] = "1"
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    if args.evaluate_run:
        evaluate_existing(args.evaluate_run)
        return 0
    if args.mode is None:
        parser.error("--mode or --evaluate-run is required")
    if args.size <= 0 or args.size % 14:
        parser.error("--size must be positive and divisible by14")
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    output = ROOT / "data/world-reconstruction" / f"mapanything-{args.mode}-{stamp}-{os.getpid()}"
    output.mkdir(parents=True, exist_ok=False)
    report = {"status": "running", "mode": args.mode, "started_utc": stamp, "threads": 2,
              "device": "cpu", "dtype": "float32", "script_sha256": sha256(__file__),
              "forward_budget_seconds": 600, "loading": "accelerate empty parameters + safetensors mmap + strict assign=True",
              "output": str(output), "input_pilot": str(args.pilot.resolve())}
    started = time.monotonic()
    print("Output:", output, flush=True)
    try:
        run(args, output, report)
    except BaseException as error:
        report.update({"status": "failed", "error": repr(error), "traceback": traceback.format_exc()})
        traceback.print_exc()
    finally:
        report["elapsed_seconds"] = time.monotonic() - started
        report["peak_rss_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        (output / "run.json").write_text(json.dumps(report, indent=2, allow_nan=False))
        print(json.dumps({k: report.get(k) for k in ["status", "stage", "forward_seconds", "peak_rss_kib", "error", "output"]}), flush=True)
    return 0 if report["status"] == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
