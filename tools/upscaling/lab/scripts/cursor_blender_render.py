"""Render the constructed experiment via MCP; bounded CPU-only Cycles work."""
import json
import time
from pathlib import Path

import bpy
from mathutils import Vector

OUT = Path('/home/mosha/neverhood-upscaling/data/cursor-study/blender-r4')
scene = bpy.context.scene
poses = [bpy.data.objects[f'r4-f{frame}'] for frame in range(3)]
camera = scene.camera
timings = []
for variant, material in (
    ('guided', bpy.data.materials['Source-guided clay - retains native shading']),
    ('uniform', bpy.data.materials['Authored pink clay - geometry diagnostic']),
):
    for obj in poses:
        obj.data.materials[0] = material
    for frame in range(3):
        scene.frame_set(frame + 1)
        scene.render.filepath = str(OUT / f'r4-f{frame}-{variant}-512.png')
        started = time.monotonic()
        bpy.ops.render.render(write_still=True)
        timings.append({'variant': variant, 'ordinal': frame, 'seconds': time.monotonic() - started})

scene.frame_set(1)
camera.location = (20, -24, 55)
camera.rotation_euler = (Vector((0, 0, 0)) - camera.location).to_track_quat('-Z', 'Y').to_euler()
scene.render.filepath = str(OUT / 'r4-f0-oblique-uniform-512.png')
bpy.ops.render.render(write_still=True)
camera.location = (0, 0, 65)
camera.rotation_euler = (0, 0, 0)
for obj in poses:
    obj.data.materials[0] = bpy.data.materials['Source-guided clay - retains native shading']
scene.render.filepath = str(OUT / 'r4-f0-guided-512.png')
(OUT / 'render-timings.json').write_text(json.dumps(timings, indent=2) + '\n')
print('CURSOR_RENDERS_COMPLETE', json.dumps(timings))
