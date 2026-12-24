#!/usr/bin/env python3
"""Lever-specific straight-shaft reconstruction; not a general sprite vectorizer."""
import numpy as np
from PIL import Image
from scipy import ndimage


def lever_mask(image, scale=4):
    rgba = np.asarray(image.convert('RGBA'))
    visible = rgba[:, :, 3] > 127
    rgb = rgba[:, :, :3].astype(float)
    red = visible & (rgb[:, :, 0] > rgb[:, :, 1] * 1.5) & (rgb[:, :, 0] > rgb[:, :, 2] * 1.5)
    if red.sum() < 5:
        raise ValueError('Red lever head could not be identified')
    labels, count = ndimage.label(red)
    sizes = ndimage.sum(red, labels, range(1, count + 1))
    red = labels == (int(np.argmax(sizes)) + 1)
    head_y, head_x = np.nonzero(red)
    head = np.array([head_x.mean() + .5, head_y.mean() + .5])
    radius = max(np.ptp(head_x), np.ptp(head_y)) / 2 + 1
    y, x = np.nonzero(visible)
    points = np.column_stack((x + .5, y + .5))
    shaft = points[np.linalg.norm(points - head, axis=1) > radius * 1.6]
    if len(shaft) < 10:
        raise ValueError('Insufficient shaft evidence')
    center = shaft.mean(axis=0)
    _, vectors = np.linalg.eigh(np.cov(shaft.T))
    axis = vectors[:, -1]
    if np.dot(head - center, axis) < 0:
        axis = -axis
    normal = np.array([-axis[1], axis[0]])
    t = (shaft - center) @ axis
    residual = (shaft - center) @ normal
    start = center + axis * (t.min() - .5)
    end = center + axis * np.dot(head - center, axis)
    # Preserve the observed shaft area while replacing the staircase by one capsule.
    half_width = len(shaft) / (t.max() - t.min() + 1) / 2
    half_width = float(np.clip(half_width, .5, 3))
    supersample = 4
    factor = scale * supersample
    yy, xx = np.mgrid[:image.height * factor, :image.width * factor]
    pos = np.stack(((xx + .5) / factor, (yy + .5) / factor), axis=-1)
    delta = end - start
    u = np.clip(((pos - start) @ delta) / (delta @ delta), 0, 1)
    closest = start + u[:, :, None] * delta
    capsule = np.linalg.norm(pos - closest, axis=-1) <= half_width
    # Smooth the head at source scale, instead of tracing each source-pixel corner.
    head_region = visible & (np.hypot(*np.meshgrid(np.arange(image.width) + .5 - head[0],
                                                  np.arange(image.height) + .5 - head[1])) < radius * 1.5)
    smoothed = ndimage.gaussian_filter(head_region.astype(float), .75)
    smoothed = Image.fromarray(smoothed.astype(np.float32), mode='F').resize(
        (image.width * factor, image.height * factor), Image.Resampling.BICUBIC)
    mask = capsule | (np.asarray(smoothed) >= .5)
    alpha = Image.fromarray((mask * 255).astype(np.uint8)).resize(
        (image.width * scale, image.height * scale), Image.Resampling.BOX)
    return alpha, {'method': 'lever-specific TLS shaft capsule plus smoothed head',
                   'headCenterSourcePx': head.tolist(), 'headRadiusSourcePx': float(radius),
                   'shaftStartSourcePx': start.tolist(), 'shaftEndSourcePx': end.tolist(),
                   'shaftHalfWidthSourcePx': half_width,
                   'sourceShaftRmsResidualPx': float(np.sqrt(np.mean(residual ** 2))),
                   'supersample': supersample}
