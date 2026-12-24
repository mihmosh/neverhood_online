"""Checkpoint the prior fit and apply the user's no-needle, no-kink constraints."""
import hashlib
import json
from pathlib import Path

from cursor_clay_geometry import NAMES, TIP_RADIUS

OUT=Path(__file__).resolve().parents[1]/'data/cursor-study/blender-sculpt/fitted-v2'
path=OUT/'fit-parameters.json'
fit=json.loads(path.read_text())
archive=OUT/'fit-before-rounded-tip.json'
if not archive.exists():
    archive.write_text(json.dumps(fit,indent=2)+'\n')
for frame in fit['frames']:
    for name in ('stem_bend_x','stem_bend_y'):
        frame['parameters'][name]=0.
        frame['values'][NAMES.index(name)]=0.
    # Old sharp-nose scores do not describe the corrected geometry.
    frame['previousSharpTipProjectedIoU']=frame.pop('projectedIoU',None)
    frame['projectedIoU']=None
fit['constraints']={'tipRadiusLogicalUnits':TIP_RADIUS,'shaftCenterline':'straight',
    'masterAlpha':'Actual Blender 1024x1024 antialiased 16-bit alpha output'}
fit['geometryGeneratorSHA256']=hashlib.sha256((Path(__file__).parent/'cursor_clay_geometry.py').read_bytes()).hexdigest()
path.write_text(json.dumps(fit,indent=2)+'\n')
print('Rounded clay nose enabled; shaft bending disabled; prior scores invalidated')
