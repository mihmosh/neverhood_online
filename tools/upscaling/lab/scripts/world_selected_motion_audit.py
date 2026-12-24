#!/usr/bin/env python3
"""Compare native image motion with inferred camera rotation, without inference."""
import argparse
import json
from pathlib import Path

import cv2
import numpy as np


def native_intrinsics(camera):
    w, h = camera['image_wh']
    nw, nh = camera['sample']['native_wh']
    resize = np.array([[w/nw, 0, (w/nw-1)/2],
                       [0, h/nh, (h/nh-1)/2], [0, 0, 1.]])
    return np.linalg.solve(resize, camera['intrinsics'])


def transfer(matrix, pixels):
    p = np.column_stack((pixels, np.ones(len(pixels)))) @ matrix.T
    return p[:, :2]/p[:, 2:]


def audit(root):
    cv2.setNumThreads(2)
    cv2.setRNGSeed(2300)
    selected = json.loads((root/'manifest.json').read_text())['selectedVideos']
    sift = cv2.SIFT_create(nfeatures=2000)
    matcher = cv2.BFMatcher(cv2.NORM_L2)
    records = []
    for video in selected:
        clip = root/'clips'/video
        cameras = json.loads((clip/'cameras.json').read_text())['cameras']
        features = [sift.detectAndCompute(cv2.imread(str(clip/c['sample']['file']), 0), None)
                    for c in cameras]
        for slot in range(len(cameras)-1):
            ca, cb = cameras[slot:slot+2]
            ka, da = features[slot]
            kb, db = features[slot+1]
            if da is None or db is None or min(len(da), len(db)) < 2:
                continue
            backward = {m.queryIdx: m.trainIdx for m, n in matcher.knnMatch(db, da, k=2)
                        if m.distance < .75*n.distance}
            matches = [m for m, n in matcher.knnMatch(da, db, k=2)
                       if m.distance < .75*n.distance and backward.get(m.trainIdx) == m.queryIdx]
            if len(matches) < 12:
                continue
            a = np.array([ka[m.queryIdx].pt for m in matches])
            b = np.array([kb[m.trainIdx].pt for m in matches])
            H, mask = cv2.findHomography(a, b, cv2.RANSAC, 1.5)
            if H is None or mask.sum() < 12:
                continue
            inliers = mask.ravel().astype(bool)
            pa, pb = np.asarray(ca['cam2world']), np.asarray(cb['cam2world'])
            rotation_h = native_intrinsics(cb) @ pb[:3, :3].T @ pa[:3, :3] @ np.linalg.inv(native_intrinsics(ca))
            err_h = np.linalg.norm(transfer(H, a)-b, axis=1)
            err_rotation = np.linalg.norm(transfer(rotation_h, a)-b, axis=1)
            occupied = len(np.unique((a[inliers]//[80, 60]).astype(int), axis=0))
            singular = np.linalg.svd(np.linalg.solve(native_intrinsics(cb), H) @ native_intrinsics(ca), compute_uv=False)
            records.append(dict(videoId=video, frames=[ca['sample']['sourceVideoFrame'], cb['sample']['sourceVideoFrame']],
                matches=len(matches), homographyInliers=int(inliers.sum()), occupiedCells=occupied,
                homographyMedianPx=float(np.median(err_h[inliers])),
                predictedRotationMedianPx=float(np.median(err_rotation[inliers])),
                homographyCalibratedSingularRatios=(singular/singular[1]).tolist(),
                inferredCenterDistance=float(np.linalg.norm(pa[:3, 3]-pb[:3, 3])),
                nativeFocalA=np.diag(native_intrinsics(ca))[:2].tolist(),
                nativeFocalB=np.diag(native_intrinsics(cb))[:2].tolist(),
                homography=H.tolist(), predictedRotationHomography=rotation_h.tolist(),
                nativeXYA=a.tolist(), nativeXYB=b.tolist(), homographyInlierMask=inliers.tolist(),
                interpretation='Homography support alone does not prove pure rotation; planar scenes can also support it.'))
    return dict(selectedVideos=selected, pairs=records,
                purpose='Native image-motion diagnostic only; no depth fitting, transforms or reconstruction.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    result = audit(args.root)
    args.output.write_text(json.dumps(result, indent=2, allow_nan=False)+'\n')
    rows = result['pairs']
    print(json.dumps(dict(pairs=len(rows), videos=len({r['videoId'] for r in rows}),
        medianHomographyPx=float(np.median([r['homographyMedianPx'] for r in rows])),
        medianPredictedRotationPx=float(np.median([r['predictedRotationMedianPx'] for r in rows])))))
