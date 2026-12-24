"""Bounded Ceres proposals accepted only by fixed native observations and depth."""
import math
import time

import numpy as np
import pycolmap
from scipy.spatial.transform import Rotation, Slerp


class SafeBundleReport(dict):
    """JSON-serializable diagnostics; the independent output is .reconstruction."""


def _pose(rec, fid):
    pose = rec.frames[fid].rig_from_world
    R = pose.rotation.matrix()
    return R, -R.T @ pose.translation


def _set_pose(rec, fid, R, center):
    rec.frames[fid].rig_from_world = pycolmap.Rigid3d(pycolmap.Rotation3d(R), -R @ center)


def _normalize_gauge(rec, reference, anchors):
    first, second = anchors
    R0, C0 = _pose(reference, first)
    R, C = _pose(rec, first)
    distance = np.linalg.norm(_pose(rec, second)[1] - C)
    original = np.linalg.norm(_pose(reference, second)[1] - C0)
    if not np.isfinite(distance) or distance <= original * 1e-12:
        raise ValueError('Proposal collapsed the independent scale baseline')
    scale = original / distance
    A = R0.T @ R
    offset = C0 - scale * A @ C
    for fid in rec.frames:
        if rec.frames[fid].has_pose():
            Ri, Ci = _pose(rec, fid)
            _set_pose(rec, fid, Ri @ A.T, scale * A @ Ci + offset)
    for point in rec.points3D.values():
        point.xyz = scale * A @ point.xyz + offset


def _interpolate(before, proposal, alpha, anchors):
    trial = pycolmap.Reconstruction(before)
    for fid in before.frames:
        if not before.frames[fid].has_pose():
            continue
        R0, C0 = _pose(before, fid)
        R1, C1 = _pose(proposal, fid)
        R = Slerp([0., 1.], Rotation.from_matrix([R0, R1]))([alpha]).as_matrix()[0]
        _set_pose(trial, fid, R, (1. - alpha) * C0 + alpha * C1)
    for pid, point in before.points3D.items():
        trial.points3D[pid].xyz = (1. - alpha) * point.xyz + alpha * proposal.points3D[pid].xyz
    for cid, camera in before.cameras.items():
        indices = [0] if camera.model_name == 'SIMPLE_PINHOLE' else [0, 1]
        params = camera.params.copy()
        params[indices] *= math.exp(alpha * math.log(proposal.cameras[cid].params[0] / params[0]))
        trial.cameras[cid].params = params
    _normalize_gauge(trial, before, anchors)
    return trial


def _observations(rec, point_ids, relative_depth_margin):
    rows = {}
    seen = set()
    for pid in sorted(point_ids):
        point = rec.points3D[pid]
        if len(point.track.elements) < 2:
            raise ValueError('Accepted landmarks need at least two observations')
        point_images = set()
        for el in point.track.elements:
            iid, idx = int(el.image_id), int(el.point2D_idx)
            if iid in point_images or (iid, idx) in seen:
                raise ValueError('Duplicate image/feature in accepted tracks')
            point_images.add(iid)
            seen.add((iid, idx))
            image = rec.images[iid]
            if not image.has_pose or image.points2D[idx].point3D_id != pid:
                raise ValueError('Accepted observation does not reference a registered landmark')
            rows.setdefault(iid, []).append((pid, idx, image.points2D[idx].xy.copy()))
    result = []
    for iid, entries in sorted(rows.items()):
        pids = np.array([r[0] for r in entries], dtype=np.uint64)
        pose = rec.images[iid].cam_from_world()
        xyz = np.array([rec.points3D[int(pid)].xyz for pid in pids])
        depths = (xyz @ pose.rotation.matrix().T + pose.translation)[:, 2]
        if not np.all(np.isfinite(depths)) or np.any(depths <= 0):
            raise ValueError('Initial accepted observations must all have positive finite depth')
        margin = relative_depth_margin * float(np.median(depths))
        if np.any(depths <= margin):
            raise ValueError('Initial observation violates the fixed relative depth margin')
        result.append((iid, pids, np.array([r[2] for r in entries]), margin))
    return result


def _objective(rec, observations):
    cost, count, minimum = 0., 0, math.inf
    minimum_clearance = math.inf
    invalid = 0
    for iid, pids, pixels, margin in observations:
        pose = rec.images[iid].cam_from_world()
        xyz = np.array([rec.points3D[int(pid)].xyz for pid in pids])
        q = xyz @ pose.rotation.matrix().T + pose.translation
        count += len(q)
        valid = np.isfinite(q).all(axis=1) & (q[:, 2] > margin)
        invalid += int(np.count_nonzero(~valid))
        minimum = min(minimum, float(np.min(q[:, 2])))
        minimum_clearance = min(minimum_clearance, float(np.min(q[:, 2] - margin)))
        if not valid.all():
            continue
        uvw = q @ rec.cameras[rec.images[iid].camera_id].calibration_matrix().T
        delta = uvw[:, :2] / uvw[:, 2:] - pixels
        # hypot avoids overflow; this is 1/2 * SoftLOneLoss(||pixel error||^2).
        norms = np.hypot(delta[:, 0], delta[:, 1])
        costs = norms * (norms / (np.hypot(1., norms) + 1.))
        if not np.all(np.isfinite(costs)):
            invalid += len(q)
        else:
            cost += float(costs.sum())
    return {'cost': cost if invalid == 0 else None, 'valid': invalid == 0,
            'invalid_observations': invalid, 'observations': count,
            'minimum_depth': minimum if np.isfinite(minimum) else None,
            'minimum_depth_margin_clearance': minimum_clearance if np.isfinite(minimum_clearance) else None}


def _configuration(rec, image_ids, anchor):
    cfg = pycolmap.BundleAdjustmentConfig()
    for iid in image_ids:
        cfg.add_image(iid)
    # TWO_CAMS fixes a world pose and ONE translation coordinate, not two poses.
    cfg.set_constant_rig_from_world_pose(anchor)
    cfg.fix_gauge(pycolmap.BundleAdjustmentGauge.TWO_CAMS_FROM_WORLD)
    return cfg


def _identity(rec):
    return (tuple((cid, c.model_name, c.width, c.height) for cid, c in sorted(rec.cameras.items())),
            tuple((fid, f.rig_id, tuple(f.image_ids)) for fid, f in sorted(rec.frames.items())),
            tuple((iid, im.camera_id, im.frame_id, im.name,
                   tuple((tuple(p.xy), int(p.point3D_id)) for p in im.points2D))
                  for iid, im in sorted(rec.images.items())),
            tuple((pid, tuple((e.image_id, e.point2D_idx) for e in p.track.elements))
                  for pid, p in sorted(rec.points3D.items())))


def _parameter_update(before, after, frames, point_ids, depth_scale):
    """Dimensionless physical update, evaluated BEFORE any gauge roundoff."""
    maximum = 0.
    for fid in frames:
        R0, C0 = _pose(before, fid)
        R1, C1 = _pose(after, fid)
        maximum = max(maximum, float(np.linalg.norm(R1 - R0)),
                      float(np.linalg.norm(C1 - C0)) / depth_scale)
    delta = np.array([after.points3D[p].xyz - before.points3D[p].xyz for p in point_ids])
    maximum = max(maximum, float(np.max(np.linalg.norm(delta, axis=1))) / depth_scale)
    for cid, camera in before.cameras.items():
        maximum = max(maximum, abs(math.log(after.cameras[cid].params[0] / camera.params[0])))
    return maximum


def _ceres_proposal(rec, cfg, refine_focal, seconds, *, max_num_iterations=100,
                    trust_region_radius=1e4):
    opt = pycolmap.BundleAdjustmentOptions()
    opt.refine_focal_length = refine_focal
    opt.refine_principal_point = False
    opt.refine_extra_params = False
    opt.refine_sensor_from_rig = False
    opt.refine_rig_from_world = True
    opt.refine_points3D = True
    opt.print_summary = False
    opt.ceres.use_gpu = False
    opt.ceres.loss_function_type = pycolmap.LossFunctionType.SOFT_L1
    opt.ceres.loss_function_scale = 1.
    opt.ceres.solver_options.num_threads = 2
    opt.ceres.solver_options.max_num_iterations = max_num_iterations
    opt.ceres.solver_options.initial_trust_region_radius = trust_region_radius
    strategy = type(opt.ceres.solver_options.trust_region_strategy_type)
    opt.ceres.solver_options.trust_region_strategy_type = strategy.LEVENBERG_MARQUARDT
    opt.ceres.solver_options.max_solver_time_in_seconds = seconds
    summary = pycolmap.create_default_bundle_adjuster(opt, cfg, rec).solve()
    return {'brief_report': summary.brief_report(),
            'max_num_iterations': max_num_iterations,
            'initial_trust_region_radius': trust_region_radius,
            'num_successful_steps': int(summary.ceres_summary.num_successful_steps),
            'num_unsuccessful_steps': int(summary.ceres_summary.num_unsuccessful_steps),
            'trust_region_strategy': 'LEVENBERG_MARQUARDT',
            'solution_usable': bool(summary.is_solution_usable()),
            'residuals': int(summary.ceres_summary.num_residuals),
            'effective_parameters': int(summary.ceres_summary.num_effective_parameters),
            'effective_parameters_reduced': int(summary.ceres_summary.num_effective_parameters_reduced),
            'ceres_initial_cost': float(summary.ceres_summary.initial_cost),
            'ceres_final_cost': float(summary.ceres_summary.final_cost)}


def safe_bundle_adjustment(rec, *, accepted_point_ids=None, refine_focal=False,
                           capture_groups=None, max_proposals=32, proposal_seconds=8.,
                           total_seconds=60., relative_depth_margin=2e-6,
                           max_backtracks=20, proposal_fn=None,
                           initial_mode='long', local_proposal_fn=None,
                           initial_local_radius=1., max_local_retries=8,
                           absolute_cost_tolerance=1e-8, relative_cost_tolerance=1e-10,
                           parameter_update_tolerance=1e-12):
    """Return serializable report with an independent .reconstruction output.

    Caller selects trusted training-only landmarks ONCE, including native capture
    support/parallax/error gates. No DB or image is opened and no track is refiltered.
    PINHOLE focal refinement scales fx/fy together, preserving the input aspect.
    proposal_fn(copy, config, refine_focal, seconds) is an injectable test proposer.
    A non-descent long endpoint switches permanently to single-LM-iteration
    proposals from the unchanged valid state. Each solver call consumes one of
    max_proposals; local_proposal_fn has the same test-hook signature.
    With no iteration callback in this binding, unsuccessful single LM trials
    restart at the SAME valid state with a smaller carried trust-region radius.
    """
    start = time.monotonic()
    if not 1 <= max_proposals <= 64 or not 0 < proposal_seconds <= 8 or not 0 < total_seconds <= 60:
        raise ValueError('Budget must be <=64 proposals, <=8s each, <=60s total')
    if initial_mode not in ('long', 'local'):
        raise ValueError('initial_mode must be long or local')
    if (not 1e-12 <= initial_local_radius <= 1e12 or not 1 <= max_local_retries <= 16
            or not np.isfinite([absolute_cost_tolerance, relative_cost_tolerance, parameter_update_tolerance]).all()
            or min(absolute_cost_tolerance, relative_cost_tolerance, parameter_update_tolerance) <= 0):
        raise ValueError('Invalid local damping or meaningful-improvement tolerances')
    if not 0 < relative_depth_margin < 1 or not 0 <= max_backtracks <= 40:
        raise ValueError('Invalid depth margin or backtracking budget')
    finalization_reserve = min(2., .1 * total_seconds)
    work_deadline = start + total_seconds - finalization_reserve
    if len(rec.cameras) != 1:
        raise ValueError('Exactly ONE shared camera ID is required')
    camera = next(iter(rec.cameras.values()))
    if camera.model_name not in ('SIMPLE_PINHOLE', 'PINHOLE'):
        raise ValueError('Only native SIMPLE_PINHOLE/PINHOLE projection is supported')
    if not np.isfinite(camera.params).all() or np.any(camera.params[:1 if camera.model_name == 'SIMPLE_PINHOLE' else 2] <= 0):
        raise ValueError('Invalid shared native intrinsics')
    ids = set(rec.points3D) if accepted_point_ids is None else set(accepted_point_ids)
    if not ids or not ids <= set(rec.points3D):
        raise ValueError('Accepted point IDs must be a nonempty subset of input landmarks')
    current = pycolmap.Reconstruction(rec)
    for pid in list(current.points3D):
        if pid not in ids:
            current.delete_point3D(pid)
    observations = _observations(current, ids, relative_depth_margin)
    image_ids = [row[0] for row in observations]
    frames = sorted({int(current.images[i].frame_id) for i in image_ids})
    for iid in image_ids:
        im = current.images[iid]
        frame = current.frames[im.frame_id]
        if len(frame.image_ids) != 1 or not np.allclose(im.cam_from_world().matrix(), frame.rig_from_world.matrix(), rtol=0, atol=1e-12):
            raise ValueError('This helper requires one identity-extrinsic camera per FRAME')
    centers = {fid: _pose(current, fid)[1] for fid in frames}
    groups = capture_groups or {}
    pairs = [(float(np.linalg.norm(centers[a] - centers[b])), a, b)
             for k, a in enumerate(frames) for b in frames[k + 1:]
             if groups.get(a, a) != groups.get(b, b)]
    if not pairs or max(pairs)[0] <= 0:
        raise ValueError('No independent native-capture scale baseline')
    baseline, first, second = max(pairs)
    if baseline <= np.median([r[3] for r in observations]):
        raise ValueError('Independent scale baseline is below the initial relative depth margin')
    # A single connected observation graph is necessary for one similarity gauge.
    neighbors = {fid: set() for fid in frames}
    for point in current.points3D.values():
        fs = {int(current.images[e.image_id].frame_id) for e in point.track.elements}
        for fid in fs:
            neighbors[fid].update(fs - {fid})
    visited, pending = set(), [first]
    while pending:
        fid = pending.pop()
        if fid not in visited:
            visited.add(fid)
            pending.extend(neighbors[fid] - visited)
    if visited != set(frames):
        raise ValueError('Accepted observation graph is disconnected; solve components separately')
    initial = _objective(current, observations)
    identity = _identity(current)
    report = SafeBundleReport(initial=initial, iterations=[], status='proposal_budget',
                              accepted_point_ids=sorted(int(p) for p in ids),
                              relative_depth_margin=relative_depth_margin,
                              depth_margin_by_image={str(r[0]): r[3] for r in observations},
                              gauge={'type': 'TWO_CAMS_FROM_WORLD', 'reference_frame': first,
                                     'scale_frame': second, 'baseline': baseline,
                                     'output': 'one reference pose plus independent baseline LENGTH'},
                              shared_camera_id=int(camera.camera_id), refine_focal=refine_focal,
                              initial_mode=initial_mode)
    report['limits'] = {'proposals': max_proposals, 'proposal_seconds': proposal_seconds,
                        'total_seconds': total_seconds, 'cpu_threads': 2, 'gpu': False,
                        'finalization_reserve_seconds': finalization_reserve}
    report['improvement_tolerances'] = {'absolute_cost': absolute_cost_tolerance,
                                         'relative_cost': relative_cost_tolerance,
                                         'parameter_update': parameter_update_tolerance}
    if not initial['valid'] or initial['cost'] is None:
        raise ValueError('Initial accepted observation objective is invalid')
    anchors = (first, second)
    mode = initial_mode
    radius, local_retries = initial_local_radius, 0
    depth_scale = float(np.median([r[3] for r in observations])) / relative_depth_margin
    sorted_ids = sorted(ids)
    for iteration in range(max_proposals):
        remaining = work_deadline - time.monotonic()
        if remaining <= .01:
            report['status'] = 'time_budget'
            break
        proposal = pycolmap.Reconstruction(current)
        cfg = _configuration(proposal, image_ids, first)
        row = {'proposal': iteration + 1, 'mode': mode,
               'before': _objective(current, observations), 'trials': []}
        row['required_cost_decrease'] = absolute_cost_tolerance + relative_cost_tolerance * abs(row['before']['cost'])
        if mode == 'local':
            row['trust_region_radius'] = radius
        try:
            remaining = work_deadline - time.monotonic()
            if remaining <= .01:
                report['status'] = 'time_budget'
                break
            seconds = min(proposal_seconds, remaining)
            if mode == 'local':
                row['solver'] = (local_proposal_fn(proposal, cfg, refine_focal, seconds)
                                 if local_proposal_fn is not None else
                                 _ceres_proposal(proposal, cfg, refine_focal, seconds,
                                                  max_num_iterations=1, trust_region_radius=radius))
            else:
                row['solver'] = (proposal_fn or _ceres_proposal)(proposal, cfg, refine_focal, seconds)
            if _identity(proposal) != identity:
                raise ValueError('Proposal changed fixed observation/camera/frame/point identity')
            if 'residuals' in row['solver'] and row['solver']['residuals'] != 2 * initial['observations']:
                raise ValueError('Ceres residual count differs from the fixed observation set')
            if ('ceres_initial_cost' in row['solver']
                    and not np.isclose(row['solver']['ceres_initial_cost'], row['before']['cost'], rtol=1e-7, atol=1e-8)):
                raise ValueError('Ceres initial cost differs from the true fixed-observation objective')
            expected_dofs = 6 * len(frames) + 3 * len(ids) - 7
            if refine_focal:
                expected_dofs += 1 if camera.model_name == 'SIMPLE_PINHOLE' else 2
            if ('effective_parameters_reduced' in row['solver']
                    and row['solver']['effective_parameters_reduced'] != expected_dofs):
                raise ValueError('COLMAP did not fix exactly one world pose and one scale DOF')
            # Reject lens changes outside the one explicitly allowed common factor.
            p = next(iter(proposal.cameras.values())).params
            q = next(iter(current.cameras.values())).params
            nf = 1 if camera.model_name == 'SIMPLE_PINHOLE' else 2
            if not np.isfinite(p).all() or np.any(p[:nf] <= 0) or not np.array_equal(p[nf:], q[nf:]):
                raise ValueError('Proposal changed fixed/invalid intrinsics')
            if not refine_focal and not np.array_equal(p, q):
                raise ValueError('Proposal changed fixed focal')
            if nf == 2 and not np.isclose(p[0] / q[0], p[1] / q[1], rtol=1e-12):
                # COLMAP refines fx/fy separately: project its proposal onto ONE shared focal.
                p = p.copy()
                p[:2] = q[:2] * math.sqrt((p[0] / q[0]) * (p[1] / q[1]))
                next(iter(proposal.cameras.values())).params = p
            row['raw_parameter_update'] = _parameter_update(current, proposal, frames, sorted_ids, depth_scale)
            no_update = row['raw_parameter_update'] <= parameter_update_tolerance
            row['has_parameter_update'] = not no_update
            if no_update:
                row['rejection'] = 'no_meaningful_parameter_update'
            try:
                _normalize_gauge(proposal, current, anchors)
            except ValueError as exc:
                # A collapsed endpoint can still have a feasible interior step.
                row['proposal_gauge_error'] = str(exc)
            for k in range(0 if no_update else max_backtracks + 1):
                if time.monotonic() >= work_deadline:
                    break
                alpha = 2. ** -k
                try:
                    trial = _interpolate(current, proposal, alpha, anchors)
                except ValueError as exc:
                    row['trials'].append({'alpha': alpha, 'valid': False, 'cost': None,
                                          'observations': initial['observations'], 'error': str(exc)})
                    continue
                objective = _objective(trial, observations)
                row['trials'].append({'alpha': alpha, **objective})
                decrease = row['before']['cost'] - objective['cost'] if objective['valid'] else None
                if objective['valid'] and decrease > row['required_cost_decrease']:
                    update = _parameter_update(current, trial, frames, sorted_ids, depth_scale)
                    if update <= parameter_update_tolerance:
                        continue
                    current = trial
                    row['accepted_alpha'] = alpha
                    row['after'] = objective
                    row['cost_decrease'] = decrease
                    row['accepted_parameter_update'] = update
                    break
        except (ValueError, RuntimeError) as exc:
            row['error'] = str(exc)
        report['iterations'].append(row)
        if 'accepted_alpha' not in row:
            if time.monotonic() >= work_deadline:
                report['status'] = 'time_budget'
                break
            if mode == 'long' and 'error' not in row:
                mode = 'local'
                row['fallback'] = 'single_lm_iteration_from_unchanged_valid_state'
                report['status'] = 'proposal_budget_before_local_fallback'
                continue
            if mode == 'local' and 'error' not in row:
                local_retries += 1
                radius = max(1e-12, radius * .1)
                row['next_trust_region_radius'] = radius
                row['local_retry'] = local_retries
                if local_retries < max_local_retries:
                    report['status'] = 'proposal_budget_during_local_retries'
                    continue
            report['status'] = 'rollback_no_feasible_improving_step'
            break
        if mode == 'local':
            local_retries = 0
            radius = min(1e12, radius * 2.) if row['accepted_alpha'] == 1. else max(1e-12, radius * max(.1, row['accepted_alpha']))
            row['next_trust_region_radius'] = radius
        report['status'] = 'proposal_budget'
    output = pycolmap.Reconstruction(rec)
    for fid in frames:
        output.frames[fid].rig_from_world = current.frames[fid].rig_from_world
    for pid in ids:
        output.points3D[pid].xyz = current.points3D[pid].xyz.copy()
    output.cameras[camera.camera_id].params = current.cameras[camera.camera_id].params.copy()
    report.reconstruction = output
    report['final'] = _objective(output, observations)
    report['accepted_steps'] = sum('accepted_alpha' in r for r in report['iterations'])
    report['final_mode'] = mode
    report['final_trust_region_radius'] = radius
    report['elapsed_seconds'] = time.monotonic() - start
    return report
