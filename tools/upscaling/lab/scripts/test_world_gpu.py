"""CPU-only unit tests and opt-in actual GPU artifact audit."""
import json
import os
from pathlib import Path
import unittest

import numpy as np
import world_gpu as gpu


def arrays():
    poses = np.tile(np.eye(4), (2, 1, 1))
    poses[1, 0, 3] = 1.
    return {"camera_poses": poses, "intrinsics": np.tile(np.eye(3)*100, (2, 1, 1)),
            "depth_z": np.ones((2, 4, 4, 1)), "conf": np.ones((2, 4, 4)),
            "non_ambiguous_mask": np.ones((2, 4, 4), bool), "pts3d": np.ones((2, 4, 4, 3)),
            "pts3d_cam": np.ones((2, 4, 4, 3)), "source_frames": np.array([0, 26]),
            "rgb": np.ones((2, 4, 4, 3), dtype=np.uint8)}


class GPUHarnessTests(unittest.TestCase):
    def test_identical(self):
        result = gpu.compare_arrays(arrays(), arrays())
        self.assertTrue(result["accepted"])
        self.assertEqual(result["depth_relative"]["max"], 0.)

    def test_depth_and_focal_rejection(self):
        candidate = arrays()
        candidate["depth_z"] *= 1.04
        candidate["intrinsics"] *= 1.03
        result = gpu.compare_arrays(candidate, arrays())
        self.assertFalse(result["accepted"])
        self.assertFalse(result["checks"]["depth_relative_p95"])
        self.assertFalse(result["checks"]["focal_relative_max"])

    def test_pose_scale_not_hidden(self):
        candidate = arrays()
        candidate["camera_poses"][1, 0, 3] *= 1.1
        result = gpu.compare_arrays(candidate, arrays())
        self.assertFalse(result["accepted"])
        self.assertAlmostEqual(result["direct_translation_relative"][1], .1)
        self.assertAlmostEqual(result["scaled_translation_relative"][1], 0.)

    def test_small_rotation_not_lost(self):
        from scipy.spatial.transform import Rotation
        candidate = arrays()
        candidate["camera_poses"][1, :3, :3] = Rotation.from_euler("y", .01, degrees=True).as_matrix().astype(np.float32)
        result = gpu.compare_arrays(candidate, arrays())
        self.assertAlmostEqual(result["rotation_degrees"][1], .01, places=6)
        candidate["camera_poses"][1, :3, :3] = Rotation.from_euler("y", 2, degrees=True).as_matrix()
        self.assertFalse(gpu.compare_arrays(candidate, arrays())["checks"]["rotation_degrees_max"])

    def test_nonfinite_and_input_mismatch(self):
        for key in ("depth_z", "conf"):
            candidate = arrays()
            candidate[key].flat[0] = np.nan
            with self.assertRaises(AssertionError):
                gpu.compare_arrays(candidate, arrays())
        candidate = arrays()
        candidate["rgb"].flat[0] = 2
        with self.assertRaises(AssertionError):
            gpu.compare_arrays(candidate, arrays())
        candidate = arrays()
        candidate["depth_z"].flat[0] = 0
        with self.assertRaises(AssertionError):
            gpu.compare_arrays(candidate, arrays())

    @unittest.skipUnless(os.environ.get("WORLD_GPU_CUDA_TESTS"), "CUDA toy offload opt-in")
    def test_block_offload_and_repeated_forward(self):
        import torch

        class Block(torch.nn.Module):
            def __init__(self):
                super().__init__()
                self.linear = torch.nn.Linear(4, 4)

            def forward(self, value):
                return self.linear(value)

        class Toy(torch.nn.Module):
            def __init__(self):
                super().__init__()
                self.scale_token = torch.nn.Parameter(torch.arange(4, dtype=torch.float32))
                self.encoder = torch.nn.Module()
                self.encoder.model = torch.nn.Module()
                self.encoder.model.blocks = torch.nn.ModuleList([Block(), Block()])
                self.info_sharing = torch.nn.Module()
                self.info_sharing.self_attention_blocks = torch.nn.ModuleList([Block()])
                self.head = torch.nn.Linear(4, 4)

            @property
            def device(self):
                return next(self.parameters()).device

            def _encode_and_fuse_optional_geometric_inputs(self, views, features):
                self.fusion_dtypes = [x.dtype for x in features]
                return features

            def downstream_head(self, dense, scale, shape, **kwargs):
                self.head_dtypes = [x.dtype for x in dense] + [scale.dtype]
                return dense

        torch.manual_seed(123)
        model = Toy().eval().requires_grad_(False)
        value = torch.ones(1, 4)
        expected = value
        blocks = list(model.encoder.model.blocks) + list(model.info_sharing.self_attention_blocks)
        with torch.inference_mode():
            for block in blocks:
                expected = block(expected)
        sentinel = model.scale_token.detach().clone()
        report = {}
        gpu.configure_gpu(model, report)
        self.assertEqual(report["gpu"]["unique_offloaded_blocks"], 3)
        self.assertEqual(model.scale_token.dtype, torch.float32)
        torch.testing.assert_close(model.scale_token.cpu(), sentinel)
        for _ in range(2):
            with torch.inference_mode():
                actual = value.cuda()
                for block in blocks:
                    self.assertTrue(all(p.is_meta for p in block.parameters()))
                    actual = block(actual)
                    self.assertTrue(all(p.is_meta for p in block.parameters()))
                torch.testing.assert_close(actual.cpu(), expected)
                half = value.cuda().half()
                model._encode_and_fuse_optional_geometric_inputs([], [half])
                model.downstream_head([half], half, (1, 1))
                self.assertEqual(model.fusion_dtypes, [torch.float32])
                self.assertEqual(model.head_dtypes, [torch.float32, torch.float32])
        del model, actual, half, blocks
        torch.cuda.empty_cache()

    def test_window_selection_holdout_exclusion(self):
        samples = [{"file": str(i), "sourceFrame": i} for i in (0, 3, 6, 9, 11, 12, 13, 14, 15, 26)]
        manifest = {"samples": samples}
        selected, held = gpu.select_window(manifest, "train", 4)
        self.assertEqual(len(selected), 4)
        self.assertEqual(len(held), 5)
        self.assertFalse(set(s["sourceFrame"] for s in selected) & set(range(11, 16)))
        selected, _ = gpu.select_window(manifest, "train", 4, [26, 0, 6, 3])
        self.assertEqual([s["sourceFrame"] for s in selected], [26, 0, 6, 3])
        for frames in ([0, 0], [0, 11], [0, 100]):
            with self.assertRaises(ValueError):
                gpu.select_window(manifest, "train", 4, frames)
        self.assertEqual(len(gpu.select_window(manifest, "train", 1)[0]), 1)

    @unittest.skipUnless(os.environ.get("WORLD_GPU_MODEL_TESTS"), "Real resident model API opt-in")
    def test_resident_model_singleton_then_pair(self):
        import gc
        import torch
        directory = Path(os.environ["WORLD_GPU_ARTIFACT"])
        report = json.loads((directory / "run.json").read_text())
        self.assertEqual(len(report["samples"]), 2)
        paths = [Path(report["input_pilot"]) / "images" / s["file"] for s in report["samples"]]
        model, provenance = gpu.load_gpu_model()
        singleton, one_metrics = gpu.infer_window(model, paths[:1], 224, max_views=1)
        self.assertEqual(singleton["depth_z"].shape[0], 1)
        self.assertTrue(all(np.isfinite(value).all() for value in singleton.values()))
        self.assertTrue(np.all(singleton["depth_z"] > 0))
        pair, two_metrics = gpu.infer_window(model, paths, 224, max_views=2)
        pair["source_frames"] = np.array([s["sourceFrame"] for s in report["samples"]])
        with np.load(Path(report["comparison"]["reference_run"]) / "predictions.npz", allow_pickle=False) as archive:
            reference = {key: archive[key] for key in archive.files}
        self.assertTrue(gpu.compare_arrays(pair, reference)["accepted"])
        self.assertEqual(str(model.scale_token.device), "cuda:0")
        self.assertEqual(provenance["gpu"]["unique_offloaded_blocks"], 40)
        print(json.dumps({"resident_api_singleton_seconds": one_metrics["forward_seconds"],
                          "resident_api_pair_seconds": two_metrics["forward_seconds"],
                          "pair_peak_allocated_bytes": two_metrics["cuda_peak_allocated_bytes"]}))
        del model, singleton, pair
        gc.collect()
        torch.cuda.empty_cache()

    @unittest.skipUnless(os.environ.get("WORLD_GPU_ARTIFACT"), "Actual artifact opt-in")
    def test_actual_artifact(self):
        directory = Path(os.environ["WORLD_GPU_ARTIFACT"])
        report = json.loads((directory / "run.json").read_text())
        self.assertEqual(report["status"], "completed")
        for name, entry in report["artifacts"].items():
            self.assertEqual(gpu.baseline.sha256(directory / name), entry["sha256"])
        with np.load(directory / "predictions.npz", allow_pickle=False) as archive:
            candidate = {k: archive[k] for k in archive.files}
        reference = Path(report["comparison"]["reference_run"])
        with np.load(reference / "predictions.npz", allow_pickle=False) as archive:
            expected = {k: archive[k] for k in archive.files}
        recomputed = gpu.compare_arrays(candidate, expected)
        self.assertEqual(recomputed["values"], report["comparison"]["values"])
        self.assertEqual(recomputed["accepted"], report["comparison"]["accepted"])
        self.assertEqual(report["gpu"]["scale_token_dtype"], "torch.float32")
        self.assertEqual(report["gpu"]["unique_offloaded_blocks"], 40)
        self.assertLess(report["cuda_peak_reserved_bytes"], 4*1024**3)
        self.assertTrue(report["input_hashes_unchanged"])
        self.assertTrue(report["original_hashes_unchanged"])
        self.assertGreaterEqual(report["disk_free_after_bytes"], gpu.MIN_FREE)
        np.testing.assert_allclose(candidate["pts3d_cam"][..., 2:3], candidate["depth_z"], rtol=0, atol=0)
        world = np.einsum("nij,nhwj->nhwi", candidate["camera_poses"][:, :3, :3], candidate["pts3d_cam"])
        world += candidate["camera_poses"][:, None, None, :3, 3]
        np.testing.assert_allclose(world, candidate["pts3d"], rtol=1e-5, atol=1e-5)


if __name__ == "__main__":
    unittest.main()
