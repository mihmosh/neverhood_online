"""Retire independent per-frame fits; record one common sculpt and joint."""
import json
import shutil
import hashlib
from pathlib import Path

OUT=Path(__file__).resolve().parents[1]/'data/cursor-study/blender-sculpt/fitted-v2'
path=OUT/'fit-parameters.json'
fit=json.loads(path.read_text())
archive=OUT/'fit-before-coherent-junction.json'
if not archive.exists():
    archive.write_text(json.dumps(fit,indent=2)+'\n')
    rejected=OUT/'independent-poses-rejected'
    rejected.mkdir(exist_ok=True)
    for name in ('cursor-fitted.blend','scene-metadata.json','scene-check.json','validation.json',
                 'cursor-animation.webp','comparison-contact.png')+tuple(
                     f'f{i}-clay-1024.png' for i in range(3)):
        source=OUT/name
        if source.exists():
            shutil.copy2(source,rejected/name)
base=fit['frames'][0]
for frame in fit['frames']:
    frame['values']=base['values'][:]
    frame['parameters']=dict(base['parameters'])
    frame['projectedIoU']=None
    frame.pop('objective',None)
    frame.pop('previousSharpTipProjectedIoU',None)
fit['animation']={'strategy':'One common mesh and joint; center / left / right tail swing',
    'modelRevision':'tail-swing-v4','maxDisplacementLogicalUnits':.8,
    'fixedJunctionRadius':5.,'originalOrdinals':[0,1,2]}
fit['geometryGeneratorSHA256']=hashlib.sha256((Path(__file__).parent/'cursor_clay_geometry.py').read_bytes()).hexdigest()
path.write_text(json.dumps(fit,indent=2)+'\n')
print('All frames now share one sculpt, one neck and one joint; only bounded shape keys vary')
