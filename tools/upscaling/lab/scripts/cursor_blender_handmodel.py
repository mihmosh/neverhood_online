"""Hand-model the cursor from clay masses; source images are references only.

No alpha tracing, source-derived mesh, displacement map, image texture, or source
RGB material. All control points, cross sections, and colors below are authored.
Run only in the dedicated experiment Blender, via MCP.
"""
import hashlib
import json
import math
from pathlib import Path

import bpy
import bmesh
from mathutils import Vector

ROOT = Path('/home/mosha/neverhood-upscaling')
OUT = ROOT / 'data/cursor-study/blender-handmodel'
OUT.mkdir(parents=True, exist_ok=True)
scene = bpy.context.scene
for old_object in list(scene.objects):
    bpy.data.objects.remove(old_object, do_unlink=True)
scene.render.engine = 'CYCLES'
scene.cycles.device = 'CPU'
scene.cycles.samples = 128
scene.cycles.use_denoising = False
scene.cycles.seed = 17
scene.cycles.use_animated_seed = False
scene.render.threads_mode = 'FIXED'
scene.render.threads = 4
scene.render.resolution_x = scene.render.resolution_y = 512
scene.render.resolution_percentage = 100
scene.render.film_transparent = True
scene.render.image_settings.file_format = 'PNG'
scene.render.image_settings.color_mode = 'RGBA'
scene.view_settings.view_transform = 'Standard'
scene.view_settings.look = 'None'
scene.view_settings.exposure = 0
scene.world.use_nodes = True
background = next(n for n in scene.world.node_tree.nodes if n.type == 'BACKGROUND')
background.inputs['Color'].default_value = (.3, .17, .14, 1)
background.inputs['Strength'].default_value = .23
scene.frame_start, scene.frame_end = 1, 3
scene.render.fps, scene.render.fps_base = 1000, 82


def linear(c):
    return c / 12.92 if c <= .04045 else ((c + .055) / 1.055) ** 2.4


def point(x, y, z):
    return (x - 16, 16 - y, z)


def clay(name, srgb, vertex=False):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    nodes, links = mat.node_tree.nodes, mat.node_tree.links
    bsdf = next(n for n in nodes if n.type == 'BSDF_PRINCIPLED')
    bsdf.inputs['Base Color'].default_value = tuple(linear(c) for c in srgb) + (1,)
    bsdf.inputs['Roughness'].default_value = .64
    bsdf.inputs['Specular IOR Level'].default_value = .22
    if vertex:
        color = nodes.new('ShaderNodeVertexColor')
        color.layer_name = 'AuthoredClay'
        links.new(color.outputs['Color'], bsdf.inputs['Base Color'])
    coord = nodes.new('ShaderNodeTexCoord')
    noise = nodes.new('ShaderNodeTexNoise')
    noise.inputs['Scale'].default_value = 3.5
    noise.inputs['Detail'].default_value = 2
    links.new(coord.outputs['Object'], noise.inputs['Vector'])
    bump = nodes.new('ShaderNodeBump')
    bump.inputs['Strength'].default_value = .1
    bump.inputs['Distance'].default_value = .025
    links.new(noise.outputs['Fac'], bump.inputs['Height'])
    links.new(bump.outputs['Normal'], bsdf.inputs['Normal'])
    return mat


paint = clay('Hand-painted warm clay; not image-derived', (.86, .54, .47), True)
cap_clay = clay('Pressed dark end of clay stem', (.42, .235, .18))
cream = (.99, .91, .85)
rose = (.64, .28, .235)
dark = (.32, .13, .10)


def blend(a, b, t):
    return tuple(x * (1 - t) + y * t for x, y in zip(a, b))


def mesh_object(name, vertices, faces, colors, cap_faces=()):
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(vertices, [], faces)
    mesh.update()
    bm = bmesh.new()
    bm.from_mesh(mesh)
    bmesh.ops.recalc_face_normals(bm, faces=list(bm.faces))
    bm.to_mesh(mesh)
    bm.free()
    attr = mesh.color_attributes.new(name='AuthoredClay', type='FLOAT_COLOR', domain='POINT')
    for item, rgb in zip(attr.data, colors):
        item.color = tuple(linear(c) for c in rgb) + (1,)
    obj = bpy.data.objects.new(name, mesh)
    scene.collection.objects.link(obj)
    mesh.materials.append(paint)
    mesh.materials.append(cap_clay)
    for poly in mesh.polygons:
        poly.use_smooth = True
    for i in cap_faces:
        mesh.polygons[i].material_index = 1
    return obj


# Separate authored stop-motion poses. The source is used for visual comparison,
# never read to construct these outlines or cross sections.
pose_controls = [
    {'tip': (2.45, 6.75), 'shoulder': (18.1, 7.65), 'heel': (9.4, 15.4),
     'stem': [(13.7, 12.3, 2.0, 3.1), (16.6, 14.7, 1.7, 3.4),
              (20.0, 17.5, 1.6, 3.85), (23.8, 20.8, 1.5, 4.05)]},
    {'tip': (2.55, 6.7), 'shoulder': (18.0, 7.9), 'heel': (9.6, 15.6),
     'stem': [(13.8, 12.5, 2.05, 3.1), (16.8, 14.6, 1.8, 3.45),
              (20.2, 17.4, 1.7, 3.8), (23.7, 20.7, 1.45, 4.15)]},
    {'tip': (2.5, 6.8), 'shoulder': (18.2, 7.6), 'heel': (9.25, 15.5),
     'stem': [(13.5, 12.4, 1.95, 3.15), (16.5, 14.9, 1.7, 3.4),
              (19.8, 17.7, 1.55, 3.9), (23.65, 20.9, 1.6, 4.0)]},
]

objects = []
for ordinal, controls in enumerate(pose_controls):
    a, b, c = [Vector(controls[k]) for k in ('tip', 'shoulder', 'heel')]
    outline, underside = [], []
    lower = [a+Vector((2.6, 4.1)), b+Vector((2.1, 4.6)), c+Vector((2.0, 6.0))]
    # Extra near-corner points preserve the sharp gesture through clay rounding.
    for edge, (start, end) in enumerate(((a, b), (b, c), (c, a))):
        for t in (0, .12, .5, .88):
            outline.append(start.lerp(end, t))
            underside.append(lower[edge].lerp(lower[(edge+1)%3], t))
    n = len(outline)
    center = (a + b + c) / 3
    vertices, colors, faces = [], [], []
    # Bevelled wedge: dark, offset lower layer; rolled rim; slightly domed face.
    rings = [(1.0, 1.0, -.9, dark),
             (1.01, .75, .25, rose),
             (1.0, .08, 2.25, blend(rose, cream, .65)),
             (.94, 0, 2.8, cream),
             (.62, 0, 3.03, cream),
             (.22, 0, 3.08, cream)]
    for scale, depth, z, color in rings:
        for p, low in zip(outline, underside):
            q = center + (p - center) * scale + (low-p)*depth
            vertices.append(point(q.x, q.y, z))
            colors.append(color)
    faces.append(tuple(reversed(range(n))))
    for ring in range(len(rings) - 1):
        for i in range(n):
            j = (i + 1) % n
            faces.append((ring*n+i, ring*n+j, (ring+1)*n+j, (ring+1)*n+i))
    faces.append(tuple((len(rings)-1)*n+i for i in range(n)))
    head = mesh_object(f'r4-f{ordinal}-hand-formed-arrowhead', vertices, faces, colors)
    subdiv = head.modifiers.new('Smooth rolled clay edges', 'SUBSURF')
    subdiv.levels = subdiv.render_levels = 2

    vertices, colors, faces = [], [], []
    sections = []
    path = controls['stem']
    for k in range(len(path)-1):
        for t in (0, .25, .5, .75):
            sections.append(tuple(path[k][j]*(1-t)+path[k+1][j]*t for j in range(4)))
    sections.append(path[-1])
    # A compressed terminal lip, not an open tube or a sharp computer arrow.
    x, y, z, radius = sections[-1]
    sections.extend([(x+.22, y+.18, z, radius*.96), (x+.35, y+.3, z, radius*.88)])
    sides = 32
    for ring, (x, y, z, radius) in enumerate(sections):
        tangent = Vector((path[-1][0]-path[0][0], path[-1][1]-path[0][1])).normalized()
        perpendicular = Vector((-tangent.y, tangent.x))
        for i in range(sides):
            angle = 2*math.pi*i/sides
            h, w = math.sin(angle), math.cos(angle)
            # A broad flattened top and an uneven pressed underside are hand
            # authored volumes, not a displacement of the source photograph.
            squashed = math.copysign(abs(h)**.65, h)
            q = Vector((x, y)) + perpendicular*(radius*w*(1+.025*math.sin(angle*2+ring*.4)))
            q += Vector((.85, 1.4)) * (1-squashed)
            zz = z + 2.45*squashed + .06*math.sin(i*3 + ring*.6)
            vertices.append(point(q.x, q.y, zz))
            t = max(0, min(1, (h-.15)/.75))
            colors.append(blend(rose if h > -.4 else dark, cream, t))
    faces.append(tuple(reversed(range(sides))))
    for ring in range(len(sections)-1):
        for i in range(sides):
            j = (i+1) % sides
            faces.append((ring*sides+i, ring*sides+j, (ring+1)*sides+j, (ring+1)*sides+i))
    cap_faces = []
    outer = [Vector(p) for p in vertices[-sides:]]
    cap_center = sum(outer, Vector()) / sides
    previous = len(vertices)-sides
    for scale in (.82, .45, .08):
        current = len(vertices)
        for p in outer:
            q = cap_center + (p-cap_center)*scale
            vertices.append(tuple(q))
            colors.append(dark)
        for i in range(sides):
            j = (i+1)%sides
            cap_faces.append(len(faces))
            faces.append((previous+i, previous+j, current+j, current+i))
        previous = current
    cap_faces.append(len(faces))
    faces.append(tuple(previous+i for i in range(sides)))
    stem = mesh_object(f'r4-f{ordinal}-rolled-clay-stem', vertices, faces, colors, cap_faces)
    subdiv = stem.modifiers.new('Soften clay stem', 'SUBSURF')
    subdiv.levels = subdiv.render_levels = 2
    for obj in (head, stem):
        obj['modelingMethod'] = 'Hand-authored clay mass; no source alpha or RGB geometry'
        obj['originalOrdinal'] = ordinal
        for frame in range(1, 4):
            obj.hide_render = obj.hide_viewport = frame != ordinal+1
            obj.keyframe_insert('hide_render', frame=frame)
            obj.keyframe_insert('hide_viewport', frame=frame)
        for curve in obj.animation_data.action.fcurves:
            for key in curve.keyframe_points:
                key.interpolation = 'CONSTANT'
        objects.append(obj)

    # Private image reference in the scene, never connected to a render shader.
    source = ROOT / f'data/cursor-study/sheets/6520a400/r4-f{ordinal}-native.png'
    image = bpy.data.images.load(str(source), check_existing=True)
    image.pack()
    reference = bpy.data.objects.new(f'REFERENCE ONLY r4-f{ordinal}', None)
    scene.collection.objects.link(reference)
    reference.empty_display_type = 'IMAGE'
    reference.data = image
    reference.empty_display_size = 32
    reference.location = (0, 0, -5)
    reference.color[3] = .45
    reference.hide_render = True
    reference.hide_viewport = True


def aim(obj):
    obj.rotation_euler = (-obj.location).to_track_quat('-Z', 'Y').to_euler()


camera_data = bpy.data.cameras.new('Reference-matched orthographic camera')
camera_data.type, camera_data.ortho_scale = 'ORTHO', 32
camera = bpy.data.objects.new('Cursor Camera', camera_data)
scene.collection.objects.link(camera)
camera.location = (0, 0, 65)
camera.rotation_euler = (0, 0, 0)
scene.camera = camera
for name, location, energy, size in (
    ('Broad upper-left softbox', (-20, 25, 40), 17000, 15),
    ('Low fill', (15, 0, 25), 800, 20),
):
    data = bpy.data.lights.new(name, 'AREA')
    data.energy, data.size = energy, size
    obj = bpy.data.objects.new(name, data)
    scene.collection.objects.link(obj)
    obj.location = location
    aim(obj)

scene['method'] = 'Hand-formed wedge arrowhead plus rolled stem, fitted visually to native sprites'
scene['sourceUsedAs'] = 'Reference images only; no traced mask, image texture, or sampled source colors'
scene['logicalSize'], scene['hotspot'] = [32, 32], [3, 7]
scene['resource'], scene['row'] = '6520a400', 4
scene['reviewStatus'] = 'Hand-model experiment, unapproved'
scene.frame_set(1)
scene.render.filepath = str(OUT / 'r4-f0-handmodel-512.png')
bpy.ops.wm.save_as_mainfile(filepath=str(OUT / 'cursor-handmodel.blend'))

report = {'method': scene['method'], 'sourceUsedAs': scene['sourceUsedAs'], 'poseControls': pose_controls,
    'blender': bpy.app.version_string, 'device': 'CPU', 'samples': 128,
    'logicalSize': [32, 32], 'hotspot': [3, 7], 'objects': []}
for obj in objects:
    bm = bmesh.new()
    bm.from_mesh(obj.data)
    report['objects'].append({'name': obj.name, 'controlVertices': len(bm.verts),
        'nonManifoldEdges': sum(not e.is_manifold for e in bm.edges)})
    bm.free()
(OUT / 'model-metadata.json').write_text(json.dumps(report, indent=2) + '\n')
print('HAND_MODEL_BUILT', json.dumps(report))
