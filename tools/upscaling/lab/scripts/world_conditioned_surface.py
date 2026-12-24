#!/usr/bin/env python3
"""Export frozen paired predictions and compare surfaces without geometry mutation."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import time
import uuid

for key in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS"):
    os.environ[key] = "2"
os.environ["CUDA_VISIBLE_DEVICES"] = ""

import numpy as np

import world_mapanything as baseline
from world_conditioned import COMPONENT, cam2world

ROOT = baseline.ROOT / "data/world-reconstruction"


def load_arrays(path):
    with np.load(path, allow_pickle=False) as archive:
        return {key: archive[key] for key in archive.files}


def export_cases(experiment):
    import trimesh
    from PIL import Image
    experiment = Path(experiment).resolve()
    original = json.loads((experiment / "experiment.json").read_text())
    assert original["status"] == "completed"
    manifest = json.loads((baseline.PILOT / "manifest.json").read_text())
    heldout = [sample for sample in manifest["samples"] if 11 <= sample["sourceFrame"] <= 15]
    assert len(heldout) == 5
    outputs = {}
    for mode in ("conditioned", "unconditioned"):
        source = experiment / mode
        metadata = json.loads((source / "run.json").read_text())
        expected = metadata["artifacts"]["predictions.npz"]["sha256"]
        assert baseline.sha256(source / "predictions.npz") == expected
        arrays = load_arrays(source / "predictions.npz")
        assert len(metadata["samples"]) == 8 and not set(arrays["source_frames"]) & set(range(11, 16))
        pixels = []
        for i, sample in enumerate(metadata["samples"]):
            path = Path(sample["image_path"])
            assert baseline.sha256(path) == sample["sha256"]
            native = Image.open(path).convert("RGB")
            assert native.size == (320, 240)
            np.testing.assert_array_equal(np.asarray(native.resize((336, 252), Image.Resampling.BICUBIC)), arrays["rgb"][i])
            pixels.append({"path": str(path), "sha256": sample["sha256"],
                           "processed_rgb_sha256": hashlib.sha256(arrays["rgb"][i].tobytes()).hexdigest()})
        output = ROOT / (time.strftime("conditioned-raw-export-%Y%m%dT%H%M%SZ", time.gmtime()) + f"-{mode}-{uuid.uuid4().hex[:8]}")
        output.mkdir(exist_ok=False)
        for name in ("predictions.npz", "input-geometry.npz"):
            shutil.copyfile(source / name, output / name)
        assert baseline.sha256(output / "predictions.npz") == expected
        points = arrays["pts3d"].reshape(-1, 3)
        valid = np.isfinite(points).all(1) & (arrays["depth_z"].reshape(-1) > 0)
        trimesh.points.PointCloud(points[valid], colors=arrays["rgb"].reshape(-1, 3)[valid]).export(output / "pointcloud.ply")
        report = {**metadata, "source_kind": ("SOFT camera-conditioned MapAnything Apache" if mode == "conditioned" else "Paired unconditioned MapAnything Apache"),
                  "mode": "train", "status": "completed", "input_pilot": str(baseline.PILOT.resolve()),
                  "output": str(output), "heldout": heldout, "checkpoint": original["checkpoint"],
                  "source_experiment": str(experiment), "source_experiment_sha256": baseline.sha256(experiment / "experiment.json"),
                  "source_case": str(source), "source_case_run_sha256": baseline.sha256(source / "run.json"),
                  "source_predictions_sha256": expected, "raw_npz_byte_identical": True,
                  "geometry_policy": "ALL arrays copied byte-for-byte; camera poses/K/depth/points remain original raw predicted gauge. No SfM-camera replacement, no depth warp. Input geometry and diagnostic Sim3 are provenance only.",
                  "source_pixel_hashes": pixels,
                  "pointcloud": {"points": int(valid.sum()), "sampling": "all finite positive-depth pixels; no confidence or ambiguity filtering", "surface_mesh": False}}
        report["artifacts"] = {p.name: {"sha256": baseline.sha256(p), "bytes": p.stat().st_size} for p in output.iterdir()}
        (output / "run.json").write_text(json.dumps(report, indent=2, allow_nan=False))
        outputs[mode] = str(output)
    print(json.dumps(outputs, indent=2), flush=True)
    return outputs


def camera_in_raw_gauge(pose_sfm, mapping):
    """X_sfm=s R X_raw+t; transform camera, not the persisted mesh/depth."""
    rotation = np.asarray(mapping["rotation"])
    translation = np.asarray(mapping["translation"])
    scale = mapping["scale"]
    pose = np.eye(4)
    pose[:3, :3] = rotation.T @ pose_sfm[:3, :3]
    pose[:3, 3] = rotation.T @ (pose_sfm[:3, 3] - translation) / scale
    return pose


def labeled(image, text):
    import cv2
    result = cv2.copyMakeBorder(image, 27, 0, 0, 0, cv2.BORDER_CONSTANT)
    cv2.putText(result, text, (5, 18), cv2.FONT_HERSHEY_SIMPLEX, .40, (255, 255, 255), 1)
    return result


def save_image(path, image):
    import cv2
    cv2.imwrite(str(path), cv2.cvtColor(image, cv2.COLOR_RGB2BGR))


def compare_cases(experiment, run_paths, mesh_paths, heldout_paths):
    from world_neural_surface import rasterize
    from world_render_check import orbit_camera, source_cameras, write_viewer
    import cv2
    cv2.setNumThreads(2)
    output = ROOT / (time.strftime("conditioned-surface-comparison-%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + uuid.uuid4().hex[:8])
    output.mkdir(exist_ok=False)
    report = {"source_experiment": str(experiment), "output": str(output), "cases": {},
              "comparison_policy": "Identical TSDF flags; raw predictions preserved. Source/orbit comparison cameras share given SfM poses/K and one SfM-landmark pivot; each is mapped to raw gauge by previously recorded camera-baseline-only diagnostic Sim3, NOT a depth/landmark warp.",
              "limits": "Given SfM poses and neural-derived K are estimates, not GT. Diagnostic alignment has residual errors, especially unconditioned. Identical nominal cameras/pivot do NOT prove identical true physical camera. Per-case voxel size differs by native depth/focal footprint. No automatic winner."}
    cameras = {c["image"]: c for c in json.loads((COMPONENT / "cameras.json").read_text())["cameras"]}
    reference_name = "020c1001-frame-016.png"
    points = json.loads((COMPONENT / "points.json").read_text())
    pivot = np.median([p["xyz"] for p in points if any(obs["image"] == reference_name for obs in p["observations"])], axis=0)
    reference_pose = cam2world(cameras[reference_name])
    transform = np.array([[1.05, 0, .025], [0, 1.05, .025], [0, 0, 1.]])
    K_reference = transform @ cameras[reference_name]["K"]
    report["common_pivot_sfm"] = pivot.tolist()
    report["common_reference_pose_sfm"] = reference_pose.tolist()
    report["common_intrinsics_processed"] = K_reference.tolist()
    case_data = {}
    for mode, run_path, mesh_path, heldout_path in zip(("conditioned", "unconditioned"), run_paths, mesh_paths, heldout_paths):
        run_path, mesh_path = Path(run_path), Path(mesh_path)
        run = json.loads((run_path / "run.json").read_text())
        tsdf = json.loads((mesh_path / "report.json").read_text())
        mesh = load_arrays(mesh_path / "mesh.npz")
        arrays = load_arrays(run_path / "predictions.npz")
        assert baseline.sha256(run_path / "predictions.npz") == run["source_predictions_sha256"]
        assert tsdf["settings"]["color_mode"] == "best-view" and tsdf["settings"]["support_sampling"] == "bilinear-inverse"
        assert tsdf["settings"]["carve_free_space"] is False
        case_data[mode] = (run, arrays, mesh)
        report["cases"][mode] = {"run": str(run_path), "mesh": str(mesh_path), "tsdf_settings": tsdf["settings"],
                                  "source_pixel_hashes": run["source_pixel_hashes"], "training": tsdf["frames"],
                                  "geometry": tsdf["geometry"], "fusion": tsdf["fusion"],
                                  "heldout": json.loads((Path(heldout_path) / "report.json").read_text()),
                                  "diagnostic_mapping": run["camera_validation"]["output_world_to_sfm"]}
        folder = output / mode
        folder.mkdir()
        reference = int(np.flatnonzero(arrays["source_frames"] == 16).item())
        pose = arrays["camera_poses"][reference]
        local = (mesh["vertices"] - pose[:3, 3]) @ pose[:3, :3]
        write_viewer(folder, local, mesh["colors"], mesh["faces"], title=f'{mode.title()} Raw TSDF',
                     note='SOFT camera hints only for conditioned case. Original predicted cameras/K/depth retained; neither known-FOV constraints nor SfM-camera substitution. Unknown surfaces unfilled.',
                     intrinsics=arrays["intrinsics"][reference], image_wh=(336, 252),
                     cameras=source_cameras(arrays["camera_poses"], arrays["intrinsics"], run["samples"], reference, (336, 252)))
        viewer = folder / "viewer.html"
        viewer.write_text(viewer.read_text().replace("Excluded Observations", "Training Observations (Not Heldout)")
                          .replace("Original / rendered surface / supported overlay.", "Training source RGB / TSDF render / coverage.")
                          .replace("Five excluded frames compared", "Training source frames compared"))
        shutil.copyfile(mesh_path / "comparison.png", folder / "comparison.png")
    names = [s["sfm_image"] for s in case_data["conditioned"][0]["samples"]]
    render_views = []
    for name in names:
        render_views.append((name, cam2world(cameras[name]), transform @ cameras[name]["K"], name))
    inverse = np.linalg.inv(reference_pose)
    camera = {"R": inverse[:3, :3], "t": inverse[:3, 3], "K": K_reference}
    for angle in (-35, -15, 0, 15, 35):
        virtual = orbit_camera(camera, pivot, angle)
        extrinsic = np.eye(4)
        extrinsic[:3, :3], extrinsic[:3, 3] = virtual["R"], virtual["t"]
        render_views.append((f"yaw-{angle:+03d}", np.linalg.inv(extrinsic), K_reference, None))
    source_tiles, orbit_tiles = [], []
    report["controlled_views"] = []
    for name, pose, K, source_name in render_views:
        row = {"name": name, "pose_sfm": pose.tolist(), "K": K.tolist(), "cases": {}, "ground_truth_available": False}
        tiles = []
        if source_name:
            index = names.index(source_name)
            tiles.append(labeled(case_data["conditioned"][1]["rgb"][index], "Source RGB (training)"))
        for mode, (run, arrays, mesh) in case_data.items():
            mapping = run["camera_validation"]["output_world_to_sfm"]
            raw_pose = camera_in_raw_gauge(pose, mapping)
            image, depth, _ = rasterize(mesh["vertices"], mesh["colors"], mesh["faces"], K, raw_pose, (252, 336))
            covered = np.isfinite(depth)
            info = {"coverage": float(covered.mean()), "pose_raw": raw_pose.tolist()}
            if source_name:
                target = arrays["rgb"][names.index(source_name)]
                info["covered_rgb_mae_0_255"] = float(np.abs(image.astype(float)-target)[covered].mean()) if covered.any() else None
            row["cases"][mode] = info
            save_image(output / f"{name}-{mode}.png", image)
            tiles.append(labeled(image, f'{mode}: {covered.mean():.1%}'))
        report["controlled_views"].append(row)
        (source_tiles if source_name else orbit_tiles).append(np.hstack(tiles))
    save_image(output / "source-montage.png", np.vstack(source_tiles))
    save_image(output / "orbit-montage.png", np.vstack(orbit_tiles))
    report["input_hashes"] = {str(Path(p) / name): baseline.sha256(Path(p) / name)
                               for p in [*run_paths, *mesh_paths] for name in (["run.json", "predictions.npz"] if (Path(p)/"run.json").exists() else ["report.json", "mesh.npz"])}
    report["script_sha256"] = baseline.sha256(__file__)
    (output / "comparison.json").write_text(json.dumps(report, indent=2, allow_nan=False))
    print(json.dumps({"output": str(output), "source_montage": str(output / "source-montage.png"), "orbit_montage": str(output / "orbit-montage.png")}, indent=2))
    return output


def audit_comparison(output):
    output = Path(output).resolve()
    comparison = json.loads((output / "comparison.json").read_text())
    assert all(baseline.sha256(path) == expected for path, expected in comparison["input_hashes"].items())
    source_hashes, maximum_error = [], 0.
    for mode, case in comparison["cases"].items():
        run_path, mesh_path = Path(case["run"]), Path(case["mesh"])
        run = json.loads((run_path / "run.json").read_text())
        tsdf = json.loads((mesh_path / "report.json").read_text())
        source_hashes.append(tsdf["script_sha256"])
        assert tsdf["input_sha256"]["predictions.npz"] == run["source_predictions_sha256"]
        assert tsdf["input_sha256"]["run.json"] == baseline.sha256(run_path / "run.json")
        assert all(baseline.sha256(sample["path"]) == sample["sha256"] for sample in run["source_pixel_hashes"])
        mesh = load_arrays(mesh_path / "mesh.npz")
        raw = mesh["vertices"][::max(1, len(mesh["vertices"])//100)]
        mapping = case["diagnostic_mapping"]
        sfm = mapping["scale"] * raw @ np.asarray(mapping["rotation"]).T + mapping["translation"]
        for view in comparison["controlled_views"]:
            given_pose = np.asarray(view["pose_sfm"])
            raw_pose = np.asarray(view["cases"][mode]["pose_raw"])
            expected = (sfm-given_pose[:3, 3]) @ given_pose[:3, :3]
            actual = (raw-raw_pose[:3, 3]) @ raw_pose[:3, :3] * mapping["scale"]
            difference = float(np.max(np.abs(expected-actual)))
            maximum_error = max(maximum_error, difference)
            np.testing.assert_allclose(actual, expected, atol=2e-5, rtol=2e-5)
        evaluation = json.loads((run_path / "heldout-evaluation.json").read_text())
        assert evaluation["input_run_sha256"] == baseline.sha256(run_path / "run.json")
        for frame in evaluation["frames"]:
            assert frame["localized"] and not set(frame["fit_ids"]) & set(frame["test_ids"])
        assert "Training Observations (Not Heldout)" in (output / mode / "viewer.html").read_text()
    assert len(set(source_hashes)) == 1, "TSDF source differed between cases"
    audit = {"passed": True, "raw_predictions_byte_identical": True, "same_tsdf_script": source_hashes[0],
             "controlled_camera_transform_max_abs_error_sfm": maximum_error,
             "frozen_helper_hashes": {str(p): baseline.sha256(p) for p in [Path(baseline.__file__), ROOT.parents[1] / "scripts/world_gpu.py", ROOT.parents[1] / "scripts/world_tsdf.py", ROOT.parents[1] / "scripts/world_render_check.py"]},
             "script_sha256": baseline.sha256(__file__),
             "artifacts": {str(p.relative_to(output)): {"sha256": baseline.sha256(p), "bytes": p.stat().st_size}
                           for p in output.rglob("*") if p.is_file() and p.name != "audit.json"},
             "limits": "Camera transform math checked, not physical correctness. TSDF uses predicted pinhole K/Z, not a direct triangulation of raw nonpinhole ray-map points. Neither object identity nor cap topology is inferred by this audit."}
    (output / "audit.json").write_text(json.dumps(audit, indent=2))
    print(json.dumps({"passed": True, "output": str(output / "audit.json"), "max_camera_mapping_error": maximum_error}, indent=2))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--experiment", type=Path)
    parser.add_argument("--audit-comparison", type=Path)
    parser.add_argument("--export", action="store_true")
    parser.add_argument("--runs", type=Path, nargs=2)
    parser.add_argument("--meshes", type=Path, nargs=2)
    parser.add_argument("--heldout-reports", type=Path, nargs=2)
    args = parser.parse_args()
    if args.audit_comparison:
        audit_comparison(args.audit_comparison)
    elif not args.experiment:
        parser.error("--experiment is required for export/comparison")
    elif args.export:
        export_cases(args.experiment)
    else:
        if not all((args.runs, args.meshes, args.heldout_reports)):
            parser.error("Comparison requires --runs --meshes --heldout-reports in conditioned/unconditioned order")
        compare_cases(args.experiment, args.runs, args.meshes, args.heldout_reports)


if __name__ == "__main__":
    main()
