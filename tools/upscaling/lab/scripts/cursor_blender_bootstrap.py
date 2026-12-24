"""Enable the installed local addon in a dedicated Blender GUI session."""
import bpy
import addon_utils

addon_utils.enable('blender_mcp', default_set=True, persistent=True)
prefs = bpy.context.preferences.addons['blender_mcp'].preferences
prefs.telemetry_consent = False
for name in ('polyhaven', 'hyper3d', 'hunyuan3d', 'sketchfab', 'tripo', 'meshy', 'polypizza'):
    setattr(bpy.context.scene, 'blendermcp_use_' + name, False)
bpy.ops.wm.save_userpref()
print('CURSOR_EXPERIMENT: addon enabled, telemetry consent false, external services disabled', flush=True)
