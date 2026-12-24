"""Render fitted geometry, and a true geometric normal pass for lighting study."""
import json
from pathlib import Path
import bpy

OUT=Path('/home/mosha/neverhood-upscaling/data/cursor-study/blender-sculpt/fitted-v2')
scene=bpy.context.scene
metadata=json.loads((OUT/'scene-metadata.json').read_text())
clay=bpy.data.materials[metadata['material']]
normal=bpy.data.materials[metadata['normalMaterial']]
scene.use_nodes=True
tree=scene.node_tree
tree.nodes.clear()
layers=tree.nodes.new('CompositorNodeRLayers')
composite=tree.nodes.new('CompositorNodeComposite')
tree.links.new(layers.outputs['Image'],composite.inputs['Image'])
alpha_output=tree.nodes.new('CompositorNodeOutputFile')
alpha_output.base_path=str(OUT)
alpha_output.format.file_format='PNG'
alpha_output.format.color_mode='BW'
alpha_output.format.color_depth='16'
alpha_output.file_slots[0].save_as_render=False
alpha_output.format.color_management='OVERRIDE'
alpha_output.format.view_settings.view_transform='Raw'
alpha_output.format.view_settings.look='None'
tree.links.new(layers.outputs['Alpha'],alpha_output.inputs[0])
for ordinal in range(3):
    scene.frame_set(ordinal+1)
    obj=bpy.data.objects[metadata['poses'][ordinal]['object']]
    obj.data.materials[0]=clay
    scene.view_settings.view_transform='Standard'
    scene.render.resolution_x=scene.render.resolution_y=1024
    scene.render.image_settings.color_depth='16'
    alpha_output.file_slots[0].path=f'f{ordinal}-alpha-1024-'
    alpha_output.mute=False
    scene.render.filepath=str(OUT/f'f{ordinal}-clay-1024.png')
    bpy.ops.render.render(write_still=True)
    alpha_generated=OUT/f'f{ordinal}-alpha-1024-{ordinal+1:04d}.png'
    alpha_generated.replace(OUT/f'f{ordinal}-alpha-1024.png')
    alpha_output.mute=True
    obj.data.materials[0]=normal
    scene.view_settings.view_transform='Raw'
    scene.render.resolution_x=scene.render.resolution_y=512
    scene.render.image_settings.color_depth='8'
    scene.render.filepath=str(OUT/f'f{ordinal}-normals-512.png')
    bpy.ops.render.render(write_still=True)
    obj.data.materials[0]=clay
scene.view_settings.view_transform='Standard'
scene.render.resolution_x=scene.render.resolution_y=1024
scene.render.image_settings.color_depth='16'
scene.frame_set(1)
alpha_output.file_slots[0].path='f0-alpha-1024-'
alpha_output.mute=False
scene.render.filepath=str(OUT/'f0-clay-1024.png')
bpy.ops.wm.save_as_mainfile(filepath=str(OUT/'cursor-fitted.blend'))
print('FITTED_GEOMETRY_AND_NORMALS_RENDERED')
