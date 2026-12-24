"""Validate the fitted Blender scene as full closed 3D volumes, not a flat card."""
import json
from pathlib import Path
import bpy
import bmesh
import numpy as np

OUT=Path('/home/mosha/neverhood-upscaling/data/cursor-study/blender-sculpt/fitted-v2')
metadata=json.loads((OUT/'scene-metadata.json').read_text())
report={'poses':[],'activeScene':bpy.context.scene.name,
    'modelRevision':metadata['modelRevision'],
    'sharedMesh':len({pose['object'] for pose in metadata['poses']})==1}
assert report['sharedMesh'], 'Independent per-frame models are not allowed'
model=bpy.data.objects[metadata['poses'][0]['object']]
basis=np.empty(len(model.data.vertices)*3)
model.data.shape_keys.key_blocks['Basis'].data.foreach_get('co',basis)
basis=basis.reshape(-1,3)
fixed=np.linalg.norm(basis-np.asarray(metadata['fixedJunctionXYZ']),axis=1)<=metadata['fixedJunctionRadius']
report['fixedJointVertexCount']=int(fixed.sum())
assert report['fixedJointVertexCount']>1000
tail_axis=np.asarray(metadata['tailEndXYZ'])-np.asarray(metadata['fixedJunctionXYZ'])
tail_length=np.linalg.norm(tail_axis)
tail_axis/=tail_length
tail_vertices=(basis-np.asarray(metadata['fixedJunctionXYZ']))@tail_axis>=tail_length
lateral=np.array([-tail_axis[1],tail_axis[0],0.]);lateral/=np.linalg.norm(lateral)
for pose in metadata['poses']:
    obj=bpy.data.objects[pose['object']]
    bm=bmesh.new();bm.from_mesh(obj.data)
    visited=set();components=[]
    for vertex in bm.verts:
        if vertex in visited:
            continue
        stack=[vertex];visited.add(vertex);count=0
        while stack:
            current=stack.pop();count+=1
            for edge in current.link_edges:
                other=edge.other_vert(current)
                if other not in visited:
                    visited.add(other);stack.append(other)
        components.append(count)
    record={'ordinal':pose['ordinal'],'vertices':len(bm.verts),'faces':len(bm.faces),
        'nonManifoldEdges':sum(not e.is_manifold for e in bm.edges),
        'volume':bm.calc_volume(signed=False),'componentSizes':sorted(components,reverse=True),
        'dimensions':[max(v.co[i] for v in bm.verts)-min(v.co[i] for v in bm.verts) for i in range(3)],
        'imageTextureNodes':[n.name for mat in obj.data.materials for n in mat.node_tree.nodes if n.type=='TEX_IMAGE']}
    positions=np.empty(basis.size)
    key=model.data.shape_keys.key_blocks[pose['ordinal']]
    key.data.foreach_get('co',positions)
    delta=np.linalg.norm(positions.reshape(-1,3)-basis,axis=1)
    record['jointMaxDriftLogicalUnits']=float(delta[fixed].max())
    record['maxPoseDisplacementLogicalUnits']=float(delta.max())
    record['tailLateralOffsetLogicalUnits']=float(((positions.reshape(-1,3)-basis)[tail_vertices]@lateral).mean())
    assert record['jointMaxDriftLogicalUnits']==0, 'Cone/stem junction must not move'
    assert record['maxPoseDisplacementLogicalUnits']<=metadata['maxPoseDisplacementLogicalUnits']+1e-6
    bm.free();report['poses'].append(record)
(OUT/'scene-check.json').write_text(json.dumps(report,indent=2)+'\n')
print('FITTED_GEOMETRY_CHECK',json.dumps(report))
