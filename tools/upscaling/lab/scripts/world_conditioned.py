#!/usr/bin/env python3
"""Offline CPU experiment of official MapAnything camera conditioning, not warping."""
import argparse
import gc
import json
import os
from pathlib import Path
import resource
import signal
import sys
import time
import traceback

import numpy as np

import world_gpu
import world_mapanything as baseline

ROOT = baseline.ROOT
SFM = ROOT / "data/world-reconstruction/neighborhood-sfm-20261024T105006Z-18fd20d0"
PRIOR = ROOT / "data/world-reconstruction/neighborhood-prior-20261024T105045Z-a838fb2b"
COMPONENT = SFM / "neural-prior/component-0"
NAMES = ["020c1001-frame-000.png", "020c1001-frame-010.png", "020c1001-frame-016.png",
         "020c1001-frame-026.png", "04291000-frame-029.png", "04291000-frame-033.png",
         "80005041-frame-026.png", "80005041-frame-039.png"]
FLAGS = dict(memory_efficient_inference=True, minibatch_size=1, use_amp=False,
             apply_mask=False, mask_edges=False, apply_confidence_mask=False,
             ignore_calibration_inputs=False, ignore_pose_inputs=False,
             ignore_depth_inputs=True, ignore_depth_scale_inputs=True,
             ignore_pose_scale_inputs=True, use_multiview_confidence=False)


def stats(values):
    values = np.asarray(values)
    values = values[np.isfinite(values)]
    return {"count": int(values.size), "median": float(np.median(values)),
            "p90": float(np.percentile(values, 90)), "max": float(values.max())} if values.size else {"count": 0}


def cam2world(camera):
    rotation, translation = np.asarray(camera["R"]), np.asarray(camera["t"])
    pose = np.eye(4)
    pose[:3, :3], pose[:3, 3] = rotation.T, -rotation.T @ translation
    return pose


def reference_gauge(poses):
    relative = np.linalg.inv(poses[0]) @ poses
    distances = np.linalg.norm(relative[:, :3, 3], axis=1)
    factor = float(distances[distances > 1e-7].mean())
    normalized = relative.copy()
    normalized[:, :3, 3] /= factor
    return normalized, factor


def prepare_views(images, intrinsics, poses, conditioned=True):
    import torch
    sys.path.insert(0, str(baseline.SOURCE))
    from mapanything.utils.image import preprocess_inputs
    from mapanything.utils.inference import validate_input_views_for_inference
    inputs = []
    for image, calibration, pose in zip(images, intrinsics, poses):
        view = {"img": image}
        if conditioned:
            view.update(intrinsics=np.asarray(calibration, dtype=np.float32),
                        camera_poses=np.asarray(pose, dtype=np.float32),
                        is_metric_scale=torch.tensor([False]))
        inputs.append(view)
    views = preprocess_inputs(inputs, resize_mode="longest_side", size=336,
                              norm_type="dinov2", patch_size=14)
    for view in views:
        for key, value in view.items():
            if torch.is_tensor(value) and value.is_floating_point():
                view[key] = value.float()
        assert view["img"].device.type == "cpu" and tuple(view["img"].shape) == (1, 3, 252, 336)
    validate_input_views_for_inference(views)
    return views


def capture_hints(model):
    """Read-only observation hooks on this CPU model, never shared/source edits."""
    captured, restorations, handles = {}, [], []
    for name, label in [("_encode_and_fuse_ray_dirs", "rays"),
                        ("_encode_and_fuse_cam_quats_and_trans", "poses")]:
        original = getattr(model, name)
        def observe(*args, _original=original, _label=label, **kwargs):
            captured["active_geometry_config"] = dict(model.geometric_input_config)
            if _label == "poses":
                captured["reference_quaternions_xyzw"] = args[-3].detach().cpu().tolist()
                captured["reference_translations"] = args[-2].detach().cpu().tolist()
                captured["metric_flags"] = [v["is_metric_scale"].tolist() for v in args[0]]
            result = _original(*args, **kwargs)
            captured[_label + "_mask"] = args[-1].detach().cpu().tolist()
            return result
        restorations.append((name, original))
        setattr(model, name, observe)
    for name in ("cam_trans_encoder", "cam_rot_encoder"):
        def before(module, args, _name=name):
            captured[_name + "_input"] = args[0].data.detach().cpu().tolist()
        handles.append(getattr(model, name).register_forward_pre_hook(before))
    def restore():
        for name, original in restorations:
            setattr(model, name, original)
        for handle in handles:
            handle.remove()
    return captured, restore


def gauge_validation(output, input_poses, input_k):
    """Only diagnostic global gauge fit; returned predictions are never overwritten."""
    target = np.linalg.inv(input_poses[0]) @ input_poses
    predicted = np.linalg.inv(output[0]) @ output
    denominator = np.sum(predicted[:, :3, 3] ** 2)
    scale = float(np.sum(target[:, :3, 3] * predicted[:, :3, 3]) / denominator)
    if not np.isfinite(scale) or scale <= 0:
        raise ValueError("No positive camera-baseline gauge scale")
    center_errors = np.linalg.norm(scale * predicted[:, :3, 3] - target[:, :3, 3], axis=1)
    products = np.swapaxes(target[:, :3, :3], 1, 2) @ predicted[:, :3, :3]
    angle = np.degrees(np.arccos(np.clip((np.trace(products, axis1=1, axis2=2) - 1) / 2, -1, 1)))
    world_rotation = input_poses[0, :3, :3] @ output[0, :3, :3].T
    world_translation = input_poses[0, :3, 3] - scale * world_rotation @ output[0, :3, 3]
    return {"method": "First-camera rigid orientation/origin plus one positive least-squares scale from camera baselines ONLY; diagnostic, NOT official recovery or depth fit",
            "output_world_to_sfm": {"scale": scale, "rotation": world_rotation.tolist(), "translation": world_translation.tolist()},
            "center_errors_sfm": center_errors.tolist(), "center_error": stats(center_errors),
            "rotation_errors_deg": angle.tolist(), "rotation_error_deg": stats(angle),
            "input_intrinsics": input_k.tolist()}


def crossview(depth, poses, intrinsics):
    import cv2
    count, height, width = depth.shape[:3]
    yy, xx = np.mgrid[2:height-2:6, 2:width-2:6]
    pixels = np.stack([xx, yy, np.ones_like(xx)], axis=-1).reshape(-1, 3)
    pairs = []
    all_errors = []
    for i in range(count):
        z = depth[i, yy, xx, 0].reshape(-1)
        local = (pixels @ np.linalg.inv(intrinsics[i]).T) * z[:, None]
        world = local @ poses[i, :3, :3].T + poses[i, :3, 3]
        for j in range(count):
            if i == j:
                continue
            inverse = np.linalg.inv(poses[j])
            camera = world @ inverse[:3, :3].T + inverse[:3, 3]
            projected = camera @ intrinsics[j].T
            uv = projected[:, :2] / projected[:, 2:3]
            valid = np.isfinite(uv).all(1) & (camera[:, 2] > 0) & (uv[:, 0] >= 0) & (uv[:, 0] < width-1) & (uv[:, 1] >= 0) & (uv[:, 1] < height-1)
            uv = uv[valid]
            target = cv2.remap(depth[j, ..., 0], uv[:, 0].astype("float32").reshape(1, -1),
                               uv[:, 1].astype("float32").reshape(1, -1), cv2.INTER_LINEAR).ravel()
            errors = np.abs(camera[valid, 2] - target) / np.maximum(target, 1e-8)
            all_errors.extend(errors.tolist())
            pairs.append({"views": [i, j], "relative_depth": stats(errors), "in_bounds_fraction": float(valid.mean())})
    return {"pooled": stats(all_errors), "pairs": pairs,
            "limits": "Unfiltered in-bounds depth disagreement includes occlusions; pinhole-K reparameterization, not ground-truth accuracy."}


def landmark_errors(arrays, samples, cameras, points, scale):
    import cv2
    errors = {"point_id": [], "view": [], "target_depth": [], "predicted_depth_raw": [], "native_xy": []}
    by_name = {sample["sfm_image"]: i for i, sample in enumerate(samples)}
    for point in points:
        for obs in point["observations"]:
            if obs["image"] not in by_name:
                continue
            i = by_name[obs["image"]]
            camera = cameras[obs["image"]]
            target = (np.asarray(camera["R"]) @ point["xyz"] + camera["t"])[2]
            x, y = (np.asarray(obs["xy"]) + .5) * 1.05 - .5
            if target <= 0 or not (0 <= x < 335 and 0 <= y < 251):
                continue
            sampled = float(cv2.remap(arrays["depth_z"][i, ..., 0], np.array([[x]], dtype="float32"),
                                     np.array([[y]], dtype="float32"), cv2.INTER_LINEAR)[0, 0])
            for key, value in [("point_id", point["id"]), ("view", i), ("target_depth", target),
                               ("predicted_depth_raw", sampled), ("native_xy", obs["xy"])]:
                errors[key].append(value)
    result = {key: np.asarray(value) for key, value in errors.items()}
    result["relative_error"] = np.abs(scale * result["predicted_depth_raw"] - result["target_depth"]) / result["target_depth"]
    return result, {"all": stats(result["relative_error"]),
                    "landmark_id_mod5_test": stats(result["relative_error"][result["point_id"] % 5 == 0]),
                    "limits": "SfM landmarks/cameras reused as conditioning, not independent ground truth; NO depth calibration fit, only camera-baseline global gauge."}


def infer_case(model, images, native_k, input_poses, samples, cameras, points, output, conditioned):
    import torch
    from PIL import Image
    output.mkdir(exist_ok=False)
    views = prepare_views(images, native_k, input_poses, conditioned)
    calibrated = prepare_views(images, native_k, input_poses, True)
    processed_k = np.concatenate([v["intrinsics"].numpy() for v in calibrated])
    np.savez_compressed(output / "input-geometry.npz", camera_poses=input_poses, native_intrinsics=native_k,
                        intrinsics=processed_k, is_metric_scale=np.zeros(len(views), dtype=bool))
    report = {"status": "running", "mode": "train", "source_kind": "camera-conditionedMapAnything" if conditioned else "paired-unconditionedMapAnything",
              "samples": samples, "device": "cpu", "dtype": "float32", "threads": 2,
              "conditioning": "soft learned hints, NOT guaranteed constraints", "metric_input": False,
              "scale": "Raw predicted gauge; given SfM scale is arbitrary, NOT meters",
              "resolution": baseline.resolution_geometry([320, 240], [336, 252]),
              "infer_flags": FLAGS, "posthoc_warp": False}
    captured, restore = capture_hints(model)
    def alarm(signum, frame):
        raise TimeoutError("CPU forward exceeded600s")
    signal.signal(signal.SIGALRM, alarm)
    started = time.monotonic()
    signal.alarm(600)
    try:
        with torch.inference_mode():
            predictions = model.infer(views, **FLAGS)
    finally:
        signal.alarm(0)
        restore()
    report["forward_seconds"] = time.monotonic() - started
    report["captured_hints"] = captured
    expected, factor = reference_gauge(input_poses)
    report["official_input_normalization"] = {"world_to_reference": np.linalg.inv(input_poses[0]).tolist(),
                                              "mean_nonzero_baseline": factor, "normalized_poses": expected.tolist(),
                                              "output_recovery": "NONE in official infer; no hard input-camera passthrough"}
    if conditioned:
        assert all(captured["rays_mask"]) and all(captured["poses_mask"])
        np.testing.assert_allclose(captured["cam_trans_encoder_input"], expected[:, :3, 3], rtol=2e-5, atol=2e-5)
        assert not np.any(captured["metric_flags"])
    else:
        assert not any(captured["rays_mask"]) and not any(captured["poses_mask"])
    arrays = {key: np.concatenate([p[key].detach().cpu().numpy() for p in predictions])
              for key, value in predictions[0].items() if torch.is_tensor(value)}
    arrays["rgb"] = np.stack([np.asarray(image.resize((336, 252), Image.Resampling.BICUBIC)) for image in images])
    arrays["source_frames"] = np.array([s["sourceFrame"] for s in samples], dtype=np.int32)
    np.savez_compressed(output / "predictions.npz", **arrays)
    del predictions, views, calibrated
    gc.collect()
    report["finite_arrays"] = {k: bool(np.isfinite(v).all()) for k, v in arrays.items()}
    assert all(report["finite_arrays"].values())
    report["positive_depth_fraction"] = float(np.mean(arrays["depth_z"] > 0))
    gauge = gauge_validation(arrays["camera_poses"], input_poses, processed_k)
    report["camera_validation"] = gauge
    report["intrinsics_relative_focal_error"] = stats(np.abs(arrays["intrinsics"][:, [0, 1], [0, 1]] / processed_k[:, [0, 1], [0, 1]] - 1))
    report["principal_point_error_processed_px"] = stats(np.linalg.norm(arrays["intrinsics"][:, :2, 2] - processed_k[:, :2, 2], axis=1))
    scale = gauge["output_world_to_sfm"]["scale"]
    report["crossview_predicted_geometry"] = crossview(arrays["depth_z"], arrays["camera_poses"], arrays["intrinsics"])
    report["crossview_given_geometry"] = crossview(arrays["depth_z"] * scale, input_poses, processed_k)
    landmark_arrays, report["landmark_depth"] = landmark_errors(arrays, samples, cameras, points, scale)
    np.savez_compressed(output / "landmark-errors.npz", **landmark_arrays)
    report["status"] = "completed"
    report["peak_rss_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    report["artifacts"] = {p.name: {"sha256": baseline.sha256(p), "bytes": p.stat().st_size} for p in output.iterdir()}
    (output / "run.json").write_text(json.dumps(report, indent=2, allow_nan=False))
    print(json.dumps({"output": str(output), "seconds": report["forward_seconds"],
                      "camera_errors": gauge["center_error"], "rotation": gauge["rotation_error_deg"],
                      "landmark": report["landmark_depth"], "crossview_given": report["crossview_given_geometry"]["pooled"]}), flush=True)
    return report


def audit_existing(output):
    """Recompute serialized evidence without inference or changing raw predictions."""
    import cv2
    output = Path(output).resolve()
    experiment = json.loads((output / "experiment.json").read_text())
    assert experiment["status"] == "completed" and experiment["inputs_unchanged"]
    assert all(baseline.sha256(path) == digest for path, digest in experiment["input_sha256"].items())
    assert all(baseline.sha256(path) == digest for path, digest in experiment["helper_sha256"].items())
    evidence = {}
    previous_rgb = None
    for mode in ["conditioned", "unconditioned"]:
        directory = output / mode
        if not directory.exists():
            continue
        run = json.loads((directory / "run.json").read_text())
        assert run["status"] == "completed" and run["posthoc_warp"] is False
        assert all(baseline.sha256(directory / name) == meta["sha256"] for name, meta in run["artifacts"].items())
        with np.load(directory / "predictions.npz", allow_pickle=False) as archive:
            arrays = {key: archive[key] for key in archive.files}
        with np.load(directory / "input-geometry.npz", allow_pickle=False) as archive:
            inputs = {key: archive[key] for key in archive.files}
        n = len(run["samples"])
        assert arrays["depth_z"].shape == (n, 252, 336, 1)
        assert all(np.isfinite(value).all() for value in arrays.values())
        assert np.all(arrays["depth_z"] > 0) and not inputs["is_metric_scale"].any()
        assert run["captured_hints"]["rays_mask"] == [mode == "conditioned"] * n
        assert run["captured_hints"]["poses_mask"] == [mode == "conditioned"] * n
        expected, _ = reference_gauge(inputs["camera_poses"])
        if mode == "conditioned":
            np.testing.assert_allclose(run["captured_hints"]["cam_trans_encoder_input"], expected[:, :3, 3], atol=2e-5, rtol=2e-5)
        transform = np.array([[1.05, 0, .025], [0, 1.05, .025], [0, 0, 1]])
        np.testing.assert_allclose(inputs["intrinsics"], transform @ inputs["native_intrinsics"], atol=1e-4)
        if previous_rgb is not None:
            np.testing.assert_array_equal(arrays["rgb"], previous_rgb)
        previous_rgb = arrays["rgb"]
        for i, pose in enumerate(arrays["camera_poses"]):
            np.testing.assert_allclose(arrays["pts3d_cam"][i] @ pose[:3, :3].T + pose[:3, 3], arrays["pts3d"][i], atol=1e-4, rtol=1e-5)
            np.testing.assert_array_equal(arrays["pts3d_cam"][i, ..., 2:3], arrays["depth_z"][i])
        with np.load(directory / "landmark-errors.npz", allow_pickle=False) as archive:
            landmarks = {key: archive[key] for key in archive.files}
        sampled = np.empty(len(landmarks["point_id"]))
        for i in range(n):
            selected = landmarks["view"] == i
            xy = (landmarks["native_xy"][selected] + .5) * 1.05 - .5
            sampled[selected] = cv2.remap(arrays["depth_z"][i, ..., 0], xy[:, 0].astype("float32").reshape(1, -1),
                                          xy[:, 1].astype("float32").reshape(1, -1), cv2.INTER_LINEAR).ravel()
        np.testing.assert_array_equal(sampled, landmarks["predicted_depth_raw"])
        scale = run["camera_validation"]["output_world_to_sfm"]["scale"]
        errors = np.abs(sampled * scale - landmarks["target_depth"]) / landmarks["target_depth"]
        np.testing.assert_allclose(errors, landmarks["relative_error"], atol=1e-12)
        evidence[mode] = {"valid_pixels": int(np.count_nonzero(arrays["depth_z"] > 0)),
                          "camera_rotation_deg": run["camera_validation"]["rotation_error_deg"],
                          "camera_center_sfm": run["camera_validation"]["center_error"],
                          "focal_relative_error": run["intrinsics_relative_focal_error"],
                          "landmark_relative_depth": stats(errors),
                          "given_geometry_crossview": run["crossview_given_geometry"]["pooled"],
                          "predicted_geometry_crossview": run["crossview_predicted_geometry"]["pooled"]}
    source = baseline.SOURCE / "mapanything"
    return {"passed": True, "experiment_sha256": baseline.sha256(output / "experiment.json"),
            "audit_script_sha256": baseline.sha256(__file__), "cases": evidence,
            "official_source": {str(p): baseline.sha256(p) for p in [source / "models/mapanything/model.py", source / "utils/image.py", source / "utils/inference.py", source / "utils/geometry.py"]},
            "api_evidence": {"model.py:2028-2184": "infer validates and enables supplied hints with ignore_*False; outputs remain predictions",
                             "image.py:348-688": "preprocess_inputs resizes intrinsics and batches cam2world",
                             "inference.py:193-282": "K to unit rays, cam2world to quats/trans; metric flag explicitlyFalse",
                             "model.py:699-790,1056-1165": "first-camera reference gauge, mean nonzero baseline normalization, nonmetric scale embedding disabled"},
            "limits": "Given fixed K is itself a neural-inferred calibration prior, NOT externally known FOV; SfM gauge nonmetric. Soft camera conditioning is effective but does NOT preserve calibration. No camera/depth overwrite, no ground-truth or cap/body quality claim."}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, choices=[2, 8])
    parser.add_argument("--paired", action="store_true")
    parser.add_argument("--audit-run", type=Path)
    args = parser.parse_args()
    world_gpu.offline_environment()
    os.environ["CUDA_VISIBLE_DEVICES"] = ""
    import torch
    import cv2
    from PIL import Image
    assert torch.version.cuda is None, "Use the CPU-only prepared environment"
    torch.set_num_threads(2)
    torch.set_num_interop_threads(2)
    cv2.setNumThreads(2)
    if args.audit_run:
        audited = audit_existing(args.audit_run)
        (args.audit_run / "audit.json").write_text(json.dumps(audited, indent=2))
        print(json.dumps(audited, indent=2))
        return 0
    if args.count is None:
        parser.error("--count or --audit-run is required")
    torch.manual_seed(20261024)
    output = ROOT / "data/world-reconstruction" / (time.strftime("conditioned-%Y%m%dT%H%M%SZ", time.gmtime()) + f"-n{args.count}-{os.getpid()}")
    output.mkdir(exist_ok=False)
    report = {"status": "running", "source_kind": "camera-conditionedMapAnything", "script_sha256": baseline.sha256(__file__),
              "helper_sha256": {str(p): baseline.sha256(p) for p in [Path(world_gpu.__file__), Path(baseline.__file__)]},
              "output": str(output), "source_sfm": str(COMPONENT), "source_prior": str(PRIOR),
              "notes": "CPU only; no GPU calls; no downloads; source checkpoint frozen; no posthoc per-view/global-Z depth warp."}
    started = time.monotonic()
    print("Output:", output, flush=True)
    try:
        source_run = json.loads((PRIOR / "run.json").read_text())
        cameras = {c["image"]: c for c in json.loads((COMPONENT / "cameras.json").read_text())["cameras"]}
        samples_by_name = {s["sfm_image"]: s for s in source_run["samples"]}
        names = [NAMES[0], NAMES[4]] if args.count == 2 else NAMES
        samples = [{**samples_by_name[name], "file": name, "image_path": str(SFM / "images" / name)} for name in names]
        assert all(s["sourceFrame"] not in range(11, 16) and cameras[s["sfm_image"]]["role"] == "train" for s in samples)
        sources = [PRIOR / "run.json", COMPONENT / "cameras.json", COMPONENT / "points.json"] + [Path(s["image_path"]) for s in samples]
        report["input_sha256"] = {str(p): baseline.sha256(p) for p in sources}
        for sample in samples:
            assert report["input_sha256"][sample["image_path"]] == sample["sha256"] == cameras[sample["sfm_image"]]["provenance"]["sha256"]
        input_poses = np.stack([cam2world(cameras[name]) for name in names])
        native_k = np.array([cameras[name]["K"] for name in names])
        images = [Image.open(sample["image_path"]).convert("RGB") for sample in samples]
        assert all(image.size == (320, 240) for image in images)
        points = json.loads((COMPONENT / "points.json").read_text())
        model = world_gpu.load_model(report)
        assert model.device.type == "cpu" and all(p.device.type == "cpu" and p.dtype == torch.float32 for p in model.parameters())
        print("CPU strict model loaded; conditioned forward starting", len(samples), flush=True)
        report["conditioned"] = infer_case(model, images, native_k, input_poses, samples, cameras, points, output / "conditioned", True)
        if args.paired:
            gc.collect()
            report["unconditioned"] = infer_case(model, images, native_k, input_poses, samples, cameras, points, output / "unconditioned", False)
        del model
        gc.collect()
        report["inputs_unchanged"] = all(baseline.sha256(path) == digest for path, digest in report["input_sha256"].items())
        assert report["inputs_unchanged"]
        report["status"] = "completed"
    except BaseException as error:
        report.update(status="failed", error=repr(error), traceback=traceback.format_exc())
        traceback.print_exc()
    finally:
        report.update(elapsed_seconds=time.monotonic() - started, peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        (output / "experiment.json").write_text(json.dumps(report, indent=2, allow_nan=False))
    return 0 if report["status"] == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
