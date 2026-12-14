"""Smooth residual framing errors using paired image and motion landmarks."""

from dataclasses import replace

import numpy as np
from scipy.linalg import solveh_banded

from .alignment import SM
from .camera import project
from .fixed_camera_refinement import _TORSO, _errors, body_evidence
from .quality import projection_check
from .timeline import intervals

# Shoulders and hips constrain the frame. A moving hand alone is weak evidence.
_WEIGHT = np.array([1., 1., .55, .55, .35, .35, 1., 1., .7, .7, .6, .6])


def smooth_translation(rt, lens, body, target, visible, train, *, smoothness, prior, check,
                       estimate=None, locked=None, wrist_weight=None):
    """Fit one regularized translation curve, preserving orientation and focal length.

    A landmark on normalized ray (u,v,1) gives two linear equations for
    the translation, e.g. dx - u*dz = u*Z - X. Penalizing second differences
    couples neighboring frames. The normal matrix has only six subdiagonals
    in interleaved xyz order, including on very long videos.
    """
    count = len(rt)
    xyz = body @ rt[:, :3, :3].transpose(0, 2, 1) + rt[:, None, :3, 3]
    rays = (target - lens[:, None, :2, 2]) / lens[:, None, (0, 1), (0, 1)]
    rays = np.where(visible[..., None], rays, 0.)
    difference = np.where(visible[..., None], xyz[..., :2] - xyz[..., 2:] * rays, 0.)
    jacobian = np.empty((*rays.shape, 3))
    jacobian[..., :2] = np.eye(2)
    jacobian[..., 2] = -rays
    weights = visible * _WEIGHT * train[:, None]
    if wrist_weight is not None:
        weights[:, 4:6] *= wrist_weight / _WEIGHT[4:6]
    weights /= np.maximum(weights.sum(1, keepdims=True), 1.)

    # D.T @ D for the second difference stencil [1, -2, 1].
    penalty = np.zeros((7, 3 * count))
    interior = np.ones(count - 2)
    penalty[0] = np.repeat(np.convolve(interior, [1., 4., 1.]), 3)
    penalty[3, :-3] = np.repeat(np.convolve(interior, [-2., -2.]), 3)
    penalty[6, :-6] = 1.
    penalty *= smoothness ** 4
    penalty[0] += np.tile(prior, count)
    if locked is not None:
        penalty[0, np.repeat(locked, 3)] += 1e8

    shift = np.zeros((count, 3)) if estimate is None else estimate
    for _ in range(4):
        check()
        residual = difference + shift[:, None, :2] - shift[:, None, 2:] * rays
        robust = weights / np.sqrt(1. + np.sum(residual ** 2, axis=2) / .08 ** 2)
        weighted = jacobian * robust[..., None, None]
        normal = np.einsum('tnij,tnik->tjk', weighted, jacobian)
        rhs = -np.einsum('tnij,tni->tj', weighted, difference)
        if estimate is not None:
            rhs += estimate * prior
        band = penalty.copy()
        band[0] += normal.diagonal(axis1=1, axis2=2).ravel()
        band[1, ::3] += normal[:, 1, 0]
        band[1, 1::3] += normal[:, 2, 1]
        band[2, ::3] += normal[:, 2, 0]
        shift = solveh_banded(band, rhs.ravel(), lower=True).reshape(count, 3)
    if locked is not None:
        shift[locked] = 0.
    return shift


def _scale_change(shot, body, target, visible):
    # Do not turn jumps or sideways motion into camera movement on a fixed
    # shot. Require a sustained change of scale on both sides of the torso.
    pixels, depth = project(shot.RT, shot.K, body)
    length = np.linalg.norm(pixels[:, :2] - pixels[:, 6:8], axis=2)
    observed = np.linalg.norm(target[:, :2] - target[:, 6:8], axis=2)
    ratio = observed / np.maximum(length, 1.)
    support = visible[:, _TORSO].all(1) & (depth[:, _TORSO] > .1).all(1)
    changed = (ratio > 1.6).all(1) | (ratio < .625).all(1)
    normal = ((ratio > .8) & (ratio < 1.25)).all(1)
    return (np.count_nonzero(normal & support) >= 15
            and any(b-a >= 12 for a, b in intervals(changed & support)))


def _improves(old, new, held, flagged, span):
    """Test unused frames and check arms and torso separately on the original alerts."""
    before = np.nanmedian(old[held], axis=1) / span[held]
    after = np.nanmedian(new[held], axis=1) / span[held]
    if (after.mean() > .97 * before.mean()
            or np.percentile(after, 90) > np.percentile(before, 90)
            or np.nanpercentile(new[held], 95) > np.nanpercentile(old[held], 95)):
        return False
    if (np.nanmedian(new[flagged]) > .92 * np.nanmedian(old[flagged])
            or np.nanpercentile(new, 95) > np.nanpercentile(old, 95)):
        return False
    for group in (_TORSO, slice(2, 6)):
        initial = old[flagged][:, group]
        final = new[flagged][:, group]
        if np.isfinite(initial).any() and np.nanmedian(final) > np.nanmedian(initial):
            return False
    # A good torso fit can still pull an already aligned wrist off target.
    # Across the entire shot only trade a larger tail for an improvement
    # in both the mean and median, separately for arms and wrists.
    for group in (slice(2, 6), slice(4, 6)):
        a, b = old[:, group], new[:, group]
        if not np.isfinite(a).any():
            continue
        if (np.nanpercentile(b, 95) > np.nanpercentile(a, 95)
                and (np.nanmedian(b) >= np.nanmedian(a) or np.nanmean(b) > np.nanmean(a))):
            return False
    return True


def _correct(shot, source_K, points, joints, eligible, flagged, locked, references, check, aligned_arms=False):
    target, visible, size = body_evidence(points, source_K, eligible, shot.image_size_hw)
    seen = visible.sum(1) >= 6
    # Do not extrapolate a correction through long stretches of scenery.
    locked = locked.copy()
    for a, b in intervals(~visible.any(1)):
        if b-a >= 6:
            locked[a:b] = True
    reliable = np.flatnonzero(seen & (visible[:, _TORSO].sum(1) >= 2) & ~locked)
    if len(reliable) < 16 or (flagged & ~locked).sum() < 4:
        return None
    body = joints[:, SM]
    fixed = np.allclose(shot.RT, shot.RT[0], rtol=0., atol=1e-6) and np.allclose(shot.K, shot.K[0])
    if fixed and not _scale_change(shot, body, target, visible):
        return None
    train = np.zeros(len(seen), bool)
    train[reliable[::2]] = True
    held = seen & ~train & ~locked
    if np.count_nonzero(held & flagged) < 2:
        return None
    old = _errors(shot.RT, shot.K, joints, target, visible)
    # Favor smoother curves when two fits resolve the same alerts.
    plans = [(3.5, (.035, .055, .001)), (5., (.05, .1, .03))]
    if not fixed:
        # A long push-in can require substantial depth travel, while
        # partial occlusion calls for staying close to the measured path.
        # Test both limits against the same held-out frames and motion caps.
        plans.extend([(2.25, (.035, .055, .008)),
                      (3., (.2, .2, .1)),
                      (5., (.005, .005, .0003))])
    best = None
    best_alerts = flagged
    remaining = flagged.sum()
    # Older exports already matched the wrists to a different camera. A
    # small weight on those joints can let a torso improvement undo their fit.
    # Try a constrained compromise only on legacy shots with paired wrists.
    weights = [None]
    if aligned_arms and not fixed and np.count_nonzero(visible[train, 4:6].all(1)) >= 4:
        weights.append(4.)
    for wrist_weight, smoothness, prior in ((w, s, p) for w in weights for s, p in plans):
        shift = smooth_translation(shot.RT, shot.K, body, target, visible, train, check=check,
                                   smoothness=smoothness, prior=prior, locked=locked, wrist_weight=wrist_weight)
        world_offset = None
        if references.any():
            # Keep the baseline between triangulation views exactly intact.
            # Their dependent, body-free cutaways share this world translation.
            rotation = shot.RT[:, :3, :3]
            world_offset = np.median(np.einsum('tji,tj->ti', rotation[references], shift[references]), axis=0)
            shared = rotation @ world_offset
            shifted = shot.RT.copy()
            shifted[:, :3, 3] += shared
            shift = shared + smooth_translation(shifted, shot.K, body, target, visible, train,
                                                 smoothness=smoothness, prior=prior, check=check,
                                                 locked=references | locked, wrist_weight=wrist_weight)
        if (np.max(np.abs(shift[:, :2])) > 1.5 or np.max(np.abs(shift[:, 2])) > 3.5
                or np.max(np.linalg.norm(np.diff(shift, axis=0), axis=1)) > .12
                or np.max(np.linalg.norm(np.diff(shift, n=2, axis=0), axis=1)) > .025):
            continue
        rt = shot.RT.copy()
        rt[:, :3, 3] += shift
        candidate = replace(shot, RT=rt)
        if candidate.centers[:, 1].min() < min(0., shot.centers[:, 1].min()) - .001:
            continue
        new = _errors(rt, shot.K, joints, target, visible)
        if not np.isfinite(new[visible]).all() or (new[visible] >= 1e6).any():
            continue
        if not _improves(old, new, held, flagged, size):
            continue
        quality = projection_check(candidate, source_K, points, joints, eligible)
        retained = np.zeros_like(flagged)
        for a, b in quality['warning_ranges']:
            retained[a-shot.track_start:b-shot.track_start] = True
        if (np.any(retained & ~best_alerts) or retained.sum() >= remaining
                or quality['median_px'] > np.median(np.nanmedian(old[seen], axis=1))):
            continue
        best_alerts = retained
        remaining = retained.sum()
        details = dict(validation_frames=int(held.sum()), corrected_alert_frames=int(flagged.sum()-remaining),
                       holdout_median_before_px=float(np.nanmedian(old[held])),
                       holdout_median_after_px=float(np.nanmedian(new[held])),
                       maximum_shift_m=float(np.linalg.norm(shift, axis=1).max()), raw_trajectory_preserved=False,
                       scale_change_on_fixed_shot=bool(fixed))
        if wrist_weight is not None:
            details['wrist_weight'] = wrist_weight
        best = rt, world_offset, details
        if not remaining:
            break
    return best


def refine_framing(camera, source_K, points, joints, eligible, report, *, check, aligned_arms=False):
    """Recheck sustained residuals against the joints actually exported."""
    before = report['projection_check']
    if not before['warning_ranges']:
        return camera
    start = camera.track_start
    flagged = np.zeros(len(camera.RT), bool)
    locked = np.zeros_like(flagged)
    for a, b in before['warning_ranges']:
        flagged[a-start:b-start] = True
    linked = {}
    for row in report.get('background_alignment', []):
        lo, hi = row['source_frames']
        bounds = slice(max(0, lo-start), max(0, hi-start))
        references = np.asarray(row.get('reference_source_frames', ()), dtype=int) - start
        if row.get('source_body_visible') is False:
            locked[bounds] = True
        if not len(references):
            continue
        references = references[(references >= 0) & (references < len(locked))]
        # A registered section within a shot can still have direct body
        # observations. Treat those like other observations in the same shot.
        source_ids = np.unique(camera.shot_ids[references])
        if len(source_ids) == 1 and source_ids[0] == row['shot'] and eligible[bounds].any():
            continue
        locked[bounds] = True
        if (len(source_ids) == 1 and source_ids[0] != row['shot'] and not eligible[bounds].any()
                and camera.camera_valid[bounds].all()):
            linked.setdefault(source_ids[0], []).append((references, bounds))
        else:
            locked[references] = True

    output = camera.RT.copy()
    accepted = []
    for sid in np.unique(camera.shot_ids[flagged]):
        for a, b in intervals((camera.shot_ids == sid) & camera.camera_valid):
            check()
            if not flagged[a:b].any():
                continue
            sl = slice(a, b)
            shot = replace(camera, RT=camera.RT[sl], K=camera.K[sl], camera_valid=camera.camera_valid[sl],
                           shot_ids=camera.shot_ids[sl], track_start=start+a)
            anchors = np.zeros(b-a, bool)
            dependents = linked.get(sid, [])
            if dependents and (locked[sl].any() or any(np.any((ids < a) | (ids >= b)) for ids, _ in dependents)):
                continue
            for ids, _ in dependents:
                anchors[ids-a] = True
            try:
                result = _correct(shot, source_K[sl], points[sl], joints[sl], eligible[sl],
                                  flagged[sl], locked[sl], anchors, check, aligned_arms)
            except (np.linalg.LinAlgError, FloatingPointError):
                continue
            if result is not None:
                corrected, offset, details = result
                if offset is not None:
                    # A cutaway may have its own floor constraint.
                    if any(np.min(camera.centers[bounds, 1]) < offset[1] for _, bounds in dependents):
                        continue
                    for _, bounds in dependents:
                        output[bounds, :3, 3] += camera.RT[bounds, :3, :3] @ offset
                    details['shared_world_offset_m'] = offset.tolist()
                output[sl] = corrected
                accepted.append(dict(shot=int(sid), source_frames=[a+start, b+start], **details))
    if not accepted:
        return camera
    result = replace(camera, RT=output)
    after = projection_check(result, source_K, points, joints, eligible)
    if after['checked_frames'] != before['checked_frames'] or after['median_px'] > before['median_px']:
        return camera
    report['framing'] = dict(method='smooth_ray_translation', before=before, accepted=accepted)
    report['projection_check'] = after
    return result
