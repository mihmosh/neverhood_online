"""Second MCP iteration: smoother geometry and an RGB-independent clay shader."""
import json
import time
from pathlib import Path

import bpy
import bmesh
from mathutils import Vector

OUT = Path('/home/mosha/neverhood-upscaling/data/cursor-study/blender-r4')
scene = bpy.context.scene
camera = scene.camera
bpy.ops.wm.save_as_mainfile(filepath=str(OUT / 'cursor-r4-baseline.blend'), copy=True)
payload = json.loads((OUT / 'geometry-refined.json').read_text())
mat = bpy.data.materials.new('Sculpted two-tone clay - NO source RGB')
mat.use_nodes = True
nodes, links = mat.node_tree.nodes, mat.node_tree.links
bsdf = next(n for n in nodes if n.type == 'BSDF_PRINCIPLED')
bsdf.inputs['Roughness'].default_value = .62
bsdf.inputs['Specular IOR Level'].default_value = .24
geometry = nodes.new('ShaderNodeNewGeometry')
dot = nodes.new('ShaderNodeVectorMath')
dot.operation = 'DOT_PRODUCT'
dot.inputs[1].default_value = (0, 0, 1)
links.new(geometry.outputs['Normal'], dot.inputs[0])
mapping = nodes.new('ShaderNodeMapRange')
mapping.inputs['From Min'].default_value = .18
mapping.inputs['From Max'].default_value = .82
mapping.interpolation_type = 'SMOOTHERSTEP'
links.new(dot.outputs['Value'], mapping.inputs['Value'])
mix = nodes.new('ShaderNodeMixRGB')
mix.blend_type = 'MIX'


def linear(value):
    return value / 12.92 if value <= .04045 else ((value + .055) / 1.055) ** 2.4


mix.inputs[1].default_value = tuple(linear(c) for c in (.49, .22, .19)) + (1,)
mix.inputs[2].default_value = tuple(linear(c) for c in (.98, .84, .78)) + (1,)
links.new(mapping.outputs['Result'], mix.inputs[0])
links.new(mix.outputs['Color'], bsdf.inputs['Base Color'])
coords = nodes.new('ShaderNodeTexCoord')
noise = nodes.new('ShaderNodeTexNoise')
noise.inputs['Scale'].default_value = 4
noise.inputs['Detail'].default_value = 2
links.new(coords.outputs['Object'], noise.inputs['Vector'])
bump = nodes.new('ShaderNodeBump')
bump.inputs['Strength'].default_value = .1
bump.inputs['Distance'].default_value = .045
links.new(noise.outputs['Fac'], bump.inputs['Height'])
links.new(bump.outputs['Normal'], bsdf.inputs['Normal'])

summary = {'variant': 'sculpted', 'usesSourceRGB': False, 'depth': payload['depth'],
    'sigmaLogicalPixels': payload['silhouetteSmoothingSigmaLogicalPixels'], 'poses': []}
for record in payload['poses']:
    obj = bpy.data.objects[f'r4-f{record["ordinal"]}']
    mesh = bpy.data.meshes.new(obj.name + '_refined_volume')
    mesh.from_pydata(record['vertices'], [], record['faces'])
    mesh.update()
    bm = bmesh.new()
    bm.from_mesh(mesh)
    bmesh.ops.recalc_face_normals(bm, faces=list(bm.faces))
    summary['poses'].append({'ordinal': record['ordinal'], 'vertices': len(bm.verts),
        'triangles': len(bm.faces), 'nonManifoldEdges': sum(not e.is_manifold for e in bm.edges),
        'volume': bm.calc_volume(signed=False), 'sourceSHA256': record['sourceSHA256']})
    bm.to_mesh(mesh)
    bm.free()
    for polygon in mesh.polygons:
        polygon.use_smooth = True
    mesh.materials.append(mat)
    obj.data = mesh
    obj['authoredDepth'] = payload['depth']

scene['depthProvenance'] = payload['depth']
scene['materialWarning'] = 'Analytical normal-driven two-tone clay; no source RGB. Authored surface, not recovered original.'
scene.frame_set(1)
scene.render.filepath = str(OUT / 'r4-f0-sculpted-512.png')
bpy.ops.wm.save_as_mainfile(filepath=str(OUT / 'cursor-r4.blend'))
for frame in range(3):
    scene.frame_set(frame + 1)
    scene.render.filepath = str(OUT / f'r4-f{frame}-sculpted-512.png')
    started = time.monotonic()
    bpy.ops.render.render(write_still=True)
    summary['poses'][frame]['renderSeconds'] = time.monotonic() - started

scene.frame_set(1)
camera.location = (20, -24, 55)
camera.rotation_euler = (Vector((0, 0, 0)) - camera.location).to_track_quat('-Z', 'Y').to_euler()
scene.render.filepath = str(OUT / 'r4-f0-oblique-sculpted-512.png')
bpy.ops.render.render(write_still=True)
camera.location = (0, 0, 65)
camera.rotation_euler = (0, 0, 0)
scene.render.filepath = str(OUT / 'r4-f0-sculpted-512.png')
(OUT / 'refined-metadata.json').write_text(json.dumps(summary, indent=2) + '\n')
print('CURSOR_REFINEMENT_COMPLETE', json.dumps(summary))
