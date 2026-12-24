"""Build an actual rounded cone and sausage, then join for clay sculpting.

Geometry starts exclusively from Blender cone, frustum and sphere primitives.
No projected extrusion, traced outline, relief, source colors or image textures.
"""
import json
import math
import shutil
from pathlib import Path

import bpy
import bmesh
from mathutils import Vector

ROOT = Path('/home/mosha/neverhood-upscaling')
OUT = ROOT / 'data/cursor-study/blender-sculpt'
OUT.mkdir(parents=True, exist_ok=True)
baseline = OUT / 'uniform-shaft-baseline'
if (OUT / 'cursor-sculpt.blend').exists() and not baseline.exists():
    baseline.mkdir()
    for name in ('cursor-sculpt.blend', 'model-metadata.json', 'scene-check.json', 'validation.json',
                 'RESULTS.md', 'comparison-contact.png', 'volume-check.png') + tuple(
                     f'r4-f{i}-sculpt-512.png' for i in range(3)):
        source = OUT / name
        if source.exists():
            shutil.copy2(source, baseline / name)
scene = bpy.context.scene
for obj in list(scene.objects):
    bpy.data.objects.remove(obj, do_unlink=True)

parts, construction = [], []
axis = Vector((-.84, .47, -.27)).normalized()
root_rotation = axis.to_track_quat('Z', 'Y')
tail_direction_world = Vector((.69, -.71, .15)).normalized()
tail_direction = root_rotation.inverted() @ tail_direction_world
archive = bpy.data.collections.new('Construction - round cone and sausage primitives')
scene.collection.children.link(archive)
archive.hide_render = True
archive.hide_viewport = True


def retain(obj, label):
    obj.name = label
    bpy.context.view_layer.update()
    construction.append({'name': label, 'dimensions': list(obj.dimensions)})
    copy = obj.copy()
    copy.data = obj.data.copy()
    archive.objects.link(copy)
    copy.name = 'SOURCE ' + label
    parts.append(obj)


# Full circular cross sections. The head is a cone, not a flattened wedge.
bpy.ops.mesh.primitive_cone_add(vertices=96, radius1=7.7, radius2=.16,
    depth=15.3, end_fill_type='NGON', location=(0, 0, 7.65))
cone = bpy.context.object
bevel = cone.modifiers.new('Roll cone tip and base edges', 'BEVEL')
bevel.width, bevel.segments = .6, 5
bpy.ops.object.modifier_apply(modifier=bevel.name)
retain(cone, 'Cone - full round clay arrowhead')

neck_radius, end_radius = 3.3, 4.9
bpy.ops.mesh.primitive_cone_add(vertices=64, radius1=neck_radius, radius2=end_radius, depth=9.5,
    end_fill_type='NGON', location=tail_direction*7.25)
bpy.context.object.rotation_mode = 'QUATERNION'
bpy.context.object.rotation_quaternion = tail_direction.to_track_quat('Z', 'Y')
bpy.ops.object.transform_apply(location=False, rotation=True, scale=True)
retain(bpy.context.object, 'Sausage - round frustum, narrow neck to broad end')
for distance, radius, depth_scale, label in ((2.5, neck_radius, 1, 'Narrow round shoulder of sausage'),
                               (12.0, end_radius, .50, 'Broad rounded pressed end of sausage')):
    bpy.ops.mesh.primitive_uv_sphere_add(segments=48, ring_count=32, radius=radius, location=tail_direction*distance)
    obj = bpy.context.object
    obj.scale.z = depth_scale
    obj.rotation_mode = 'QUATERNION'
    obj.rotation_quaternion = tail_direction.to_track_quat('Z', 'Y')
    bpy.ops.object.transform_apply(location=False, rotation=True, scale=True)
    retain(obj, label)

bpy.ops.object.select_all(action='DESELECT')
for obj in parts:
    obj.select_set(True)
bpy.context.view_layer.objects.active = cone
bpy.ops.object.join()
model = cone
model.name = 'Cursor - sculptable cone and sausage'
bpy.ops.object.transform_apply(location=True, rotation=True, scale=True)
# Fuse the overlapping real volumes. This removes internal surfaces, not depth.
model.data.remesh_voxel_size = .16
bpy.ops.object.voxel_remesh()
smooth = model.modifiers.new('Meld clay junction and soften tool marks', 'SMOOTH')
smooth.factor, smooth.iterations = .65, 5
bpy.ops.object.modifier_apply(modifier=smooth.name)

# Small authored irregularities in three dimensions, never screen-space slabs.
for vertex in model.data.vertices:
    x, y, z = vertex.co
    radius = math.hypot(x, y)
    theta = math.atan2(y, x)
    if z < 0:
        vertex.co.x += .18*math.sin(-z*.34)
        radial = 1 + .025*math.sin(theta*3 + z*.45)
        vertex.co.x *= radial
        vertex.co.y *= radial
    else:
        radial = 1 + .025*math.sin(theta*3 + z*.35)
        vertex.co.x *= radial
        vertex.co.y *= radial
    # Bend the cone's axis toward its heel, keeping the tip fixed. This is
    # proportional 3D clay editing: each round section moves as a whole.
    heel_weight = max(0, min(1, 1-z/15.3)) if z >= 0 else math.exp(z/2)
    local_bend = root_rotation.inverted() @ Vector((-1.0, -.5, .05))
    vertex.co += local_bend * heel_weight
for face in model.data.polygons:
    face.use_smooth = True
model.data.update()

model.shape_key_add(name='Basis')
for ordinal, sign in ((1, 1), (2, -1)):
    key = model.shape_key_add(name=f'Hand clay pose {ordinal}')
    for point in key.data:
        x, y, z = point.co
        if z < 0:
            point.co.x += sign*.16*math.sin(-z*.26)
            point.co.y *= 1+sign*.018
        else:
            point.co.x *= 1+sign*.018
            point.co.y *= 1-sign*.014
    for frame in (1, 2, 3):
        key.value = 1.0 if frame == ordinal+1 else 0.0
        key.keyframe_insert('value', frame=frame)
for curve in model.data.shape_keys.animation_data.action.fcurves:
    for key in curve.keyframe_points:
        key.interpolation = 'CONSTANT'


def linear(c):
    return c/12.92 if c <= .04045 else ((c+.055)/1.055)**2.4


def material(name, color, texture=False):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    nodes, links = mat.node_tree.nodes, mat.node_tree.links
    bsdf = next(n for n in nodes if n.type == 'BSDF_PRINCIPLED')
    bsdf.inputs['Base Color'].default_value = tuple(linear(c) for c in color)+(1,)
    bsdf.inputs['Roughness'].default_value = .68
    bsdf.inputs['Specular IOR Level'].default_value = .23
    if texture:
        tex = nodes.new('ShaderNodeTexCoord')
        noise = nodes.new('ShaderNodeTexNoise')
        noise.inputs['Scale'].default_value = 5
        noise.inputs['Detail'].default_value = 2
        links.new(tex.outputs['Object'], noise.inputs['Vector'])
        bump = nodes.new('ShaderNodeBump')
        bump.inputs['Strength'].default_value = .10
        bump.inputs['Distance'].default_value = .025
        links.new(noise.outputs['Fac'], bump.inputs['Height'])
        links.new(bump.outputs['Normal'], bsdf.inputs['Normal'])
    return mat


neutral = material('Neutral clay - volume check', (.59, .59, .59))
pink = material('Pink clay - one real material, no painted shading', (.98, .84, .79), True)
model.data.materials.clear()
model.data.materials.append(pink)
model['pinkMaterial'] = pink.name
model['neutralMaterial'] = neutral.name

# Fit orientation and translation of the real 3D object, not its cross sections.
model.rotation_mode = 'QUATERNION'
model.rotation_quaternion = root_rotation
model.location = (0, 2, 0)
model['method'] = 'Round arrowhead cone + tapered circular frustum (narrow neck, broad end) + rounded sphere ends, fused and sculpted in 3D'
model['neckRadius'], model['endRadius'] = neck_radius, end_radius
model['noSourceDerivedGeometry'] = True

camera_data = bpy.data.cameras.new('Fixed reference camera')
camera_data.type, camera_data.ortho_scale = 'ORTHO', 32
camera = bpy.data.objects.new('Reference Camera', camera_data)
scene.collection.objects.link(camera)
camera.location = (0, 0, 65)
camera.rotation_euler = (0, 0, 0)
scene.camera = camera
for name, location, energy, size in (
    ('Large soft key', (-22, 30, 30), 25000, 16),
    ('Weak fill', (15, 0, 25), 1000, 20),
):
    data = bpy.data.lights.new(name, 'AREA')
    data.energy, data.size = energy, size
    obj = bpy.data.objects.new(name, data)
    scene.collection.objects.link(obj)
    obj.location = location
    obj.rotation_euler = (-obj.location).to_track_quat('-Z', 'Y').to_euler()

for ordinal in range(3):
    image = bpy.data.images.load(str(ROOT / f'data/cursor-study/sheets/6520a400/r4-f{ordinal}-native.png'), check_existing=True)
    image.pack()
    ref = bpy.data.objects.new(f'REFERENCE ONLY r4-f{ordinal}', None)
    scene.collection.objects.link(ref)
    ref.empty_display_type = 'IMAGE'
    ref.data, ref.empty_display_size = image, 32
    ref.location = (0, 0, -15)
    ref.color[3] = .5
    ref.hide_render = ref.hide_viewport = True

scene.render.engine = 'CYCLES'
scene.cycles.device, scene.cycles.samples = 'CPU', 128
scene.cycles.use_denoising = False
scene.cycles.seed, scene.cycles.use_animated_seed = 17, False
scene.render.threads_mode, scene.render.threads = 'FIXED', 4
scene.render.resolution_x = scene.render.resolution_y = 512
scene.render.resolution_percentage = 100
scene.render.film_transparent = True
scene.render.image_settings.file_format = 'PNG'
scene.render.image_settings.color_mode = 'RGBA'
scene.view_settings.view_transform, scene.view_settings.look = 'Standard', 'None'
scene.world.use_nodes = True
background = next(n for n in scene.world.node_tree.nodes if n.type == 'BACKGROUND')
background.inputs['Color'].default_value = (.25, .17, .15, 1)
background.inputs['Strength'].default_value = .16
scene.frame_start, scene.frame_end = 1, 3
scene.render.fps, scene.render.fps_base = 1000, 82
scene['method'] = model['method']
scene['logicalSize'], scene['hotspot'] = [32, 32], [3, 7]
scene['resource'], scene['row'] = '6520a400', 4
scene['reviewStatus'] = 'Real primitive sculpt experiment; not approved or integrated'
scene.frame_set(1)
scene.render.filepath = str(OUT / 'r4-f0-sculpt-512.png')
bpy.context.view_layer.update()

bm = bmesh.new()
bm.from_mesh(model.data)
report = {'method': model['method'], 'sourceUsedAs': 'Reference images only',
    'shaftRadii': {'nearArrowhead': neck_radius, 'freeEnd': end_radius},
    'constructionPrimitives': construction, 'vertices': len(bm.verts), 'faces': len(bm.faces),
    'nonManifoldEdges': sum(not e.is_manifold for e in bm.edges), 'volume': bm.calc_volume(signed=False),
    'axis': list(axis), 'tailAxis': list(tail_direction_world), 'basePosition': list(model.location),
    'localDimensions': [max(v.co[i] for v in bm.verts)-min(v.co[i] for v in bm.verts) for i in range(3)]}
bm.free()
(OUT / 'model-metadata.json').write_text(json.dumps(report, indent=2)+'\n')
bpy.context.view_layer.objects.active = model
bpy.ops.object.select_all(action='DESELECT')
model.select_set(True)
for screen in bpy.data.screens:
    for area in screen.areas:
        if area.type == 'VIEW_3D':
            space = area.spaces.active
            space.region_3d.view_location = model.location
            space.region_3d.view_distance = 36
            space.region_3d.view_rotation = Vector((25, -35, 30)).to_track_quat('Z', 'Y')
bpy.ops.wm.save_as_mainfile(filepath=str(OUT / 'cursor-sculpt.blend'))
print('ROUND_PRIMITIVE_SCULPT_BUILT', json.dumps(report))
