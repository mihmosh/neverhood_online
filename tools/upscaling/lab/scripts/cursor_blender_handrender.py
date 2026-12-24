"""Render the manually built cursor, retaining the reference camera afterward."""
import json
import time
from pathlib import Path

import bpy
from mathutils import Vector

OUT = Path('/home/mosha/neverhood-upscaling/data/cursor-study/blender-handmodel')
scene = bpy.context.scene
scene.camera.location = (0, 0, 65)
scene.camera.rotation_euler = (0, 0, 0)
bpy.context.view_layer.update()
timings = []
for ordinal in range(3):
    scene.frame_set(ordinal+1)
    scene.render.filepath = str(OUT / f'r4-f{ordinal}-handmodel-512.png')
    started = time.monotonic()
    bpy.ops.render.render(write_still=True)
    timings.append({'ordinal': ordinal, 'seconds': time.monotonic()-started})
scene.frame_set(1)
camera = scene.camera
camera.location = (25, -24, 55)
camera.rotation_euler = (-camera.location).to_track_quat('-Z', 'Y').to_euler()
scene.render.filepath = str(OUT / 'oblique-handmodel-512.png')
bpy.ops.render.render(write_still=True)
camera.location = (0, 0, 65)
camera.rotation_euler = (0, 0, 0)
scene.render.filepath = str(OUT / 'r4-f0-handmodel-512.png')
(OUT / 'render-timings.json').write_text(json.dumps(timings, indent=2)+'\n')
print('HAND_MODEL_RENDERED', json.dumps(timings))
