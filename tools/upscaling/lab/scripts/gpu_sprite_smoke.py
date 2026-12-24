#!/usr/bin/env python3
"""Private, bounded three-sprite CUDA comparison; never writes the room pack."""
import argparse
import gc
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import traceback

import numpy as np
from PIL import Image, ImageDraw
from scipy import ndimage
import torch
from torch.nn import functional as F

from animation_benchmark import digest, get_model, neural_frame

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / 'data/room1-hd/work-v1'
BASE = ROOT / 'data/gpu-upscale'
CPU_PYTHON = Path('/tmp/kilo/neverhood-sr-cpu/bin/python')


def save(path, value):
    path.write_text(json.dumps(value, indent=2) + '\n')


def smi():
    result = {}
    for name, args in [('gpu', ['--query-gpu=name,memory.total,memory.used,utilization.gpu', '--format=csv']),
                       ('processes', ['--query-compute-apps=pid,process_name,used_gpu_memory', '--format=csv'])]:
        try:
            result[name] = subprocess.check_output(['nvidia-smi', *args], text=True, timeout=10).strip()
        except (OSError, subprocess.SubprocessError) as error:
            result[name] = str(error)
    return result


def check_process_budget():
    try:
        rows = subprocess.check_output(['nvidia-smi', '--query-compute-apps=pid,used_gpu_memory',
                                        '--format=csv,noheader,nounits'], text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    for row in rows.splitlines():
        pid, memory = [part.strip() for part in row.split(',')]
        if pid == str(os.getpid()) and memory.isdigit():
            if int(memory) > 1024:
                raise RuntimeError(f'Process GPU memory {memory}MiB exceeds 1GiB total budget; stopped')
            return int(memory)
    return None


def select_jobs(manifest):
    jobs = manifest['jobs']
    lever = next(j for j in jobs if j['resource'] == '04a98c36' and j['size'] == [49, 49])
    sleep = next(j for j in jobs if j['resource'] == '5a38c110' and j['size'][1] == 49)
    tall = max((j for j in jobs if j['resource'] == '527ac970'
                and 60 <= j['size'][0] <= 181 and 120 <= j['size'][1] <= 200),
               key=lambda j: j['size'][1])
    return [lever, sleep, tall]


def cuda_frame(model, image):
    width, height = image.size
    extended = Image.new('RGBA', (max(9, width), max(9, height)))
    extended.paste(image, (0, 0))
    rgba = np.asarray(extended)
    visible = rgba[:, :, 3] > 0
    if not visible.any():
        return Image.new('RGBA', (width * 4, height * 4))
    indices = ndimage.distance_transform_edt(~visible, return_distances=False, return_indices=True)
    rgb = rgba[:, :, :3].copy()
    rgb[~visible] = rgb[tuple(indices[:, ~visible])]

    def infer(array):
        tensor = torch.from_numpy(array.astype(np.float32).transpose(2, 0, 1).copy() / 255).unsqueeze(0)
        tensor = F.pad(tensor, (8, 8, 8, 8), mode='reflect')
        tensor = tensor.to(device='cuda:0', dtype=next(model.parameters()).dtype)
        with torch.inference_mode():
            output = model(tensor)[0, :, 32:-32, 32:-32].clamp(0, 1).float().cpu().numpy().transpose(1, 2, 0)
        if not np.isfinite(output).all():
            raise ValueError('Nonfinite CUDA output')
        return Image.fromarray(np.rint(output * 255).astype(np.uint8))

    color = infer(rgb).convert('RGBA')
    alpha = np.asarray(extended.getchannel('A'))
    color.putalpha(infer(np.repeat(alpha[:, :, None], 3, axis=2)).convert('L'))
    return color.crop((0, 0, width * 4, height * 4))


def differences(reference, candidate):
    if reference.size != candidate.size:
        raise ValueError('Output dimensions differ')
    delta = np.abs(np.asarray(reference).astype(np.int16) - np.asarray(candidate).astype(np.int16))
    result = {'dimensionsExact': True, 'size': list(candidate.size)}
    for label, values in [('rgb', delta[:, :, :3]), ('alpha', delta[:, :, 3])]:
        result[label] = {'mae255': float(values.mean()), 'max255': int(values.max()),
                         'channelsDifferent': int(np.count_nonzero(values)),
                         'channelsAbove1of255': int(np.count_nonzero(values > 1)), 'channels': values.size}
    result['alphaExact'] = result['alpha']['channelsDifferent'] == 0
    return result


def comparison(directory, job):
    files = ['input.png', 'cpu.png', 'cuda-fp32.png', 'cuda-fp16.png']
    images = [Image.open(directory / file).convert('RGBA') for file in files]
    size = images[1].size
    images[0] = images[0].resize(size, Image.Resampling.NEAREST)
    board = Image.new('RGB', (size[0] * 4, size[1] + 24), '#444850')
    draw = ImageDraw.Draw(board)
    for i, (file, image) in enumerate(zip(files, images)):
        draw.text((i * size[0] + 4, 4), file, fill='white')
        board.paste(image, (i * size[0], 24), image.getchannel('A'))
    board.save(directory / 'comparison.png')


def cpu_reference(output):
    report = json.loads((output / 'report.json').read_text())
    torch.set_num_threads(4)
    torch.set_num_interop_threads(1)
    torch.manual_seed(0)
    torch.use_deterministic_algorithms(True)
    model, info = get_model('RealESRNet_x4plus')
    records = []
    for job in report['jobs']:
        directory = output / job['id']
        if (directory / 'cpu.png').exists():
            continue
        started = time.perf_counter()
        neural_frame(model, Image.open(directory / 'input.png')).save(directory / 'cpu.png')
        records.append({'job': job['id'], 'seconds': time.perf_counter() - started})
        print(f"CPU reference {job['resource']}: {records[-1]['seconds']:.3f}s", flush=True)
    save(output / 'cpu-runtime.json', {'model': info, 'python': sys.executable, 'jobs': records})


def run():
    os.umask(0o077)
    BASE.mkdir(mode=0o700, exist_ok=True)
    output = BASE / 'smoke-v1'
    version = 1
    while output.exists():
        version += 1
        output = BASE / f'smoke-v{version}'
    output.mkdir(mode=0o700)
    log = (output / 'run.log').open('w', buffering=1)

    def event(message):
        print(message, flush=True)
        print(message, file=log, flush=True)

    manifest_path = WORK / 'manifest.json'
    manifest = json.loads(manifest_path.read_text())
    jobs = select_jobs(manifest)
    report = {'private': True, 'mediaUploaded': False, 'status': 'running', 'directory': str(output),
              'torch': torch.__version__, 'cudaRuntime': torch.version.cuda,
              'python': sys.executable, 'checkpoint': {}, 'jobs': jobs, 'results': [],
              'sourceManifestSHA256': digest(manifest_path), 'sourceBinding': manifest['sourceBinding'],
              'scriptHashes': {name: digest(ROOT / 'scripts' / name) for name in
                               ['gpu_sprite_smoke.py', 'animation_benchmark.py', 'neural_sprite.py']},
              'settings': {'memoryFraction': .25, 'batch': 1, 'scale': 4, 'tf32': False,
                           'cudnnDeterministic': True, 'cudnnBenchmark': False, 'timedIterations': 3,
                           'configuration': 'full-frame; no tiling or fallback',
                           'rgb': 'nearest foreground extension; reflect 8 source pixels; crop 32 output pixels',
                           'alpha': 'separate grayscale RGB network inference then Pillow L conversion',
                           'quantization': 'float32 clamp/round to uint8 after inference, including FP16 outputs'},
              'caution': 'Numeric agreement is not automatic aesthetic or temporal approval.', 'nvidiaBefore': smi()}
    save(output / 'report.json', report)
    event(f'Output: {output}')
    try:
        if torch.__version__ != '2.5.1+cu121' or not torch.cuda.is_available():
            raise RuntimeError('Requires exact torch 2.5.1+cu121 and available CUDA')
        torch.cuda.set_per_process_memory_fraction(.25, 0)
        torch.backends.cuda.matmul.allow_tf32 = False
        torch.backends.cudnn.allow_tf32 = False
        torch.backends.cudnn.deterministic = True
        torch.backends.cudnn.benchmark = False
        torch.use_deterministic_algorithms(True)
        torch.manual_seed(0)
        torch.set_num_threads(1)
        report['memoryCapBytes'] = int(torch.cuda.get_device_properties(0).total_memory * .25)
        report['device'] = torch.cuda.get_device_name(0)
        for job in jobs:
            source = WORK / job['file']
            if digest(source) != job['sha256'] or job['opaque']:
                raise ValueError('Unexpected source hash or opaque input')
            image = Image.open(source).convert('RGBA')
            if list(image.size) != job['size'] or not set(np.unique(np.asarray(image)[:, :, 3])).issubset({0, 255}):
                raise ValueError('Input dimensions or binary alpha invalid')
            directory = output / job['id']
            directory.mkdir(mode=0o700)
            shutil.copyfile(source, directory / 'input.png')
            cache = WORK / 'cache' / (job['id'] + '.png')
            if cache.exists():
                cached = Image.open(cache)
                if cached.mode != 'RGBA' or cached.size != (image.width * 4, image.height * 4):
                    raise ValueError('Invalid existing CPU cache')
                shutil.copyfile(cache, directory / 'cpu.png')
                job['cpuReference'] = {'runtime': 'existing room work/cache; see work/model.json',
                                       'path': str(cache), 'sha256': digest(cache)}
            else:
                job['cpuReference'] = {'runtime': 'isolated torch2.5.1+cpu, four threads', 'cacheAvailable': False}
        for precision in ['fp32', 'fp16']:
            torch.cuda.empty_cache()
            torch.cuda.reset_peak_memory_stats()
            torch.cuda.synchronize()
            started = time.perf_counter()
            model, info = get_model('RealESRNet_x4plus')
            report['checkpoint'] = info
            model = model.to(device='cuda:0', dtype=torch.float32 if precision == 'fp32' else torch.float16)
            torch.cuda.synchronize()
            load_seconds = time.perf_counter() - started
            report[f'{precision}LoadSeconds'] = load_seconds
            for job in jobs:
                image = Image.open(output / job['id'] / 'input.png').convert('RGBA')
                torch.cuda.reset_peak_memory_stats()
                torch.cuda.synchronize()
                started = time.perf_counter()
                cuda_frame(model, image)
                torch.cuda.synchronize()
                warmup_seconds = time.perf_counter() - started
                process_memory = check_process_budget()
                timings = []
                for _ in range(3):
                    torch.cuda.synchronize()
                    started = time.perf_counter()
                    candidate = cuda_frame(model, image)
                    torch.cuda.synchronize()
                    timings.append(time.perf_counter() - started)
                    process_memory = check_process_budget()
                path = output / job['id'] / f'cuda-{precision}.png'
                candidate.save(path)
                result = {'job': job['id'], 'resource': job['resource'], 'size': job['size'], 'precision': precision,
                          'warmupSeconds': warmup_seconds, 'steadySeconds': timings,
                          'steadyMeanSeconds': sum(timings) / len(timings),
                          'peakAllocatedBytes': torch.cuda.max_memory_allocated(),
                          'peakReservedBytes': torch.cuda.max_memory_reserved(),
                          'processMemoryMiB': process_memory,
                          'nvidia': smi(), 'candidateSHA256': digest(path)}
                report['results'].append(result)
                save(output / 'report.json', report)
                event(f"{precision} {job['resource']} {job['size']}: warmup {warmup_seconds:.3f}s, steady {result['steadyMeanSeconds']:.3f}s, peak {result['peakAllocatedBytes']/2**20:.1f}MiB")
            del model
            gc.collect()
            torch.cuda.empty_cache()
        save(output / 'report.json', report)
        missing = [j for j in jobs if not (output / j['id'] / 'cpu.png').exists()]
        if missing:
            if not CPU_PYTHON.exists():
                raise RuntimeError('Existing isolated CPU reference interpreter is unavailable')
            result = subprocess.run([str(CPU_PYTHON), str(Path(__file__).resolve()), '--cpu-reference', str(output)],
                                    text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=1800)
            event(result.stdout)
            result.check_returncode()
        for result in report['results']:
            directory = output / result['job']
            result['versusCPU'] = differences(Image.open(directory / 'cpu.png'),
                                              Image.open(directory / f"cuda-{result['precision']}.png"))
            result['cpuSHA256'] = digest(directory / 'cpu.png')
        for job in jobs:
            directory = output / job['id']
            job['fp16VersusFP32'] = differences(Image.open(directory / 'cuda-fp32.png'), Image.open(directory / 'cuda-fp16.png'))
            comparison(directory, job)
        report['status'] = 'complete'
    except Exception as error:
        report['status'] = 'oom-stopped' if isinstance(error, torch.cuda.OutOfMemoryError) else 'failed'
        report['error'] = str(error)
        event(traceback.format_exc())
    finally:
        report['nvidiaAfter'] = smi()
        save(output / 'report.json', report)
        event(f"Status: {report['status']}; report: {output / 'report.json'}")
        log.close()
    return 0 if report['status'] == 'complete' else 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cpu-reference', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.cpu_reference:
        cpu_reference(args.cpu_reference)
    else:
        sys.exit(run())
