import hashlib
import json
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

import numpy as np
from PIL import Image

from scripts.webp_runtime_pack import build


class CompactPackTest(unittest.TestCase):
    def test_resume_checks_configuration_and_previously_encoded_hashes(self):
        with tempfile.TemporaryDirectory(dir="/tmp/kilo") as temporary:
            source, target = Path(temporary) / "old", Path(temporary) / "new"
            source.mkdir()
            manifest = {"version": 1, "private": True, "room": "Scene1001", "scale": 4,
                        "entries": [], "backgrounds": []}
            for index, color in enumerate([(220, 20, 10, 255), (20, 220, 10, 255)]):
                name = f"{index}.png"
                Image.new("RGBA", (4, 4), color).save(source / name)
                manifest["entries"].append({"key": str(index), "file": name, "width": 4, "height": 4,
                    "sha256": hashlib.sha256((source / name).read_bytes()).hexdigest()})
            (source / "room-pack.json").write_text(json.dumps(manifest))
            original = Image.Image.save
            calls = 0

            def interrupted(image, *args, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise OSError("interrupted conversion")
                return original(image, *args, **kwargs)

            with patch.object(Image.Image, "save", interrupted):
                with self.assertRaises(OSError):
                    build(source, target)
            with self.assertRaisesRegex(ValueError, "configuration"):
                build(source, target, quality=95, resume=True)
            image = next((target / "images").glob("*.webp"))
            saved = image.read_bytes()
            for replacement in (b"truncated", None):
                if replacement is None:
                    Image.new("RGBA", (4, 4), (0, 0, 250, 255)).save(image, "WEBP", quality=90)
                else:
                    image.write_bytes(replacement)
                with self.assertRaisesRegex(ValueError, "SHA256 mismatch"):
                    build(source, target, resume=True)
            image.write_bytes(saved)
            build(source, target, resume=True)
            self.assertTrue((target / "room-pack.json").is_file())
            self.assertFalse((target / ".build-state.json").exists())
            self.assertFalse((target / ".images.jsonl").exists())

    def test_shared_mirrors_padding_partial_alpha_and_distinct_upper(self):
        with tempfile.TemporaryDirectory(dir="/tmp/kilo") as temporary:
            source = Path(temporary) / "old"
            source.mkdir()
            frame = Image.new("RGBA", (12, 12))
            frame.putpixel((2, 3), (230, 40, 10, 255))
            frame.putpixel((4, 6), (30, 100, 200, 97))
            manifest = {"version": 1, "private": True, "room": "Scene1001", "scale": 4,
                        "runtimeSHA256": "a" * 64, "sourceBinding": "synthetic", "entries": [], "backgrounds": []}
            originals = []
            for index in range(4):
                image = Image.new("RGBA", (16 + 4 * index, 16))
                pose = frame.transpose(Image.Transpose.FLIP_LEFT_RIGHT) if index == 1 else frame.copy()
                if index == 2:
                    pose.putpixel((2, 3), (0, 0, 0, 0))
                if index == 3:
                    pose = Image.new("RGBA", frame.size)
                image.paste(pose)
                name = f"{index}.png"
                image.save(source / name)
                originals.append(np.array(image))
                manifest["entries"].append({"key": str(index), "file": name,
                    "width": image.width, "height": image.height, "scale": 4,
                    "sha256": hashlib.sha256((source / name).read_bytes()).hexdigest()})
            (source / "room-pack.json").write_text(json.dumps(manifest))
            target = Path(temporary) / "new"
            build(source, target)
            result = json.loads((target / "room-pack.json").read_text())
            self.assertEqual(len(result["images"]), 3)
            self.assertEqual(result["entries"][0]["image"], result["entries"][1]["image"])
            self.assertNotEqual(result["entries"][0]["flipX"], result["entries"][1]["flipX"])
            resources = {image["id"]: image for image in result["images"]}
            for entry, expected in zip(result["entries"], originals):
                with Image.open(target / resources[entry["image"]]["file"]) as encoded:
                    decoded = np.array(encoded.convert("RGBA"))
                if entry["flipX"]:
                    decoded = decoded[:, ::-1]
                actual = np.zeros_like(expected)
                crop = entry["crop"]
                actual[crop["y"]:crop["y"] + crop["height"], crop["x"]:crop["x"] + crop["width"]] = decoded
                np.testing.assert_array_equal(actual[:, :, 3], expected[:, :, 3])
            with self.assertRaises(ValueError):
                build(source, target)


if __name__ == "__main__":
    unittest.main()
