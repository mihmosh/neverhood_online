#!/usr/bin/env python3
"""Offline bounded MapAnything inference and paired CPU/CUDA validation."""
import argparse
import gc
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import resource
import shutil
import subprocess
import sys
import time
import traceback
import uuid

import world_mapanything as baseline

ROOT = baseline.ROOT
MIN_FREE = 12 * 1024**3
THRESHOLDS = {"depth_relative_median": .01, "depth_relative_p95": .03,
              "rotation_degrees_max": 1., "focal_relative_max": .02,
              "translation_relative_max": .03}


def offline_environment():
    for key in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS"):
        os.environ[key] = "2"
    os.environ.update(HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1",
                      HF_HUB_DISABLE_IMPLICIT_TOKEN="1", PYTHONDONTWRITEBYTECODE="1")


def disk_guard():
    free = shutil.disk_usage(ROOT).free
    if free < MIN_FREE:
        raise RuntimeError(f"Disk guard: {free} bytes free, require {MIN_FREE}")
    return free


def load_model(report):
    """Strict mmap CPU load, with only the pinned local DINO architecture allowed."""
    import torch
    from accelerate import init_empty_weights
    from huggingface_hub import hf_hub_download
    from safetensors.torch import load_file
    sys.path.insert(0, str(baseline.SOURCE))
    from mapanything.models import MapAnything

    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=baseline.SOURCE, text=True).strip()
    diff = subprocess.check_output(["git", "diff", "--stat"], cwd=baseline.SOURCE, text=True)
    assert revision == baseline.SOURCE_REVISION and not diff, "Unexpected official source revision/diff"
    report.update(source_revision=revision, source_diff=diff, dinov2_revision=baseline.DINO_REVISION)
    cache = ROOT / "data/model-cache"
    config_path, weights_path = [Path(hf_hub_download(
        "facebook/map-anything-apache", name, revision=baseline.REVISION,
        cache_dir=str(cache), token=False, local_files_only=True))
        for name in ("config.json", "model.safetensors")]
    checkpoint = {"repo": "facebook/map-anything-apache", "revision": baseline.REVISION,
                  "license": "Apache-2.0", "bytes": weights_path.stat().st_size,
                  "sha256": baseline.sha256(weights_path), "config_sha256": baseline.sha256(config_path)}
    assert checkpoint["sha256"] == baseline.WEIGHTS_SHA256
    report["checkpoint"] = checkpoint
    config = json.loads(config_path.read_text())
    config["encoder_config"]["torch_hub_pretrained"] = False
    dino = cache / "torch-hub" / ("facebookresearch_dinov2_" + baseline.DINO_REVISION)
    assert (dino / "hubconf.py").is_file(), "Pinned local DINO source unavailable"
    report["dino_local_path"] = str(dino)
    report["dino_hubconf_sha256"] = baseline.sha256(dino / "hubconf.py")
    original = torch.hub.load

    def local_hub(repo, *args, **kwargs):
        if repo != "facebookresearch/dinov2":
            raise RuntimeError(f"Unexpected Torch Hub repository: {repo}")
        assert kwargs.get("pretrained") is False, "No encoder checkpoint fetch permitted"
        kwargs.pop("trust_repo", None)
        kwargs["source"] = "local"
        return original(str(dino), *args, **kwargs)

    started = time.monotonic()
    torch.hub.load = local_hub
    try:
        with init_empty_weights():
            model = MapAnything(**config)
    finally:
        torch.hub.load = original
    state = load_file(str(weights_path), device="cpu")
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
    report["load_state"] = str(model.load_state_dict(state, strict=True, assign=True))
    del state
    gc.collect()
    assert not any(p.is_meta for p in model.parameters())
    model.eval().requires_grad_(False)
    report["load_seconds"] = time.monotonic() - started
    return model


def configure_gpu(model, report, selective_fp16=False):
    """Leave the CUDA FP32 shell resident; offload only unique invoked blocks."""
    import torch
    from accelerate import cpu_offload
    device = torch.device("cuda:0")
    groups = [(model.encoder.model, "blocks"), (model.info_sharing, "self_attention_blocks")]
    saved = [(parent, name, getattr(parent, name)) for parent, name in groups]
    blocks = list({id(block): block for _, _, group in saved for block in group}.values())
    block_parameters = {id(p) for block in blocks for p in block.parameters()}
    shell_bytes = sum(p.numel() * p.element_size() for p in model.parameters() if id(p) not in block_parameters)
    free, total = torch.cuda.mem_get_info()
    if shell_bytes + 512 * 1024**2 > free:
        raise RuntimeError(f"Insufficient CUDA shell budget: shell={shell_bytes}, free={free}")
    # Removing block containers prevents accidentally moving the FP32 checkpoint in full.
    try:
        for parent, name, _ in saved:
            setattr(parent, name, torch.nn.ModuleList())
        model.to(device)
    finally:
        for parent, name, group in saved:
            setattr(parent, name, group)
    for block in blocks:
        if selective_fp16:
            for module in block.modules():
                if isinstance(module, torch.nn.Linear):
                    module.half()
        cpu_offload(block, execution_device=device, offload_buffers=False,
                    preload_module_classes=[type(block).__name__])

    original_fuse = model._encode_and_fuse_optional_geometric_inputs
    def fuse_fp32(views, features):
        return original_fuse(views, [x.float() for x in features])
    model._encode_and_fuse_optional_geometric_inputs = fuse_fp32
    original_head = model.downstream_head
    def head_fp32(dense_head_inputs, scale_head_inputs, img_shape, **kwargs):
        dense = ([x.float() for x in dense_head_inputs] if isinstance(dense_head_inputs, (list, tuple))
                 else dense_head_inputs.float())
        return original_head(dense, scale_head_inputs.float(), img_shape, **kwargs)
    model.downstream_head = head_fp32
    assert next(model.parameters()) is model.scale_token
    assert model.device == device and model.scale_token.dtype == torch.float32
    assert all(p.is_meta for block in blocks for p in block.parameters())
    report["gpu"] = {"name": torch.cuda.get_device_name(), "compute_capability": list(torch.cuda.get_device_capability()),
                     "cuda_runtime": torch.version.cuda, "total_bytes": total, "free_before_bytes": free,
                     "resident_shell_parameter_bytes": shell_bytes, "unique_offloaded_blocks": len(blocks),
                     "block_weight_precision": "linear_fp16" if selective_fp16 else "fp32",
                     "scale_token_device": str(model.scale_token.device), "scale_token_dtype": str(model.scale_token.dtype),
                     "offload": "unique invoked transformer blocks; preload root block class; CPU backing weights",
                     "sdpa": "EFFICIENT_ATTENTION", "geometry_and_heads": "FP32 weights and input casts"}
    return model


def load_gpu_model(selective_fp16=False):
    """Reusable resident model API; never starts any all-game job."""
    import torch
    import cv2
    offline_environment()
    disk_guard()
    torch.set_num_threads(2)
    cv2.setNumThreads(2)
    torch.backends.cudnn.benchmark = False
    report = {"packages": {d.metadata["Name"]: d.version for d in importlib.metadata.distributions()},
              "script_sha256": baseline.sha256(__file__), "cpu_helper_sha256": baseline.sha256(baseline.__file__)}
    model = configure_gpu(load_model(report), report, selective_fp16)
    return model, report


def infer_window(model, paths, size=336, precision="amp-fp16", max_views=8):
    """Infer one explicitly ordered window (including singleton held frames)."""
    import numpy as np
    import torch
    from PIL import Image
    from torch.nn.attention import SDPBackend, sdpa_kernel
    from mapanything.utils.image import load_images
    if not 1 <= len(paths) <= max_views or not 1 <= max_views <= 8:
        raise ValueError("Window must contain 1..max_views ordered images; max_views<=8")
    if size <= 0 or size % 14:
        raise ValueError("Size must be positive and divisible by14")
    if precision not in ("amp-fp16", "fp32"):
        raise ValueError("Unsupported precision")
    paths = list(map(str, paths))
    native_sizes = []
    for path in paths:
        with Image.open(path) as image:
            native_sizes.append(image.size)
    native_wh = native_sizes[0]
    if any(shape != native_wh for shape in native_sizes):
        raise ValueError("Mixed native dimensions require separate windows")
    views = load_images(paths, resize_mode="longest_side", size=size, norm_type="dinov2", patch_size=14)
    height, width = views[0]["img"].shape[-2:]
    geometry = baseline.resolution_geometry(native_wh, [width, height])
    geometry["size"] = size
    preprocessing_hashes = [hashlib.sha256(v["img"].numpy().tobytes()).hexdigest() for v in views]
    cuda = model.device.type == "cuda"
    if cuda:
        torch.cuda.synchronize()
        torch.cuda.reset_peak_memory_stats()
    started = time.monotonic()
    with torch.inference_mode():
        if cuda:
            with sdpa_kernel(SDPBackend.EFFICIENT_ATTENTION):
                predictions = model.infer(views, memory_efficient_inference=True, minibatch_size=1,
                    use_amp=precision == "amp-fp16", amp_dtype="fp16", apply_mask=False,
                    mask_edges=False, use_multiview_confidence=False)
            torch.cuda.synchronize()
        else:
            predictions = model.infer(views, memory_efficient_inference=True, minibatch_size=1,
                                      use_amp=False, apply_mask=False, mask_edges=False)
    metrics = {"forward_seconds": time.monotonic() - started}
    if cuda:
        metrics.update(cuda_peak_allocated_bytes=torch.cuda.max_memory_allocated(),
                       cuda_peak_reserved_bytes=torch.cuda.max_memory_reserved(),
                       cuda_free_after_bytes=torch.cuda.mem_get_info()[0])
    keys = sorted(key for key, value in predictions[0].items() if torch.is_tensor(value))
    arrays = {key: np.concatenate([p[key].detach().cpu().numpy() for p in predictions], axis=0) for key in keys}
    resample = Image.Resampling.BICUBIC if geometry["interpolation"] == "BICUBIC" else Image.Resampling.LANCZOS
    rgb = []
    for path in paths:
        with Image.open(path) as image:
            rgb.append(np.asarray(image.convert("RGB").resize((width, height), resample)))
    arrays["rgb"] = np.stack(rgb)
    del predictions, views
    if cuda:
        torch.cuda.empty_cache()
    metrics.update(resolution=geometry, preprocessing_sha256=preprocessing_hashes)
    return arrays, metrics


def distribution(values):
    import numpy as np
    values = np.asarray(values)
    if not np.isfinite(values).all():
        raise ValueError("Nonfinite comparison values")
    return {"median": float(np.median(values)), "p95": float(np.percentile(values, 95)),
            "p99": float(np.percentile(values, 99)), "max": float(np.max(values))}


def compare_arrays(candidate, reference):
    import numpy as np
    from scipy.spatial.transform import Rotation
    for key in ("source_frames", "rgb"):
        np.testing.assert_array_equal(candidate[key], reference[key])
    for key in set(candidate) & set(reference):
        assert candidate[key].shape == reference[key].shape, f"Shape mismatch: {key}"
    assert all(np.isfinite(x).all() for x in candidate.values()), "Nonfinite raw output"
    assert all(np.isfinite(x).all() for x in reference.values()), "Nonfinite reference"
    assert np.all(candidate["depth_z"] > 0) and np.all(reference["depth_z"] > 0), "Nonpositive depth"
    depth = distribution(np.abs(candidate["depth_z"] - reference["depth_z"]) / np.maximum(np.abs(reference["depth_z"]), 1e-8))
    cp, rp = candidate["camera_poses"].astype(float), reference["camera_poses"].astype(float)
    # Anchor both trajectories to their first camera, not a per-camera fitted rotation.
    c = np.linalg.inv(cp[0]) @ cp
    r = np.linalg.inv(rp[0]) @ rp
    # Project float32 saved matrices onto SO(3); trace/arccos loses tiny angles
    # when slight non-orthogonality makes the unprojected trace exceed three.
    relative = Rotation.from_matrix(r[:, :3, :3]).inv() * Rotation.from_matrix(c[:, :3, :3])
    angles = np.rad2deg(relative.magnitude())
    diameter = max(float(np.linalg.norm(r[:, None, :3, 3] - r[None, :, :3, 3], axis=-1).max()), 1e-8)
    direct = np.linalg.norm(c[:, :3, 3]-r[:, :3, 3], axis=1)/diameter
    denom = float(np.sum(c[:, :3, 3]**2))
    scale = float(np.sum(c[:, :3, 3]*r[:, :3, 3])/denom) if denom > 1e-16 else 1.
    scaled = np.linalg.norm(scale*c[:, :3, 3]-r[:, :3, 3], axis=1)/diameter
    cf = candidate["intrinsics"][:, [0, 1], [0, 1]]
    rf = reference["intrinsics"][:, [0, 1], [0, 1]]
    focal = distribution(np.abs(cf-rf)/np.maximum(np.abs(rf), 1e-8))
    values = {"depth_relative_median": depth["median"], "depth_relative_p95": depth["p95"],
              "rotation_degrees_max": float(angles.max()), "focal_relative_max": focal["max"],
              "translation_relative_max": float(direct.max())}
    result = {"thresholds": dict(THRESHOLDS), "values": values,
              "checks": {key: values[key] <= limit for key, limit in THRESHOLDS.items()},
              "depth_relative": depth, "focal_relative": focal, "rotation_degrees": angles.tolist(),
              "direct_translation_relative": direct.tolist(), "scaled_translation_relative": scaled.tolist(),
              "fitted_translation_scale": scale, "reference_trajectory_diameter": diameter,
              "absolute_pose_difference_max": float(np.max(np.abs(cp-rp))),
              "absolute_rotation_degrees": np.rad2deg((Rotation.from_matrix(rp[:, :3, :3]).inv() * Rotation.from_matrix(cp[:, :3, :3])).magnitude()).tolist(),
              "absolute_translation_error": np.linalg.norm(cp[:, :3, 3]-rp[:, :3, 3], axis=1).tolist(),
              "confidence_absolute": distribution(np.abs(candidate["conf"]-reference["conf"])),
              "confidence_relative": distribution(np.abs(candidate["conf"]-reference["conf"])/np.maximum(np.abs(reference["conf"]), 1e-8)),
              "mask_disagreement_fraction": float(np.mean(candidate["non_ambiguous_mask"] != reference["non_ambiguous_mask"])),
              "raw_field_absolute_errors": {key: distribution(np.abs(candidate[key].astype(float)-reference[key].astype(float)))
                  for key in sorted(set(candidate) & set(reference)) if key not in ("rgb", "source_frames")}}
    result["accepted"] = all(result["checks"].values())
    return result


def select_window(manifest, mode, max_views, frames=None):
    samples, heldout = baseline.select_samples(manifest, mode)
    if frames is not None:
        lookup = {s["sourceFrame"]: s for s in samples}
        if len(set(frames)) != len(frames) or any(f not in lookup for f in frames):
            raise ValueError("Explicit frames must be unique training samples, never holdouts")
        samples = [lookup[f] for f in frames]
    if len(samples) > max_views:
        if frames is not None:
            raise ValueError("Explicit window exceeds max_views")
        # Deterministic bounded selection; explicit frames are preferable for overlap.
        samples = [samples[round(i*(len(samples)-1)/(max_views-1))] for i in range(max_views)] if max_views > 1 else samples[:1]
    if not 1 <= len(samples) <= max_views <= 8:
        raise ValueError("Window requires 1..8 samples")
    return samples, heldout


def run(args, output, report):
    import numpy as np
    import torch
    import cv2
    torch.set_num_threads(2)
    torch.set_num_interop_threads(2)
    cv2.setNumThreads(2)
    torch.manual_seed(20261024)
    torch.backends.cudnn.benchmark = False
    torch.backends.cuda.matmul.allow_tf32 = False
    report["packages"] = {d.metadata["Name"]: d.version for d in importlib.metadata.distributions()}
    pilot = args.pilot.resolve()
    manifest = json.loads((pilot / "manifest.json").read_text())
    samples, heldout = select_window(manifest, args.mode, args.max_views, args.frames)
    originals = manifest.get("originals") or [{"path": manifest["sourcePath"], "sha256": manifest["source"]["sourceSHA256"]}]
    originals = [{**s, "path": str((pilot / s["path"]).resolve())} for s in originals]
    for s in originals:
        assert baseline.sha256(s["path"]) == s["sha256"]
    for s in manifest["samples"]:
        assert baseline.sha256(pilot / "images" / s["file"]) == s["sha256"]
    report.update(samples=samples, heldout=heldout, originals=originals,
                  manifest_sha256=baseline.sha256(pilot / "manifest.json"))
    reference_report = None
    if args.reference:
        reference_report = json.loads((args.reference / "run.json").read_text())
        assert reference_report["status"] == "completed"
        assert reference_report["source_revision"] == baseline.SOURCE_REVISION
        assert reference_report["dinov2_revision"] == baseline.DINO_REVISION
        assert [(s["sourceFrame"], s["sha256"]) for s in samples] == [(s["sourceFrame"], s["sha256"]) for s in reference_report["samples"]]
        assert reference_report["resolution"]["size"] == args.size
        reference_path = args.reference / "predictions.npz"
        assert baseline.sha256(reference_path) == reference_report["artifacts"]["predictions.npz"]["sha256"]
    report["stage"] = "load_model"
    model = load_model(report)
    if args.device == "cuda":
        model = configure_gpu(model, report, args.selective_fp16)
        report["gpu"]["nvidia_smi"] = subprocess.check_output(["nvidia-smi", "--query-gpu=name,driver_version,memory.total,memory.free,compute_cap", "--format=csv"], text=True)
    if reference_report:
        assert report["checkpoint"] == reference_report["checkpoint"]
    report["stage"] = "forward"
    (output / "run.json").write_text(json.dumps(report, indent=2))
    print("Model loaded; starting bounded forward", len(samples), args.size, flush=True)
    arrays, metrics = infer_window(model, [pilot / "images" / s["file"] for s in samples],
                                   args.size, args.precision, args.max_views)
    report.update(metrics)
    arrays["source_frames"] = np.array([s["sourceFrame"] for s in samples], dtype=np.int32)
    report["finite_arrays"] = {k: bool(np.isfinite(v).all()) for k, v in arrays.items()}
    report["positive_depth_fraction"] = float(np.mean(arrays["depth_z"] > 0))
    report["raw_shapes"] = {k: list(v.shape) for k, v in arrays.items()}
    # Preserve raw outputs even when numerical acceptance fails.
    np.savez_compressed(output / "predictions.npz", **arrays)
    del model
    gc.collect()
    if args.device == "cuda":
        torch.cuda.empty_cache()
    assert all(report["finite_arrays"].values()), "Nonfinite raw output; rejected"
    assert report["positive_depth_fraction"] == 1., "Nonpositive raw depth; rejected"
    if args.reference:
        with np.load(args.reference / "predictions.npz", allow_pickle=False) as archive:
            reference = {k: archive[k] for k in archive.files}
        if "preprocessing_sha256" in reference_report:
            assert report["preprocessing_sha256"] == reference_report["preprocessing_sha256"]
        comparison = compare_arrays(arrays, reference)
        comparison.update(reference_run=str(args.reference.resolve()),
                          reference_run_sha256=baseline.sha256(args.reference / "run.json"),
                          reference_forward_seconds=reference_report["forward_seconds"],
                          speedup=reference_report["forward_seconds"] / report["forward_seconds"],
                          pairing="same ordered image hashes, source/checkpoint/DINO revisions, size, normalization; RGB byte-equal")
        report["comparison"] = comparison
        (output / "comparison.json").write_text(json.dumps(comparison, indent=2, allow_nan=False))
    import trimesh
    points = arrays["pts3d"].reshape(-1, 3)
    cloud = trimesh.points.PointCloud(points, colors=arrays["rgb"].reshape(-1, 3))
    cloud.export(output / "pointcloud.ply")
    report["pointcloud"] = {"points": len(points), "sampling": "all finite positive-depth pixels; no confidence or ambiguity filtering", "surface_mesh": False}
    report["dense_coverage"] = {"pixels_total": int(arrays["depth_z"].size), "valid_pixels": int(arrays["depth_z"].size),
                                "valid_fraction": 1., "per_view_fraction": [1.] * len(samples),
                                "meaning": "Image-view depth coverage, not independently verified scene coverage"}
    report["diagnostics"] = baseline.diagnostics(arrays, arrays["rgb"], report["resolution"]["native_wh"])
    report["input_hashes_unchanged"] = all(baseline.sha256(pilot / "images" / s["file"]) == s["sha256"] for s in manifest["samples"])
    report["original_hashes_unchanged"] = all(baseline.sha256(s["path"]) == s["sha256"] for s in originals)
    assert report["input_hashes_unchanged"] and report["original_hashes_unchanged"]
    report["artifacts"] = {p.name: {"sha256": baseline.sha256(p), "bytes": p.stat().st_size} for p in output.iterdir() if p.name != "run.json"}
    report.update(status="completed", stage="complete")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pilot", type=Path, default=baseline.PILOT)
    parser.add_argument("--mode", choices=("probe", "train"), default="probe")
    parser.add_argument("--size", type=int, default=224)
    parser.add_argument("--max-views", type=int, choices=range(1, 9), default=4)
    parser.add_argument("--frames", type=lambda s: [int(v) for v in s.split(",")])
    parser.add_argument("--device", choices=("cuda", "cpu"), default="cuda")
    parser.add_argument("--precision", choices=("amp-fp16", "fp32"), default="amp-fp16")
    parser.add_argument("--selective-fp16", action="store_true")
    parser.add_argument("--reference", type=Path)
    args = parser.parse_args()
    if args.selective_fp16 and (args.device != "cuda" or args.precision != "amp-fp16"):
        parser.error("Selective FP16 weights require CUDA FP16 AMP")
    offline_environment()
    free = disk_guard()
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    output = ROOT / "data/world-reconstruction" / f"mapanything-{args.device}-{args.mode}-{stamp}-{uuid.uuid4().hex[:8]}"
    output.mkdir(exist_ok=False)
    report = {"status": "running", "stage": "initialize", "mode": args.mode, "started_utc": stamp,
              "device": args.device, "dtype": args.precision if args.device == "cuda" else "float32",
              "threads": 2, "script_sha256": baseline.sha256(__file__), "cpu_helper_sha256": baseline.sha256(baseline.__file__),
              "output": str(output), "input_pilot": str(args.pilot.resolve()), "disk_free_before_bytes": free,
              "loading": "strict mmap assign; local DINO; block-only CUDA offload", "acceptance_thresholds": dict(THRESHOLDS),
              "command": sys.argv, "allgame_authorized": False}
    (output / "run.json").write_text(json.dumps(report, indent=2))
    print("Output:", output, flush=True)
    started = time.monotonic()
    try:
        run(args, output, report)
    except BaseException as error:
        report.update(status="failed", error=repr(error), traceback=traceback.format_exc())
        traceback.print_exc()
    finally:
        report["elapsed_seconds"] = time.monotonic()-started
        report["peak_rss_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        with open("/proc/self/status") as stream:
            report["process_memory_status"] = [line.strip() for line in stream if line.startswith(("VmHWM:", "VmRSS:"))]
        report["disk_free_after_bytes"] = shutil.disk_usage(ROOT).free
        (output / "run.json").write_text(json.dumps(report, indent=2, allow_nan=False))
        print(json.dumps({k: report.get(k) for k in ("status", "error", "output", "forward_seconds", "cuda_peak_allocated_bytes", "cuda_peak_reserved_bytes", "peak_rss_kib")}), flush=True)
        if report.get("comparison"):
            print(json.dumps(report["comparison"]), flush=True)
    return 0 if report["status"] == "completed" and report.get("comparison", {}).get("accepted", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
