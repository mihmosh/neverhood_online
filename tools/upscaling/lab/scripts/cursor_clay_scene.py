"""Build fitted round solids in a NEW Blender scene, preserving the open study."""
import json
import sys
import importlib
from pathlib import Path

import bpy
import bmesh
import numpy as np
from mathutils import Vector

ROOT = Path('/home/mosha/neverhood-upscaling')
OUT = ROOT/'data/cursor-study/blender-sculpt/fitted-v2'
sys.path.insert(0, str(ROOT/'scripts'))
import cursor_clay_geometry
importlib.reload(cursor_clay_geometry)
surfaces=cursor_clay_geometry.surfaces

fit = json.loads((OUT/'fit-parameters.json').read_text())
scene = bpy.data.scenes.new('Fitted round clay cursor v2')
bpy.context.window.scene = scene
scene.render.engine = 'CYCLES'
scene.cycles.device, scene.cycles.samples = 'CPU', 128
scene.cycles.use_denoising = False
scene.cycles.seed = 17
scene.cycles.use_animated_seed = False
scene.render.threads_mode, scene.render.threads = 'FIXED', 4
scene.render.resolution_x = scene.render.resolution_y = 1024
scene.render.resolution_percentage = 100
scene.render.film_transparent = True
scene.render.image_settings.file_format = 'PNG'
scene.render.image_settings.color_mode = 'RGBA'
scene.render.image_settings.color_depth = '16'
scene.view_settings.view_transform, scene.view_settings.look = 'Standard', 'None'
scene.world = bpy.data.worlds.new('Local clay warm ambient')
scene.world.use_nodes = True
background = scene.world.node_tree.nodes.get('Background')
background.inputs['Color'].default_value = (1, .12, .08, 1)
background.inputs['Strength'].default_value = .18
scene.frame_start, scene.frame_end = 1, 3
scene.render.fps, scene.render.fps_base = 1000, 82
scene['method'] = 'Rounded clay-ball nose and straight widening sausage; full circular volumes, no image-derived topology'
scene['tipRadiusLogicalUnits']=cursor_clay_geometry.TIP_RADIUS
scene['shaftCenterline']='Straight; optimizer bending disabled'
scene['logicalSize'], scene['hotspot'] = [32,32], [3,7]
scene['resource'], scene['row'] = '6520a400', 4
scene['reviewStatus'] = 'Fitting in progress'
scene['modelRevision']='tail-swing-v4'


def linear(c):
    return c/12.92 if c<=.04045 else ((c+.055)/1.055)**2.4


clay = bpy.data.materials.new('Fitted warm clay physical material')
clay.use_nodes = True
bsdf = next(n for n in clay.node_tree.nodes if n.type == 'BSDF_PRINCIPLED')
bsdf.inputs['Base Color'].default_value = tuple(linear(c) for c in (.95,.78,.72))+(1,)
bsdf.inputs['Roughness'].default_value = .7
bsdf.inputs['Specular IOR Level'].default_value = .20
coord = clay.node_tree.nodes.new('ShaderNodeTexCoord')
noise = clay.node_tree.nodes.new('ShaderNodeTexNoise')
noise.inputs['Scale'].default_value = 5
noise.inputs['Detail'].default_value = 2
bump = clay.node_tree.nodes.new('ShaderNodeBump')
bump.inputs['Strength'].default_value = .1
bump.inputs['Distance'].default_value = .025
clay.node_tree.links.new(coord.outputs['Object'], noise.inputs['Vector'])
clay.node_tree.links.new(noise.outputs['Fac'], bump.inputs['Height'])
clay.node_tree.links.new(bump.outputs['Normal'], bsdf.inputs['Normal'])

normal_mat = bpy.data.materials.new('Diagnostic only - encoded geometric normals')
normal_mat.use_nodes = True
nodes, links = normal_mat.node_tree.nodes, normal_mat.node_tree.links
nodes.clear()
normal = nodes.new('ShaderNodeNewGeometry')
scale = nodes.new('ShaderNodeVectorMath'); scale.operation='MULTIPLY'
scale.inputs[1].default_value = (.5,.5,.5)
offset = nodes.new('ShaderNodeVectorMath'); offset.operation='ADD'
offset.inputs[1].default_value = (.5,.5,.5)
emission = nodes.new('ShaderNodeEmission')
output = nodes.new('ShaderNodeOutputMaterial')
links.new(normal.outputs['Normal'], scale.inputs[0])
links.new(scale.outputs['Vector'], offset.inputs[0])
links.new(offset.outputs['Vector'], emission.inputs['Color'])
links.new(emission.outputs['Emission'], output.inputs['Surface'])

archive = bpy.data.collections.new('Fitted full circular construction solids')
scene.collection.children.link(archive)
archive.hide_render = archive.hide_viewport = True
models = []
report = {'method': scene['method'], 'modelRevision':'tail-swing-v4',
    'animationStrategy':'One connected mesh, fixed joint; center / left / right tail swing',
    'tipRadiusLogicalUnits':cursor_clay_geometry.TIP_RADIUS,
    'shaftCenterline':'straight','masterSize':[1024,1024],
    'poses': [], 'parameters': str(OUT/'fit-parameters.json'),
    'material': clay.name, 'normalMaterial': normal_mat.name}
for record in fit['frames'][:1]:
    ordinal = record['ordinal']
    parts = []
    for index,(vertices,faces) in enumerate(surfaces(record['values'], sides=96, rings=36,cap_segments=24)):
        positions = [(float(x-16),float(16-y),float(z)) for x,y,z in vertices]
        mesh = bpy.data.meshes.new(f'Fitted f{ordinal} '+('cone' if index==0 else 'tapered sausage'))
        mesh.from_pydata(positions, [], faces)
        mesh.update()
        bm=bmesh.new(); bm.from_mesh(mesh)
        bmesh.ops.recalc_face_normals(bm, faces=list(bm.faces))
        bm.to_mesh(mesh); bm.free()
        obj=bpy.data.objects.new(mesh.name,mesh)
        scene.collection.objects.link(obj)
        original=obj.copy(); original.data=mesh.copy()
        archive.objects.link(original)
        original.name='Construction '+obj.name
        parts.append(obj)
    bpy.ops.object.select_all(action='DESELECT')
    for obj in parts:
        obj.select_set(True)
    bpy.context.view_layer.objects.active=parts[0]
    bpy.ops.object.join()
    obj=parts[0]
    obj.name=f'Fitted clay pose {ordinal}'
    obj.data.remesh_voxel_size=.065
    bpy.ops.object.voxel_remesh()
    smooth=obj.modifiers.new('Soften fused clay joint','SMOOTH')
    smooth.factor, smooth.iterations=.25,2
    bpy.ops.object.modifier_apply(modifier=smooth.name)
    # Very sharp cone tips can leave tiny detached voxel islands. Remove only
    # negligible remeshing debris, never large structural pieces or image regions.
    bm=bmesh.new();bm.from_mesh(obj.data)
    visited=set();components=[]
    for vertex in bm.verts:
        if vertex in visited:
            continue
        stack=[vertex];visited.add(vertex);component=[]
        while stack:
            current=stack.pop();component.append(current)
            for edge in current.link_edges:
                other=edge.other_vert(current)
                if other not in visited:
                    visited.add(other);stack.append(other)
        components.append(component)
    components.sort(key=len,reverse=True)
    assert all(len(c)<len(components[0])*.001 for c in components[1:]), 'Disconnected main clay masses'
    debris=[v for component in components[1:] for v in component]
    if debris:
        bmesh.ops.delete(bm,geom=debris,context='VERTS')
    bm.to_mesh(obj.data);bm.free()
    for polygon in obj.data.polygons:
        polygon.use_smooth=True
    obj.data.materials.clear(); obj.data.materials.append(clay)
    obj.hide_render=obj.hide_viewport=False
    obj['parameterProvenance']='Low-dimensional parameters of full circular solids; reference only in objective'
    obj['originalOrdinal']=ordinal
    bm=bmesh.new();bm.from_mesh(obj.data)
    report['poses'].append({'ordinal':ordinal, 'object':obj.name, 'vertices':len(bm.verts),
        'faces':len(bm.faces),'nonManifoldEdges':sum(not edge.is_manifold for edge in bm.edges),
        'volume':bm.calc_volume(signed=False), 'projectedApproximationIoU':record['projectedIoU']})
    bm.free()
    models.append(obj)

# Reuse the same vertices and the same attachment in every pose. No frame gets
# a separately optimized cone, neck, orientation, depth, or remeshing operation.
model=models[0]
p=fit['frames'][0]['parameters']
junction=np.array([p['neck_x']-16,16-p['neck_y'],p['head_dz']+.1])
tip=np.array([p['tip_x']-16,16-p['tip_y'],0])
tail_end=np.array([p['end_x']-16,16-p['end_y'],p['head_dz']+p['stem_dz']])
vertices=np.array([tuple(v.co) for v in model.data.vertices])
model.shape_key_add(name='Basis')
for ordinal in (1,2):
    shape=model.shape_key_add(name=f'Clay pose {ordinal} - fixed joint')
    moved=cursor_clay_geometry.coherent_pose(vertices,junction,tip,ordinal,tail_end)
    shape.data.foreach_set('co',moved.ravel())
    for frame in (1,2,3):
        shape.value=1. if frame==ordinal+1 else 0.
        shape.keyframe_insert('value',frame=frame)
for curve in model.data.shape_keys.animation_data.action.fcurves:
    for key in curve.keyframe_points:
        key.interpolation='CONSTANT'
report['fixedJunctionXYZ']=junction.tolist()
report['fixedJunctionRadius']=5.
report['maxPoseDisplacementLogicalUnits']=.8
report['tailEndXYZ']=tail_end.tolist()
report['tailSwingLogicalUnits']=.8
for ordinal in (1,2):
    report['poses'].append(dict(report['poses'][0],ordinal=ordinal))

camera_data=bpy.data.cameras.new('Fitted fixed 32x32 orthographic camera')
camera_data.type,camera_data.ortho_scale='ORTHO',32
camera=bpy.data.objects.new('Fitted reference camera',camera_data)
scene.collection.objects.link(camera)
camera.location=(0,0,90);camera.rotation_euler=(0,0,0)
scene.camera=camera
for name,position,energy,size in (
    ('Fitted key',(-26,32,55),65000,12),('Fitted fill',(25,0,45),900,20)):
    data=bpy.data.lights.new(name,'AREA');data.energy=energy;data.size=size
    light=bpy.data.objects.new(name,data);scene.collection.objects.link(light)
    light.location=position
    light.rotation_euler=(Vector((0,0,10))-light.location).to_track_quat('-Z','Y').to_euler()
    light.hide_set(True)
scene.frame_set(1)
bpy.context.view_layer.update()
for screen in bpy.data.screens:
    for area in screen.areas:
        if area.type=='VIEW_3D':
            area.spaces.active.region_3d.view_location=(0,0,10)
            area.spaces.active.region_3d.view_distance=42
            area.spaces.active.region_3d.view_rotation=Vector((25,-35,30)).to_track_quat('Z','Y')
(OUT/'scene-metadata.json').write_text(json.dumps(report,indent=2)+'\n')
bpy.ops.wm.save_as_mainfile(filepath=str(OUT/'cursor-fitted.blend'))
print('FITTED_SCENE_READY',json.dumps(report))
