"""Verify the actual primitive sculpt in Blender, including radial roundness."""
import hashlib
import json
from pathlib import Path

import bpy
import bmesh
from mathutils import Vector

ROOT = Path('/home/mosha/neverhood-upscaling')
OUT = ROOT / 'data/cursor-study/blender-sculpt'
scene = bpy.context.scene
model = bpy.data.objects['Cursor - sculptable cone and sausage']
metadata = json.loads((OUT / 'model-metadata.json').read_text())
bm = bmesh.new()
bm.from_mesh(model.data)
report = {'method': model['method'], 'vertices': len(bm.verts), 'faces': len(bm.faces),
    'nonManifoldEdges': sum(not e.is_manifold for e in bm.edges),
    'volume': bm.calc_volume(signed=False), 'crossSections': [], 'frameShapeKeys': [],
    'cameraLocation': list(scene.camera.location), 'cameraEuler': list(scene.camera.rotation_euler),
    'sourceHashes': []}
assert report['nonManifoldEdges'] == 0 and report['volume'] > 0
for z in (4, 7, 10):
    points = [v.co for v in bm.verts if abs(v.co.z-z) < .12]
    dx = max(p.x for p in points)-min(p.x for p in points)
    dy = max(p.y for p in points)-min(p.y for p in points)
    ratio = dx/dy
    report['crossSections'].append({'part': 'cone', 'localZ': z, 'width': dx, 'depth': dy, 'ratio': ratio})
    assert .85 < ratio < 1.15, 'Cone must retain full, near-round sections'
tail = model.rotation_quaternion.inverted() @ Vector(metadata['tailAxis'])
tail.normalize()
u = tail.cross(Vector((0, 0, 1))).normalized()
v = tail.cross(u).normalized()
shaft_sections = []
for distance in (4.5, 7, 10):
    points = [vertex.co for vertex in bm.verts if abs(vertex.co.dot(tail)-distance) < .12]
    width = max(p.dot(u) for p in points)-min(p.dot(u) for p in points)
    depth = max(p.dot(v) for p in points)-min(p.dot(v) for p in points)
    section = {'part': 'sausage', 'axisDistance': distance,
        'width': width, 'depth': depth, 'ratio': width/depth}
    shaft_sections.append(section)
    report['crossSections'].append(section)
    assert .85 < width/depth < 1.15, 'Sausage must retain a full, near-round section'
report['shaftTaper'] = {'nearDiameter': (shaft_sections[0]['width']+shaft_sections[0]['depth'])/2,
    'farDiameter': (shaft_sections[-1]['width']+shaft_sections[-1]['depth'])/2}
assert report['shaftTaper']['farDiameter'] > report['shaftTaper']['nearDiameter'] * 1.2
bm.free()
for frame in (1, 2, 3):
    scene.frame_set(frame)
    values = [float(key.value) for key in model.data.shape_keys.key_blocks][1:]
    report['frameShapeKeys'].append(values)
assert report['frameShapeKeys'] == [[0, 0], [1, 0], [0, 1]]
scene.frame_set(1)
report['imageTextureNodes'] = [n.name for mat in model.data.materials
    for n in mat.node_tree.nodes if n.type == 'TEX_IMAGE']
assert not report['imageTextureNodes']
assert abs(scene.camera.rotation_euler.z) < 1e-6
for ordinal in range(3):
    path = ROOT / f'data/cursor-study/sheets/6520a400/r4-f{ordinal}-native.png'
    report['sourceHashes'].append(hashlib.sha256(path.read_bytes()).hexdigest())
report['telemetryConsent'] = bpy.context.preferences.addons['blender_mcp'].preferences.telemetry_consent
assert report['telemetryConsent'] is False
report['optionalIntegrations'] = {name: bool(getattr(scene, 'blendermcp_use_'+name))
    for name in ('polyhaven', 'hyper3d', 'hunyuan3d', 'sketchfab', 'tripo', 'meshy', 'polypizza')}
assert not any(report['optionalIntegrations'].values())
(OUT / 'scene-check.json').write_text(json.dumps(report, indent=2)+'\n')
print('ROUND_SCULPT_CHECK_PASSED', json.dumps(report))
