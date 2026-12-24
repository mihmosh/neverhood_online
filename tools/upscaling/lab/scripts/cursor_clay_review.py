"""Independent review of actual Blender renders, not the fitter's approximation."""
import hashlib
import json
from pathlib import Path
import numpy as np
from PIL import Image,ImageDraw,ImageFont
from room_baselines import mask_metrics

ROOT=Path(__file__).resolve().parents[1]
STUDY=ROOT/'data/cursor-study'
OUT=STUDY/'blender-sculpt/fitted-v2'
FONT=ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',14)


def resize(image,size):
    return image.convert('RGBa').resize(size,Image.Resampling.LANCZOS).convert('RGBA')


def main():
    contact=Image.new('RGB',(1088,936),'#282422')
    draw=ImageDraw.Draw(contact)
    for i,title in enumerate(('Original nearest','Previous 84% model','One mesh / fixed joint','Native hi-res alpha')):
        draw.text((272*i+8,12),title,font=FONT,fill='white')
    report={'modelRevision':'tail-swing-v4','animationStrategy':'one-mesh-fixed-joint-tail-swing',
        'frames':[],'logicalSize':[32,32],'hotspot':[3,7],'exportHotspot':[12,28]}
    animation=[];sprites=[]
    sheet=Image.new('RGBA',(384,128))
    for frame in range(3):
        source_path=STUDY/f'sheets/6520a400/r4-f{frame}-native.png'
        source=Image.open(source_path).convert('RGBA').resize((128,128),Image.Resampling.NEAREST)
        previous=Image.open(STUDY/f'blender-sculpt/r4-f{frame}-sculpt-128.png').convert('RGBA')
        master=Image.open(OUT/f'f{frame}-clay-1024.png').convert('RGBA')
        candidate=resize(master,(128,128))
        candidate.save(OUT/f'f{frame}-clay-128.png')
        sheet.alpha_composite(candidate,(frame*128,0));sprites.append(candidate)
        a=np.asarray(source)[:,:,3]>=128;b=np.asarray(candidate)[:,:,3]>=128
        overlay=np.zeros((128,128,4),dtype=np.uint8)
        overlay[a&b]=(226,217,199,255);overlay[a&~b]=(244,81,94,255);overlay[b&~a]=(62,182,231,255)
        overlay=Image.fromarray(overlay)
        overlay.save(OUT/f'f{frame}-pixel-reference-difference-128.png')
        alpha=Image.open(OUT/f'f{frame}-alpha-1024.png')
        alpha_preview=Image.fromarray(np.uint8(np.asarray(alpha).astype(float)/257)).convert('RGBA')
        row=Image.new('RGB',(1088,292),'#282422');rd=ImageDraw.Draw(row)
        for col,image in enumerate((source,previous,master,alpha_preview)):
            panel=Image.new('RGBA',(256,256),(42,39,38,255))
            panel.alpha_composite(image.resize((256,256),Image.Resampling.NEAREST if col==0 else Image.Resampling.LANCZOS))
            row.paste(panel.convert('RGB'),(col*272+8,24))
            rd.text((col*272+8,3),f'r4 / original ordinal {frame}',font=FONT,fill='#c8bdae')
        contact.paste(row,(0,40+frame*292));animation.append(row)
        native=resize(master,(32,32));native_array=np.asarray(native)/255
        original=np.array(Image.open(source_path).convert('RGBA'))/255
        valid=(original[:,:,3]>.5)&(native_array[:,:,3]>.9)
        weights=np.array([.2126,.7152,.0722])
        true_lum=original[:,:,:3]@weights;pred_lum=native_array[:,:,:3]@weights
        true_bright=(true_lum>.75)&valid;pred_bright=(pred_lum>.75)&valid
        bright_iou=(true_bright&pred_bright).sum()/max(1,(true_bright|pred_bright).sum())
        report['frames'].append({'ordinal':frame,'sourceSHA256':hashlib.sha256(source_path.read_bytes()).hexdigest(),
            'masterSHA256':hashlib.sha256((OUT/f'f{frame}-clay-1024.png').read_bytes()).hexdigest(),
            'mask':mask_metrics(source,candidate),'nativeRGBMAE':float(np.abs(original[:,:,:3]-native_array[:,:,:3])[valid].mean()),
            'nativeLuminanceMAE':float(np.abs(true_lum-pred_lum)[valid].mean()),'brightRegionIoU':float(bright_iou)})
    draw.text((8,914),'One shared mesh and fixed joint. Smooth Blender master and native alpha; only original pixels use nearest.',font=FONT,fill='#c8bdae')
    contact.save(OUT/'comparison-contact.png')
    animation[0].save(OUT/'comparison-animation.webp',save_all=True,append_images=animation[1:],duration=82,lossless=True,loop=0)
    sprites[0].save(OUT/'cursor-animation.webp',save_all=True,append_images=sprites[1:],duration=82,lossless=True,loop=0)
    sheet.save(OUT/'sprite-sheet-128.png')
    masks=[np.asarray(sprite)[:,:,3]>=128 for sprite in sprites]
    report['temporalAlphaIoU']=[float((a&b).sum()/(a|b).sum()) for a,b in zip(masks,masks[1:]+masks[:1])]
    centers=[np.array(np.where(mask)).mean(axis=1)/4 for mask in masks]
    report['temporalCentroidDriftLogicalPixels']=[float(np.linalg.norm(a-b)) for a,b in zip(centers,centers[1:]+centers[:1])]
    (OUT/'validation.json').write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps(report,indent=2))


if __name__=='__main__':
    main()
