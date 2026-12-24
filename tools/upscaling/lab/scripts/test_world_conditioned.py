import sys
import os
import unittest

import numpy as np
from PIL import Image
import torch

import world_conditioned as experiment
import world_conditioned_surface as surface_experiment

sys.path.insert(0, str(experiment.baseline.SOURCE))
from mapanything.utils.inference import preprocess_input_views_for_inference
from mapanything.utils.geometry import normalize_pose_translations
from mapanything.models import MapAnything


class ConditioningTests(unittest.TestCase):
    def setUp(self):
        self.images = [Image.new("RGB", (320, 240), (100, 120, 140))] * 2
        self.K = np.tile([[300., 0., 160.], [0., 400., 120.], [0., 0., 1.]], (2, 1, 1))
        self.poses = np.tile(np.eye(4), (2, 1, 1))
        self.poses[0, :3, 3] = [2, 3, 4]
        self.poses[1, :3, 3] = [5, 3, 4]

    def test_inverse_rt(self):
        R = np.array([[0., -1., 0.], [1., 0., 0.], [0., 0., 1.]])
        camera = {"R": R, "t": [1, 2, 3]}
        np.testing.assert_allclose(experiment.cam2world(camera)[:3, :3], R.T)
        np.testing.assert_allclose(experiment.cam2world(camera)[:3, 3], [-2, 1, -3])

    def test_official_payload_and_resize(self):
        views = experiment.prepare_views(self.images, self.K, self.poses)
        for i, view in enumerate(views):
            self.assertEqual(view["intrinsics"].shape, (1, 3, 3))
            self.assertEqual(view["camera_poses"].shape, (1, 4, 4))
            self.assertEqual(view["intrinsics"].dtype, torch.float32)
            self.assertFalse(view["is_metric_scale"].item())
            np.testing.assert_allclose(view["intrinsics"][0], [[315, 0, 168.025], [0, 420, 126.025], [0, 0, 1]], atol=1e-4)
            np.testing.assert_array_equal(view["camera_poses"][0], self.poses[i])
        processed = preprocess_input_views_for_inference(views)
        for i, view in enumerate(processed):
            self.assertIn("ray_directions_cam", view)
            self.assertIn("camera_pose_quats", view)
            self.assertIn("camera_pose_trans", view)
            self.assertNotIn("intrinsics", view)
            np.testing.assert_allclose(view["camera_pose_trans"][0], self.poses[i, :3, 3])
            np.testing.assert_allclose(torch.linalg.vector_norm(view["ray_directions_cam"], dim=-1), 1, atol=1e-6)

    def test_reference_normalization(self):
        normalized, factor = experiment.reference_gauge(self.poses)
        self.assertEqual(factor, 3.)
        np.testing.assert_allclose(normalized[0], np.eye(4))
        np.testing.assert_allclose(normalized[1, :3, 3], [1, 0, 0])
        raw = (np.linalg.inv(self.poses[0]) @ self.poses)[:, :3, 3]
        official, scale = normalize_pose_translations(torch.tensor(raw[None]), return_norm_factor=True)
        np.testing.assert_allclose(official[0], normalized[:, :3, 3])
        self.assertAlmostEqual(scale.item(), factor)

    def test_diagnostic_gauge_not_overwrite(self):
        output = np.tile(np.eye(4), (2, 1, 1))
        output[1, 0, 3] = 1.5
        frozen = output.copy()
        report = experiment.gauge_validation(output, self.poses, self.K)
        self.assertAlmostEqual(report["output_world_to_sfm"]["scale"], 2.)
        self.assertLess(report["center_error"]["max"], 1e-10)
        np.testing.assert_array_equal(output, frozen)

    def test_unconditioned_has_no_hints(self):
        views = experiment.prepare_views(self.images, self.K, self.poses, False)
        self.assertTrue(all("intrinsics" not in v and "camera_poses" not in v for v in views))
        self.assertFalse(experiment.FLAGS["ignore_pose_inputs"])
        self.assertFalse(experiment.FLAGS["ignore_calibration_inputs"])
        self.assertTrue(experiment.FLAGS["ignore_pose_scale_inputs"])

    def test_official_geometry_masks_and_relative_poses(self):
        model = MapAnything.__new__(MapAnything)
        torch.nn.Module.__init__(model)
        model.geometric_input_config = {}
        model._configure_geometric_input_config(True, False, True, False, False)
        self.assertEqual(model.geometric_input_config["ray_dirs_prob"], 1.)
        self.assertEqual(model.geometric_input_config["cam_prob"], 1.)
        self.assertEqual(model.geometric_input_config["dropout_prob"], 0.)
        self.assertEqual(model.geometric_input_config["pose_scale_norm_all_prob"], 1.)
        views = preprocess_input_views_for_inference(experiment.prepare_views(self.images, self.K, self.poses))
        quats, trans, mask = model._compute_pose_quats_and_trans_for_across_views_in_ref_view(
            views, 2, torch.device("cpu"), torch.float32, 1, torch.ones(2, dtype=torch.bool))
        np.testing.assert_allclose(trans, [[0, 0, 0], [3, 0, 0]], atol=1e-6)
        self.assertTrue(mask.all())

    @unittest.skipUnless(os.environ.get("CONDITIONED_RUN"), "Optional actual-artifact audit")
    def test_actual_serialized_artifacts(self):
        audited = experiment.audit_existing(os.environ["CONDITIONED_RUN"])
        self.assertTrue(audited["passed"])
        self.assertEqual(audited["cases"]["conditioned"]["valid_pixels"], 8 * 252 * 336)

    def test_camera_mapping_preserves_projection_without_mutating_pose(self):
        rotation = np.array([[0., -1, 0], [1, 0, 0], [0, 0, 1]])
        mapping = {"scale": 2.5, "rotation": rotation.tolist(), "translation": [3, 4, 5]}
        pose = np.eye(4)
        pose[:3, 3] = [1, 2, 3]
        frozen = pose.copy()
        raw_pose = surface_experiment.camera_in_raw_gauge(pose, mapping)
        points_raw = np.array([[1., 2, 3], [-1, 2, 4]])
        points_sfm = 2.5 * points_raw @ rotation.T + [3, 4, 5]
        sfm_camera = (points_sfm-pose[:3, 3]) @ pose[:3, :3]
        raw_camera = (points_raw-raw_pose[:3, 3]) @ raw_pose[:3, :3]
        np.testing.assert_allclose(sfm_camera, 2.5 * raw_camera)
        np.testing.assert_allclose(sfm_camera[:, :2]/sfm_camera[:, 2:], raw_camera[:, :2]/raw_camera[:, 2:])
        np.testing.assert_array_equal(pose, frozen)

    @unittest.skipUnless(os.environ.get("CONDITIONED_EXPORTS"), "Optional frozen-export audit")
    def test_actual_exports_are_byte_identical(self):
        import json
        from pathlib import Path
        for directory in os.environ["CONDITIONED_EXPORTS"].split(os.pathsep):
            directory = Path(directory)
            report = json.loads((directory / "run.json").read_text())
            self.assertEqual(experiment.baseline.sha256(directory / "predictions.npz"), report["source_predictions_sha256"])
            self.assertTrue(report["raw_npz_byte_identical"])
            self.assertEqual([s["sourceFrame"] for s in report["heldout"]], list(range(11, 16)))
            evaluation = json.loads((directory / "heldout-evaluation.json").read_text())
            self.assertEqual(evaluation["input_run_sha256"], experiment.baseline.sha256(directory / "run.json"))
            for frame in evaluation["frames"]:
                self.assertTrue(frame["localized"])
                self.assertFalse(set(frame["fit_ids"]) & set(frame["test_ids"]))


if __name__ == "__main__":
    torch.set_num_threads(2)
    unittest.main()
