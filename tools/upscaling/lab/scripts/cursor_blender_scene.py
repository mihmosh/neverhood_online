"""Run via execute_blender_code in the dedicated experiment scene only."""
import json
from pathlib import Path

import bpy
import bmesh
from mathutils import Vector

ROOT = Path('/home/mosha/neverhood-upscaling')
OUT = ROOT / 'data/cursor-study/blender-r4'
payload = json.loads((OUT / 'geometry.json').read_text())
scene = bpy.context.scene

# The launcher uses factory-startup, never an existing user scene.
bpy.ops.object.select_all(action='SELECT')
bpy.ops.object.delete(use_global=False)
scene.render.engine = 'CYCLES'
scene.cycles.device = 'CPU'
scene.cycles.samples = 96
# The system Blender package was built without OpenImageDenoiser.
scene.cycles.use_denoising = False
scene.cycles.seed = 17
scene.cycles.use_animated_seed = False
scene.render.threads_mode = 'FIXED'
scene.render.threads = 4
scene.render.resolution_x = 512
scene.render.resolution_y = 512
scene.render.resolution_percentage = 100
scene.render.film_transparent = True
scene.render.image_settings.file_format = 'PNG'
scene.render.image_settings.color_mode = 'RGBA'
scene.render.image_settings.color_depth = '8'
scene.view_settings.view_transform = 'Standard'
scene.view_settings.look = 'None'
scene.view_settings.exposure = 0
scene.view_settings.gamma = 1
scene.render.fps = 1000
scene.render.fps_base = 82
scene.frame_start = 1
scene.frame_end = 3
scene.world.use_nodes = True
scene.world.node_tree.nodes.get('Background').inputs['Color'].default_value = (.35, .31, .30, 1)
scene.world.node_tree.nodes.get('Background').inputs['Strength'].default_value = .45


def linear(value):
    return value / 12.92 if value <= .04045 else ((value + .055) / 1.055) ** 2.4


def material(name, guided):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    nodes, links = mat.node_tree.nodes, mat.node_tree.links
    principled = next(n for n in nodes if n.type == 'BSDF_PRINCIPLED')
    principled.inputs['Base Color'].default_value = tuple(linear(c) for c in (.78, .38, .34)) + (1,)
    principled.inputs['Roughness'].default_value = .68
    principled.inputs['Specular IOR Level'].default_value = .25
    if guided:
        attr = nodes.new('ShaderNodeVertexColor')
        attr.layer_name = 'SourceColor'
        links.new(attr.outputs['Color'], principled.inputs['Base Color'])
    coord = nodes.new('ShaderNodeTexCoord')
    noise = nodes.new('ShaderNodeTexNoise')
    noise.inputs['Scale'].default_value = 5.5
    noise.inputs['Detail'].default_value = 2
    noise.inputs['Roughness'].default_value = .65
    links.new(coord.outputs['Object'], noise.inputs['Vector'])
    bump = nodes.new('ShaderNodeBump')
    bump.inputs['Strength'].default_value = .12
    bump.inputs['Distance'].default_value = .035
    links.new(noise.outputs['Fac'], bump.inputs['Height'])
    links.new(bump.outputs['Normal'], principled.inputs['Normal'])
    return mat


uniform = material('Authored pink clay - geometry diagnostic', False)
guided = material('Source-guided clay - retains native shading', True)
poses = []
for record in payload['poses']:
    mesh = bpy.data.meshes.new(f'r4_f{record["ordinal"]}_closed_volume')
    mesh.from_pydata(record['vertices'], [], record['faces'])
    mesh.update()
    bm = bmesh.new()
    bm.from_mesh(mesh)
    bmesh.ops.recalc_face_normals(bm, faces=list(bm.faces))
    bm.to_mesh(mesh)
    bm.free()
    attr = mesh.color_attributes.new(name='SourceColor', type='FLOAT_COLOR', domain='POINT')
    for item, rgb in zip(attr.data, record['sourceColorsSRGB']):
        item.color = tuple(linear(c) for c in rgb) + (1,)
    for polygon in mesh.polygons:
        polygon.use_smooth = True
    obj = bpy.data.objects.new(f'r4-f{record["ordinal"]}', mesh)
    scene.collection.objects.link(obj)
    obj.data.materials.append(guided)
    obj['sourceSHA256'] = record['sourceSHA256']
    obj['originalOrdinal'] = record['ordinal']
    obj['authoredDepth'] = payload['depth']
    for frame in range(1, 4):
        obj.hide_render = frame != record['ordinal'] + 1
        obj.hide_viewport = frame != record['ordinal'] + 1
        obj.keyframe_insert('hide_render', frame=frame)
        obj.keyframe_insert('hide_viewport', frame=frame)
    if obj.animation_data:
        for curve in obj.animation_data.action.fcurves:
            for key in curve.keyframe_points:
                key.interpolation = 'CONSTANT'
    poses.append(obj)


def aim(obj, target):
    obj.rotation_euler = (Vector(target) - obj.location).to_track_quat('-Z', 'Y').to_euler()


camera_data = bpy.data.cameras.new('Fixed orthographic 32 logical pixels')
camera_data.type = 'ORTHO'
camera_data.ortho_scale = 32
camera = bpy.data.objects.new('Cursor Camera', camera_data)
scene.collection.objects.link(camera)
camera.location = (0, 0, 65)
aim(camera, (0, 0, 0))
scene.camera = camera
for name, location, power, size in (
    ('Large soft key', (-18, 22, 32), 12500, 18),
    ('Warm fill', (20, 5, 22), 2200, 20),
):
    data = bpy.data.lights.new(name, 'AREA')
    data.energy = power
    data.shape = 'DISK'
    data.size = size
    obj = bpy.data.objects.new(name, data)
    scene.collection.objects.link(obj)
    obj.location = location
    aim(obj, (0, 0, 0))

scene['privateStudy'] = True
scene['reviewStatus'] = 'Unapproved experiment, not integrated'
scene['logicalSize'] = [32, 32]
scene['hotspot'] = [3, 7]
scene['resource'] = '6520a400'
scene['row'] = 4
scene['depthProvenance'] = payload['depth']
scene['materialWarning'] = 'Source-guided vertex colors retain original baked shading; uniform variant isolates geometry'
scene.frame_set(1)
bpy.ops.wm.save_as_mainfile(filepath=str(OUT / 'cursor-r4.blend'))

summary = {'blender': bpy.app.version_string, 'engine': scene.render.engine,
    'device': scene.cycles.device, 'samples': scene.cycles.samples, 'threads': 4,
    'masterSize': [512, 512], 'logicalSize': [32, 32], 'hotspot': [3, 7],
    'variants': ['uniform', 'guided'], 'poses': []}
for record, obj in zip(payload['poses'], poses):
    bm = bmesh.new()
    bm.from_mesh(obj.data)
    summary['poses'].append({'ordinal': record['ordinal'], 'vertices': len(bm.verts),
        'triangles': len(bm.faces), 'nonManifoldEdges': sum(not e.is_manifold for e in bm.edges),
        'volume': bm.calc_volume(signed=False), 'sourceSHA256': record['sourceSHA256']})
    bm.free()

(OUT / 'scene-metadata.json').write_text(json.dumps(summary, indent=2) + '\n')
print('CURSOR_SCENE_BUILT', json.dumps(summary))
