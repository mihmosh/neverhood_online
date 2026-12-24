#!/usr/bin/env python3
"""Resume room preparation on bounded CUDA FP32; retain verified CPU predictions."""
import argparse
import json
from pathlib import Path
import time

from PIL import Image
import torch

from animation_benchmark import get_model
from gpu_sprite_smoke import cuda_frame, check_process_budget
from room_pack import WORK, PACK, publish, save, sha


def initialize(model_name='RealESRNet_x4plus'):
    if torch.__version__ != '2.5.1+cu121' or not torch.cuda.is_available():
        raise RuntimeError('Use the separately verified torch2.5.1+cu121 environment')
    torch.cuda.set_per_process_memory_fraction(.20, 0)
    torch.backends.cuda.matmul.allow_tf32 = False
    torch.backends.cudnn.allow_tf32 = False
    torch.backends.cudnn.deterministic = True
    torch.backends.cudnn.benchmark = False
    torch.use_deterministic_algorithms(True)
    torch.manual_seed(0)
    torch.set_num_threads(1)
    model, info = get_model(model_name)
    model = model.to(device='cuda:0', dtype=torch.float32).eval()
    info.update({'device': 'cuda:0', 'gpu': torch.cuda.get_device_name(0), 'precision': 'float32',
                 'threads': 1, 'allocatorFraction': .20, 'processMemoryLimitMiB': 1024,
                 'batch': 1, 'tf32': False, 'cudnnBenchmark': False})
    return model, info


def predict(model, image):
    try:
        torch.cuda.reset_peak_memory_stats()
        output = cuda_frame(model, image)
        torch.cuda.synchronize()
        process_memory = check_process_budget()
        return output, {'configuration': 'full-frame',
                        'peakAllocatedBytes': torch.cuda.max_memory_allocated(),
                        'peakReservedBytes': torch.cuda.max_memory_reserved(),
                        'processMemoryMiB': process_memory}
    except (torch.cuda.OutOfMemoryError, RuntimeError) as error:
        if not isinstance(error, torch.cuda.OutOfMemoryError) and 'budget' not in str(error):
            raise
        torch.cuda.empty_cache()
        # Only an OOM/budget failure enables this separately recorded configuration.
        tile, halo = 64, 16
        result = Image.new('RGBA', (image.width * 4, image.height * 4))
        peak_allocated = peak_reserved = peak_process = 0
        for y in range(0, image.height, tile):
            for x in range(0, image.width, tile):
                right, bottom = min(image.width, x + tile), min(image.height, y + tile)
                left, top = max(0, x - halo), max(0, y - halo)
                edge_x, edge_y = min(image.width, right + halo), min(image.height, bottom + halo)
                torch.cuda.reset_peak_memory_stats()
                patch = cuda_frame(model, image.crop((left, top, edge_x, edge_y)))
                patch = patch.crop(((x-left)*4, (y-top)*4, (right-left)*4, (bottom-top)*4))
                result.paste(patch, (x*4, y*4))
                peak_allocated = max(peak_allocated, torch.cuda.max_memory_allocated())
                peak_reserved = max(peak_reserved, torch.cuda.max_memory_reserved())
                peak_process = max(peak_process, check_process_budget() or 0)
        return result, {'configuration': 'tiled-oom-fallback', 'tile': tile, 'halo': halo,
                        'reason': str(error), 'peakAllocatedBytes': peak_allocated,
                        'peakReservedBytes': peak_reserved, 'processMemoryMiB': peak_process,
                        'note': 'Not asserted numerically equivalent to full-frame inference'}


def save_png(image, file):
    temporary = file.with_suffix('.tmp.png')
    image.save(temporary)
    temporary.replace(file)


def run():
    manifest_file = WORK / 'manifest.json'
    manifest = json.loads(manifest_file.read_text())
    report_file = WORK / 'gpu-run.json'
    if report_file.exists():
        report = json.loads(report_file.read_text())
        if report['sourceManifestSHA256'] != sha(manifest_file):
            raise ValueError('Refuse resume against changed source manifest')
    else:
        report = {'sourceManifestSHA256': sha(manifest_file), 'jobs': {}, 'private': True,
                  'mediaUploaded': False, 'status': 'running',
                  'originalCPUCache': {j['id']: sha(WORK / 'cache' / (j['id'] + '.png'))
                                       for j in manifest['jobs'] if (WORK / 'cache' / (j['id'] + '.png')).exists()}}
    model, info = initialize()
    report['model'] = info
    save(report_file, report)
    started = time.monotonic()
    for index, job in enumerate(manifest['jobs']):
        source = WORK / job['file']
        if sha(source) != job['sha256']:
            raise ValueError('Input SHA256 mismatch')
        cache = WORK / 'cache' / (job['id'] + '.png')
        expected_size = tuple(v * 4 for v in job['size'])
        neural = None
        if cache.exists():
            try:
                with Image.open(cache) as image:
                    image.load()
                    if image.size != expected_size or image.mode != 'RGBA':
                        raise ValueError('Invalid cached dimensions/mode')
                    neural = image.copy()
            except (OSError, ValueError):
                # Preserve evidence of a process interrupted during an earlier save.
                cache.rename(cache.with_suffix(f'.interrupted-{time.time_ns()}.png'))
        if neural is not None and job['id'] not in report['jobs'] and job['id'] not in report['originalCPUCache']:
            # A previous CUDA invocation stopped after writing the PNG but before
            # checkpointing its origin. Recompute only that unrecorded prediction.
            neural = None
        if neural is None:
            if job['opaque']:
                raise RuntimeError('Opaque background must retain its already completed CPU tiled prediction')
            tick = time.monotonic()
            neural, metrics = predict(model, Image.open(source).convert('RGBA'))
            if neural.size != expected_size:
                raise ValueError('CUDA output dimension failure')
            save_png(neural, cache)
            report['jobs'][job['id']] = {'origin': 'cuda-fp32', 'inputSHA256': job['sha256'],
                'outputSHA256': sha(cache), 'resource': job['resource'], 'frame': job['frame'],
                'seconds': round(time.monotonic()-tick, 4), **metrics}
        elif job['id'] not in report['jobs']:
            if sha(cache) != report['originalCPUCache'][job['id']]:
                raise ValueError('Original CPU prediction changed during resume')
            report['jobs'][job['id']] = {'origin': 'retained-cpu-cache', 'inputSHA256': job['sha256'],
                                         'outputSHA256': sha(cache)}
        elif sha(cache) != report['jobs'][job['id']]['outputSHA256']:
            raise ValueError('Resumed prediction changed after provenance was recorded')
        for entry in (e for e in manifest['entries'] if e['job'] == job['id']):
            if entry['kind'] == 'background':
                save_png(neural.convert('RGB'), PACK / 'backgrounds/realesrnet.png')
            else:
                sprite = neural.transpose(Image.Transpose.FLIP_LEFT_RIGHT) if entry['flipX'] else neural
                canvas = Image.new('RGBA', (entry['width'], entry['height']))
                canvas.paste(sprite, (0, 0))
                name = __import__('hashlib').sha256(entry['key'].encode()).hexdigest() + '.png'
                save_png(canvas, PACK / 'images' / name)
        if index % 10 == 0 or index == len(manifest['jobs'])-1:
            publish(manifest)
            save(report_file, report)
            print(f'GPU room jobs {index+1}/{len(manifest["jobs"])}: {job["resource"]} frame {job["frame"]}', flush=True)
    report['status'] = 'complete'
    report['elapsedThisInvocationSeconds'] = round(time.monotonic()-started, 3)
    report['retainedCPUJobs'] = sum(j['origin'] == 'retained-cpu-cache' for j in report['jobs'].values())
    report['gpuJobs'] = sum(j['origin'] == 'cuda-fp32' for j in report['jobs'].values())
    save(report_file, report)
    publish(manifest)
    print(json.dumps({'status': 'complete', 'jobs': len(report['jobs']),
                      'retainedCPUJobs': report['retainedCPUJobs'], 'gpuJobs': report['gpuJobs'],
                      'seconds': report['elapsedThisInvocationSeconds']}, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.parse_args()
    run()
