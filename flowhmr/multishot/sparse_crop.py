"""Verify additional sparse views relative to a previously accepted crop."""
import numpy as np
from scipy.optimize import least_squares

from .alignment import MH, SM
from .background_camera import _same_shot_step
from .camera import project
from .fixed_camera_refinement import _errors
from .framing import smooth_translation
from .similarity import transform_camera
from .timeline import intervals


def _centers(path):
    return -np.einsum('tji,tj->ti', path[:, :3, :3], path[:, :3, 3])


def _anchored(raw, reference, pose, scale):
    rotation = pose[:3, :3].T @ reference[:3, :3]
    origin = _centers(pose[None])[0] - scale * rotation @ _centers(reference[None])[0]
    return transform_camera(raw, rotation, scale, origin)


def _leg_path(path, K, joints, points, target, span, train, check):
    """Only a world offset and velocity are free. Never fit either foot."""
    x = joints[train][:, SM[8:]]
    R = path[train, :3, :3]
    diff = x @ R.transpose(0, 2, 1) + path[train, None, :3, 3] - points[train][:, MH[8:]]
    guess = np.einsum('tji,tj->ti', R, np.median(diff, axis=1))
    t = (np.arange(len(path)) - train.mean()) / len(train)
    design = np.column_stack((np.ones_like(t), t))
    initial = np.linalg.lstsq(design[train], guess, rcond=None)[0]

    def residual(params):
        check()
        trial = path[train].copy()
        delta = design[train] @ params.reshape(2, 3)
        trial[:, :3, 3] -= np.einsum('tij,tj->ti', R, delta)
        uv, depth = project(trial, K[train], x)
        error = (uv - target[train, 8:]) / span[train, None, None]
        return np.r_[error.ravel(), 10. * np.minimum(depth - .05, 0.).ravel()]

    fit = least_squares(residual, initial.ravel(), loss='soft_l1', f_scale=.12, max_nfev=40)
    if not fit.success:
        return None
    path[:, :3, 3] -= np.einsum('tij,tj->ti', path[:, :3, :3], design @ fit.x.reshape(2, 3))
    return path


def _head_path(path, K, joints, points, target, seen, train, check):
    """Lock two boundary poses. Only shoulder and elbow rays steer translation."""
    body = joints[:, SM]
    xyz = body[train] @ path[train, :3, :3].transpose(0, 2, 1) + path[train, None, :3, 3]
    diff = points[train][:, MH] - xyz
    bias = np.nanmedian(np.where(seen[train, :, None], diff, np.nan), axis=1)
    frames = np.arange(len(path))
    estimate = np.column_stack([np.interp(frames, train, x) for x in bias.T])
    shift = smooth_translation(path, K, body, target, seen, np.isin(frames, train),
                               smoothness=1.35, prior=(.006, .006, .025), estimate=estimate,
                               locked=frames < 2, check=check)
    if np.linalg.norm(shift, axis=1).max() > .25:
        return None
    path[:, :3, 3] += shift
    return path


def sparse_views(runs, rt, K, joints, points, target, visible, span, usable, hw, check):
    """Never bridge a detection gap, replace a pose, or chain inferred anchors."""
    free = usable.copy()
    for ids, _, _ in runs:
        free[ids] = False
    pairs = points[:, [3, 4, 15, 16, 18, 19]]
    image, depth = project(np.broadcast_to(np.eye(4), rt.shape), K, pairs)
    inside = (depth > .05) & (image >= 0).all(2) & (image < np.asarray(hw)[::-1]).all(2)
    # Coincident or unrelated points do not establish a facial/foot pair.
    separation = np.linalg.norm(pairs[:, ::2] - pairs[:, 1::2], axis=2)
    inside &= np.repeat((separation > .01) & (separation < .25), 2, axis=1)
    legs = visible[:, 8:].all(1) & ~visible[:, :8].any(1) & inside[:, 2:].all(1)
    head = (visible[:, :2].all(1) & visible[:, 2:4].any(1) & ~visible[:, 4:].any(1)
            & inside[:, :2].all(1))
    result = []
    for lo, hi in intervals(free & (legs | head) & (span >= .3 * min(hw))):
        check()
        lower = legs[lo]
        minimum = 8 if lower else 6
        if hi-lo < minimum or not (legs if lower else head)[lo:hi].all():
            continue
        # Reuse the closest verified view of the same body part, within
        # the same continuous observation run. Ties are ambiguous.
        anchors = []
        for ids, poses, info in runs:
            edge = -1 if ids[-1] < lo else 0
            ref = ids[edge]
            gap = max(lo-ref, ref-hi+1)
            section = slice(min(lo, ref), max(hi, ref+1))
            core = slice(8, 12) if lower else slice(0, 2)
            if (gap > len(ids) or not usable[section].all() or not visible[ref, core].all()
                    or not _same_shot_step(rt[section])
                    or np.max(abs(np.diff(np.log(K[section, :2, :2].diagonal(axis1=1, axis2=2)), axis=0))) > .1):
                continue
            anchors.append((gap, edge, ids, poses, info))
        anchors.sort(key=lambda item: item[0])
        if not anchors or (len(anchors) > 1 and anchors[0][0] == anchors[1][0]):
            continue
        gap, edge, ids, poses, info = anchors[0]
        ref = ids[edge]
        ix = np.arange(lo, hi)
        origin = info.get('seed_frames', info['training_frames'])[0]
        train = (ix - origin) % 2 == 0
        scale = info['scale']
        path = _anchored(rt[ix], rt[ref], poses[edge], scale)
        if lower:
            # Use the first four training observations, then test all
            # subsequent frames out of sample. Stop at the first failure.
            samples = np.flatnonzero(train)[:4]
            path = _leg_path(path, K[ix], joints[ix], points[ix], target[ix], span[ix], samples, check)
            if path is None:
                continue
            train[samples[-1]+1:] = False
            toes = points[ix][:, [15, 16, 18, 19]].reshape(len(ix), 2, 2, 3).mean(2)
            observed, _ = project(np.broadcast_to(np.eye(4), path.shape), K[ix], toes)
            fitted, z = project(path, K[ix], joints[ix][:, [10, 11]])
            error = np.linalg.norm(fitted-observed, axis=2) / span[ix, None]
            auxiliary = np.median(error, axis=1)
            good = (z > .05).all(1) & (error.max(1) <= .30) & (auxiliary <= .24)
        else:
            if gap != 1 or edge != -1:
                continue
            # Ear midpoint and SMPL head have distinct origins. Estimate
            # their offset relative to the shoulders on anchor training
            # frames only. Neither ears nor head enter the camera fit.
            known = ids[inside[ids, :2].all(1) & visible[ids, :2].all(1)]
            cal = known[(known-origin) % 2 == 0]
            if len(cal) < 4:
                continue
            R = poses[cal-ids[0], :3, :3]
            ears = points[:, 3:5].mean(1)
            delta = ears[cal] - points[cal, 5:7].mean(1)
            offset = np.median(np.einsum('tji,tj->ti', R, delta)
                               - (joints[cal, 15]-joints[cal, 16:18].mean(1)), axis=0)
            if np.linalg.norm(offset) > .1:
                continue
            block = np.arange(lo-2, hi)
            path = _head_path(np.concatenate((poses[-2:], path)), K[block], joints[block], points[block],
                              target[block], visible[block], np.flatnonzero(train)+2, check)
            if path is None or not _same_shot_step(path):
                continue
            path = path[2:]
            observed, _ = project(np.broadcast_to(np.eye(4), path.shape), K[ix], ears[ix, None])
            fitted, z = project(path, K[ix], joints[ix, 15:16] + offset)
            auxiliary = np.linalg.norm(fitted[:, 0]-observed[:, 0], axis=1) / span[ix]
            good = (z[:, 0] > .05) & (auxiliary <= .12)

        pixels = _errors(path, K[ix], joints[ix], target[ix], visible[ix])
        errors = pixels / span[ix, None]
        typical = np.nanmedian(errors, axis=1)
        good &= (typical <= .12) & (np.nanmax(errors, axis=1) <= .30)
        n = int(np.flatnonzero(np.r_[~good, True])[0])
        held = np.flatnonzero(~train[:n])
        if n < minimum or len(held) < minimum//2 or (not lower and n != len(ix)):
            continue
        # Check either edge that would touch an existing path.
        if any((ix[0] == old[-1]+1 and not _same_shot_step(np.stack((pose[-1], path[0]))))
               or (ix[n-1]+1 == old[0] and not _same_shot_step(np.stack((path[n-1], pose[0]))))
               for old, pose, _ in runs):
            continue
        distal = np.nanmedian(errors[:n, 10:] if lower else errors[:n, 2:4])
        if (np.median(typical[held]) > .09 or distal > .12 or np.nanpercentile(errors[:n], 95) > .18
                or np.median(auxiliary[:n]) > .15 or np.median(auxiliary[held]) > .15
                or not _same_shot_step(path[:n])
                or _centers(path[:n])[:, 1].min() < 0.):
            continue
        result.append((ix[:n], path[:n], dict(
            method='cropped_body_feet' if lower else 'cropped_body_head', scale=scale,
            training_frames=[lo, lo+int(np.flatnonzero(train)[-1])+1], validation_frames=len(held),
            validation_error_fraction=float(np.median(typical[held])), validation_limb_error_fraction=float(distal),
            auxiliary_error_fraction=float(np.median(auxiliary[:n])), visible_median_px=float(np.nanmedian(pixels[:n])),
            raw_trajectory_preserved=False)))
    return result
