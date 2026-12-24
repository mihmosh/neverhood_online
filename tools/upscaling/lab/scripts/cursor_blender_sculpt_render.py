"""Render a real cone-and-sausage sculpt from the reference and multiple sides."""
import json
import time
from pathlib import Path

import bpy
from mathutils import Vector

OUT = Path('/home/mosha/neverhood-upscaling/data/cursor-study/blender-sculpt')
scene = bpy.context.scene
camera = scene.camera
model = bpy.data.objects['Cursor - sculptable cone and sausage']
timings = []
camera.location, camera.rotation_euler = (0, 0, 65), (0, 0, 0)
model.data.materials[0] = bpy.data.materials[model['pinkMaterial']]
for ordinal in range(3):
    scene.frame_set(ordinal+1)
    scene.render.filepath = str(OUT / f'r4-f{ordinal}-sculpt-512.png')
    started = time.monotonic()
    bpy.ops.render.render(write_still=True)
    timings.append({'ordinal': ordinal, 'seconds': time.monotonic()-started})

scene.frame_set(1)
model.data.materials[0] = bpy.data.materials[model['neutralMaterial']]
check_data = bpy.data.lights.new('Temporary volume inspection fill', 'AREA')
check_data.energy, check_data.size = 9000, 20
check_light = bpy.data.objects.new('Temporary volume inspection fill', check_data)
scene.collection.objects.link(check_light)
for name, location in (
    ('reference-neutral', (0, 0, 65)),
    ('oblique-neutral', (28, -28, 42)),
    ('side-neutral', (40, 25, 4)),
    ('back-neutral', (0, 0, -65)),
):
    camera.location = location
    camera.rotation_euler = ((Vector((-2, 1, 0))-camera.location).to_track_quat('-Z', 'Y').to_euler()
        if name != 'reference-neutral' else (0, 0, 0))
    check_light.location = camera.location + Vector((-10, 12, 0))
    check_light.rotation_euler = (-check_light.location).to_track_quat('-Z', 'Y').to_euler()
    scene.render.filepath = str(OUT / (name+'.png'))
    bpy.ops.render.render(write_still=True)
bpy.data.objects.remove(check_light, do_unlink=True)
bpy.data.lights.remove(check_data)
camera.location, camera.rotation_euler = (0, 0, 65), (0, 0, 0)
model.data.materials[0] = bpy.data.materials[model['pinkMaterial']]
scene.render.filepath = str(OUT / 'r4-f0-sculpt-512.png')
(OUT / 'render-timings.json').write_text(json.dumps(timings, indent=2)+'\n')
print('ROUND_SCULPT_RENDERED', json.dumps(timings))
