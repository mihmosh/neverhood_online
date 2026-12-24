"""Build a separate private, shared-image WebP pack from an existing runtime pack."""
import argparse
import hashlib
import io
import json
import struct
import time
from pathlib import Path

import numpy as np
from PIL import Image, __version__ as pillow_version, features


def build(source, output, quality=90, resume=False):
    source, output = Path(source).resolve(), Path(output).resolve()
    if output.is_relative_to(source) or (output.exists() and (not resume or (output / "room-pack.json").exists())):
        raise ValueError("Output must be a new directory, separate from the source pack")
    manifest_bytes = (source / "room-pack.json").read_bytes()
    manifest = json.loads(manifest_bytes)
    if manifest.get("version") != 1 or manifest.get("private") is not True:
        raise ValueError("Expected a private v1 runtime pack")
    state = {"sourceManifestSHA256": hashlib.sha256(manifest_bytes).hexdigest(), "quality": quality,
             "codec": "webp", "method": 4, "alpha": "exact", "transparentRGB": "zero",
             "pillow": pillow_version, "libwebp": features.version("webp"), "algorithm": 1}
    existed = output.exists()
    output.mkdir(parents=True, exist_ok=resume)
    if any(path.name not in ("images", ".build-state.json", ".images.jsonl") for path in output.iterdir()):
        raise ValueError("Partial output contains unexpected files")
    state_file = output / ".build-state.json"
    if existed and (not state_file.is_file() or json.loads(state_file.read_text()) != state):
        raise ValueError("Partial output belongs to another source or encoding configuration")
    state_file.write_text(json.dumps(state))
    journal = output / ".images.jsonl"
    completed = {}
    if journal.exists():
        for line in journal.read_text().splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            completed[record["id"]] = record["sha256"]
    (output / "images").mkdir(exist_ok=resume)
    resources = {}
    bindings, backgrounds = [], []
    original_bytes = 0
    visible_errors, samples = 0, 0
    started = time.monotonic()
    inputs = [(entry, False) for entry in manifest["entries"]] + [(entry, True) for entry in manifest["backgrounds"]]
    for index, (old, background) in enumerate(inputs):
        relative = Path(old["file"])
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("Unsafe source path")
        path = (source / relative).resolve(strict=True)
        if not path.is_relative_to(source):
            raise ValueError("Source path escapes pack")
        encoded = path.read_bytes()
        if hashlib.sha256(encoded).hexdigest() != old["sha256"]:
            raise ValueError(f"Source SHA256 mismatch: {relative}")
        original_bytes += len(encoded)
        with Image.open(io.BytesIO(encoded)) as full:
            if full.size != (old["width"], old["height"]):
                raise ValueError(f"Source dimensions mismatch: {relative}")
            full = full.convert("RGBA")
            # Empty frames still have a well-defined transparent 1x1 image.
            box = full.getchannel("A").getbbox() or (0, 0, 1, 1)
            pixels = np.array(full.crop(box))
        pixels[pixels[:, :, 3] == 0, :3] = 0
        height, width = pixels.shape[:2]
        prefix = struct.pack(">II", width, height)
        normal = hashlib.sha256(prefix + pixels.tobytes()).hexdigest()
        mirrored = np.ascontiguousarray(pixels[:, ::-1])
        reverse = hashlib.sha256(prefix + mirrored.tobytes()).hexdigest()
        flip = reverse < normal and not background
        identity = reverse if flip else normal
        canonical = mirrored if flip else pixels
        if identity not in resources:
            file = f"images/{identity}.webp"
            destination = output / file
            if resume and destination.exists() and identity in completed:
                data = destination.read_bytes()
                if hashlib.sha256(data).hexdigest() != completed[identity]:
                    raise ValueError(f"Resumed WebP SHA256 mismatch: {file}")
            else:
                image = Image.fromarray(canonical, "RGBA")
                buffer = io.BytesIO()
                image.save(buffer, "WEBP", quality=quality, method=4, exact=True, alpha_quality=100)
                data = buffer.getvalue()
            with Image.open(io.BytesIO(data)) as decoded:
                if decoded.format != "WEBP" or decoded.size != (width, height):
                    raise ValueError(f"Invalid WebP image: {file}")
                actual = np.array(decoded.convert("RGBA"))
            if not np.array_equal(actual[:, :, 3], canonical[:, :, 3]):
                raise ValueError(f"WebP changed alpha: {relative}")
            mask = canonical[:, :, 3] > 0
            errors = np.abs(actual[:, :, :3].astype(np.int16) - canonical[:, :, :3].astype(np.int16))
            visible_errors += int(errors[mask].sum())
            samples += int(mask.sum()) * 3
            if identity not in completed:
                destination.write_bytes(data)
                with journal.open("a", encoding="ascii") as log:
                    log.write(json.dumps({"id": identity, "sha256": hashlib.sha256(data).hexdigest()}) + "\n")
            resources[identity] = {"id": identity, "file": file, "sha256": hashlib.sha256(data).hexdigest(),
                                   "format": "webp", "width": width, "height": height}
        binding = {key: value for key, value in old.items() if key not in ("file", "sha256", "crop")}
        binding.update(image=identity, crop={"x": box[0], "y": box[1], "width": width, "height": height}, flipX=flip)
        (backgrounds if background else bindings).append(binding)
        if (index + 1) % 250 == 0:
            print(json.dumps({"room": manifest["room"], "bindings": index + 1, "images": len(resources),
                              "seconds": round(time.monotonic() - started, 1)}), flush=True)
    result = {**manifest, "version": 2, "images": list(resources.values()), "entries": bindings,
              "backgrounds": backgrounds, "encoding": state}
    # Publish the manifest last: incomplete conversions cannot be loaded as packs.
    payload = (json.dumps(result, separators=(",", ":")) + "\n").encode()
    state_file.unlink()
    if journal.exists():
        journal.unlink()
    (output / "room-pack.json").write_bytes(payload)
    image_bytes = sum((output / image["file"]).stat().st_size for image in resources.values())
    print(json.dumps({"room": manifest["room"], "bindings": len(bindings), "images": len(resources),
                      "sourcePNGBytes": original_bytes, "imageBytes": image_bytes, "manifestBytes": len(payload),
                      "visibleRGBMAE": visible_errors / max(samples, 1),
                      "seconds": round(time.monotonic() - started, 2), "output": str(output)}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--quality", type=int, choices=range(1, 101), default=90)
    parser.add_argument("--resume", action="store_true", help="Resume only an unfinished conversion in its existing output")
    args = parser.parse_args()
    build(args.source, args.output, args.quality, args.resume)
