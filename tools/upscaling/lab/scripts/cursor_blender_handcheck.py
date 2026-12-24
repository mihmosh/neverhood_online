"""Check saved hand model, reference projection, geometry and material provenance."""
import json
from pathlib import Path

import bpy
import bmesh
from bpy_extras.object_utils import world_to_camera_view

OUT = Path('/home/mosha/neverhood-upscaling/data/cursor-study/blender-handmodel')
scene = bpy.context.scene
scene.frame_set(1)
bpy.context.view_layer.update()
report = {'cameraLocation': list(scene.camera.location),
    'cameraEuler': list(scene.camera.rotation_euler), 'meshes': [], 'frameVisibility': []}
for obj in scene.objects:
    if obj.type == 'MESH':
        mesh = obj.evaluated_get(bpy.context.evaluated_depsgraph_get()).to_mesh()
        bm = bmesh.new()
        bm.from_mesh(mesh)
        report['meshes'].append({'name': obj.name, 'nonManifoldEdges': sum(not e.is_manifold for e in bm.edges),
            'vertices': len(bm.verts), 'volume': bm.calc_volume(signed=False)})
        bm.free()
        obj.evaluated_get(bpy.context.evaluated_depsgraph_get()).to_mesh_clear()
for frame in range(1, 4):
    scene.frame_set(frame)
    report['frameVisibility'].append([o.name for o in scene.objects if o.type == 'MESH' and not o.hide_render])
scene.frame_set(1)
obj = bpy.data.objects['r4-f0-hand-formed-arrowhead']
p = world_to_camera_view(scene, scene.camera, obj.matrix_world @ obj.data.vertices[0].co)
report['firstControlVertexProjectedPixels'] = [p.x*512, (1-p.y)*512]
report['imageTextureNodesOnMeshes'] = [n.name for o in scene.objects if o.type == 'MESH'
    for m in o.data.materials if m and m.use_nodes for n in m.node_tree.nodes if n.type == 'TEX_IMAGE']
(OUT / 'scene-check.json').write_text(json.dumps(report, indent=2)+'\n')
print('HAND_MODEL_CHECK', json.dumps(report))
