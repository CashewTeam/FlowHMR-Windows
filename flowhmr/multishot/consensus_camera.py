"""Rescue supported parts of a rejected camera without refitting the body."""
import numpy as np
from scipy.optimize import least_squares
from scipy.spatial.transform import Rotation

from .alignment import SM, MH
from .camera import project
from .fixed_camera_refinement import _TORSO, body_evidence
from .timeline import intervals

# Normalize by the observed span so close-ups do not dominate a distant view.
# Hold out the wrists from the solve, along with every second usable frame.
_WEIGHT = np.array([1., 1., .7, .7, 0., 0., 1., 1., .65, .65, .55, .55])
_MIN_HELD = 7


def _pose_seed(body, points, rotations):
    # Fit centered bone offsets. Heading from one shoulder pair is ill-
    # conditioned for turns and for views nearly parallel to the shoulders.
    x = body - np.average(body, axis=1, weights=_WEIGHT)[:, None]
    y = points - np.average(points, axis=1, weights=_WEIGHT)[:, None]
    normal = np.einsum('nki,nkj,k->ij', y @ rotations, x, _WEIGHT)
    u, s, vt = np.linalg.svd(normal)
    if s[1] < 1e-5:
        raise ValueError('Insufficient independent body directions')
    u[:, -1] *= np.linalg.det(u @ vt)
    return u @ vt


def _fit(rt, K, body, points, target, visible, span, train, moving, check):
    """One similarity for the entire source path, or one stationary camera."""
    train = train[np.linspace(0, len(train)-1, min(len(train), 96), dtype=int)]
    raw = rt[:, :3, :3] if moving else np.broadcast_to(np.eye(3), (len(rt),3,3))
    x, y = body[train], points[train]
    basis = _pose_seed(x, y, raw[train])
    centers = -np.einsum('nji,nj->ni', raw, rt[:, :3, 3]) if moving else np.zeros((len(rt),3))
    centers -= np.median(centers[train], axis=0)
    translation = np.median(np.average(y @ raw[train] - x @ basis.T, axis=1, weights=_WEIGHT), axis=0)
    lens = K[train]
    seen = visible[train] & (_WEIGHT > 0)
    factor = np.sqrt(_WEIGHT)[None, :, None] / span[train, None, None]

    def extrinsics(q, ids):
        orientation = Rotation.from_rotvec(q[:3]).as_matrix() @ basis
        origin = translation + q[3:6] - centers[ids] * (np.exp(q[6]) if moving else 1.)
        return raw[ids] @ orientation, np.einsum('nij,nj->ni', raw[ids], origin)

    def residual(q):
        check()
        rot, t = extrinsics(q, train)
        xyz = x @ rot.transpose(0,2,1) + t[:, None]
        pixels = xyz @ lens.transpose(0,2,1)
        error = pixels[..., :2] / np.maximum(pixels[..., 2:], .1) - target[train]
        height = -np.einsum('nj,nj->n', rot[:, :, 1], t)
        return np.r_[((error * factor)[seen]).ravel(), np.minimum(xyz[..., 2]-.1, 0.).ravel(),
                     q[:3]*.35, q[3:6]*.04, q[6:]*.12, np.minimum(height, 0.)*2.]

    size = 7 if moving else 6
    bounds = np.r_[np.full(6, np.inf), 6.][:size]
    fit = least_squares(residual, np.zeros(size), bounds=(-bounds,bounds), loss='soft_l1',
                        f_scale=.04, max_nfev=60)
    if not fit.success:
        return None
    path = np.tile(np.eye(4), (len(body),1,1))
    path[:, :3, :3], path[:, :3, 3] = extrinsics(fit.x, slice(None))
    return path


def _median(values, mask):
    return np.ma.median(np.ma.array(values, mask=~mask), axis=1).filled(np.inf)


def _validate(path, K, body, target, visible, span, reliable):
    pixels, depth = project(path, K, body)
    error = np.linalg.norm(pixels-target, axis=-1) / span[:, None]
    typical = _median(error, visible)
    torso = _median(error[:, _TORSO], visible[:, _TORSO])
    limbs = _median(error[:, ~_TORSO], visible[:, ~_TORSO])
    good = (reliable & (torso <= .12) & (limbs <= .16) & (typical <= .12)
            & ((depth > .05) | ~visible).all(1))
    return good, typical, limbs


def _verified(good, held, typical, limbs):
    # Split on bad evidence. A detector dropout may provide context for
    # validation on either side but never becomes an observation itself.
    ids = np.flatnonzero(good)
    result = np.zeros(len(good), bool)
    for group in np.split(ids, np.flatnonzero(np.diff(ids) > 4)+1):
        if len(group) < 2*_MIN_HELD:
            continue
        val = group[held[group]]
        if (len(val) < _MIN_HELD or np.median(typical[val]) > .08
                or np.median(limbs[val]) > .12 or len(group) < .70*(group[-1]-group[0]+1)):
            continue
        result[group] = True
    for a,b in intervals(result):
        if b-a < 4:
            result[a:b] = False
    return result


def _across_dropout(mask, reliable, good, held, typical, limbs):
    """A verified fixed pose can also explain a short run across a detector gap.

    Only cross absent evidence, never a frame contradicting the pose. Require
    a close fit on every held-out frame and don't chain extensions together.
    """
    for a, b in intervals(good & ~mask):
        if not _MIN_HELD <= b-a < 2*_MIN_HELD:
            continue
        val = np.flatnonzero(held[a:b]) + a
        if len(val) < 3 or np.max(typical[val]) > .06 or np.max(limbs[val]) > .09:
            continue
        for side in (np.arange(a-1, max(-1,a-14), -1), np.arange(b, min(len(mask),b+13))):
            seen = side[reliable[side]]
            if len(seen) and mask[seen[0]] and seen[0] != side[0]:
                yield a,b
                break


def recover_consensus(rt, K, joints, points, eligible, hw, check):
    """One shot in one motion world. Never splice two hypotheses together."""
    if eligible.sum() < 2*_MIN_HELD:
        return None
    body = joints[:, SM].astype(float)
    target, visible, span = body_evidence(points, K, eligible, hw)
    reliable = (eligible & (visible.sum(1) >= 6) & (visible[:, _TORSO].sum(1) >= 2)
                & (span >= .15*min(hw)))
    ids = np.flatnonzero(reliable)
    if len(ids) < 2*_MIN_HELD:
        return None
    held = np.zeros(len(rt), bool)
    held[ids[1::2]] = True
    train = ids[::2]
    windows = [train]
    if len(train) >= 2*_MIN_HELD:
        half = (len(train)+1)//2
        windows.extend([train[:half],train[-half:]])
    moving = not np.allclose(rt, rt[0], atol=1e-7, rtol=0)
    from .background_camera import _same_shot_step
    candidates = []
    for follow in ([True,False] if moving else [False]):
        for samples in windows:
            check()
            try:
                path = _fit(rt, K, body, points[:, MH], target, visible, span, samples, follow, check)
            except (np.linalg.LinAlgError, ValueError, FloatingPointError):
                continue
            if path is None:
                continue
            good, typical, limbs = _validate(path, K, body, target, visible, span, reliable)
            mask = _verified(good, held, typical, limbs)
            if not moving and mask.any():
                for a, b in _across_dropout(mask.copy(), reliable, good, held, typical, limbs):
                    mask[a:b] = True
            for a, b in intervals(mask):
                if (not _same_shot_step(path[a:b])
                        or np.max(abs(np.diff(np.log(K[a:b, 0, 0])))) > .10):
                    mask[a:b] = False
            val = mask & held
            if val.sum() < _MIN_HELD:
                continue
            if moving and not follow and val.sum() < .75*held.sum():
                continue
            score = (int(val.sum()), -float(np.median(typical[val])))
            candidates.append((score, mask, path, dict(
                    method='held_out_raw_similarity' if follow else 'held_out_fixed_pose',
                    training_frames=[int(samples[0]), int(samples[-1])+1],
                    validation_frames=int(val.sum()), validation_error_fraction=-score[1],
                    validation_limb_error_fraction=float(np.median(limbs[val])),
                    raw_trajectory_preserved=bool(follow or not moving))))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    score, mask, path, proof = candidates[0]
    # Two equally convincing but mutually exclusive fits on opposite sides
    # of a dropout do not establish which world origin to keep.
    for other_score, other, _, _ in candidates[1:]:
        if other_score[0] >= .9*score[0] and not (mask & other).any():
            return None
    return mask, path, proof


def _reuse_pivots(existing, K, joints, points, eligible, covered, hw, check):
    """Widen previously verified fixed runs without changing any camera pose."""
    target, visible, span = body_evidence(points, K, eligible, hw)
    reliable = (eligible & (visible.sum(1) >= 6) & (visible[:, _TORSO].sum(1) >= 2)
                & (span >= .15*min(hw)))
    runs = intervals(covered)
    for i, (a, b) in enumerate(runs):
        if b-a < 14 or not np.allclose(existing[a:b], existing[a], atol=1e-7, rtol=0):
            continue
        check()
        # Each neighboring gap can be claimed only by the nearer verified pivot.
        lo = max(a-30, (runs[i-1][1]+a)//2 if i else 0)
        hi = min(b+30, (b+runs[i+1][0])//2 if i+1 < len(runs) else len(covered))
        for start, end in ((lo, a), (b, hi)):
            if end-start < _MIN_HELD:
                continue
            s = slice(start, end)
            path = np.broadcast_to(existing[a], (end-start,4,4))
            good, typical, limbs = _validate(path, K[s], joints[s][:, SM], target[s],
                                              visible[s], span[s], reliable[s])
            for x,y in intervals(good):
                if (y-x < _MIN_HELD or np.median(typical[x:y]) > .08
                        or np.median(limbs[x:y]) > .12):
                    continue
                yield np.arange(start+x, start+y), path[x:y], dict(
                    method='same_verified_fixed_pivot', training_frames=[a,b],
                    validation_frames=y-x, validation_error_fraction=float(np.median(typical[x:y])),
                    validation_limb_error_fraction=float(np.median(limbs[x:y])),
                    raw_trajectory_preserved=True)


def missing_runs(rt, K, joints, points, eligible, existing, covered, hw, check):
    if covered.any():
        if np.allclose(rt, rt[0], atol=1e-7, rtol=0):
            yield from _reuse_pivots(existing, K, joints, points, eligible, covered, hw, check)
        return
    proposal = recover_consensus(rt, K, joints, points, eligible, hw, check)
    if proposal is not None:
        mask, path, proof = proposal
        for a,b in intervals(mask):
            yield np.arange(a,b), path[a:b], proof


def _depth_prior(path, existing, covered, train, body, points):
    """Calibrate monocular torso depth only against frames at the same verified pose."""
    observed = np.median(points[:, MH[_TORSO], 2], axis=1)
    center = np.median(body[:, _TORSO] @ path[:, :3, :3].transpose(0,2,1), axis=1)
    predicted = center[:, 2] + path[:, 2, 3]
    usable = (observed > .1) & (predicted > .1) & np.isfinite(observed)
    anchors = train & usable & covered & (np.max(abs(existing-path), axis=(1,2)) < 1e-6)
    if anchors.sum() < _MIN_HELD:
        return None
    ratios = predicted[anchors] / observed[anchors]
    scale = np.median(ratios)
    if not .75 <= scale <= 1.33 or np.percentile(abs(ratios/scale-1.), 90) > .12:
        return None
    reference = observed * scale
    samples = np.flatnonzero(train & usable)
    # Require a sustained mismatch, rather than trusting one noisy close-up.
    ratio = reference[samples] / predicted[samples]
    changed = ((ratio < .78) | (ratio > 1.28)) & ~covered[samples]
    if not any(b-a >= _MIN_HELD and samples[b-1]-samples[a] <= 3*(b-a)
               for a,b in intervals(changed)):
        return None
    estimate = np.zeros((len(path), 3))
    estimate[:, 2] = np.interp(np.arange(len(path)), samples, (reference-predicted)[samples])
    return estimate, predicted, reference, float(scale)


def recover_framing(K, joints, points, eligible, hw, existing, covered, displacement, check, *, strict_edges=False):
    """Recover smooth travel only with independent motion or scale evidence."""
    from .background_camera import _same_shot_step
    from .camera import Camera
    from .framing import _scale_change, smooth_translation

    eligible = eligible & np.isfinite(points).all((1,2))
    if np.count_nonzero(eligible & ~covered) < 2*_MIN_HELD:
        return None
    body = joints[:, SM].astype(float)
    target, visible, span = body_evidence(points, K, eligible, hw)
    reliable = (eligible & (visible.sum(1) >= 6) & (visible[:, _TORSO].sum(1) >= 2)
                & (span >= .15*min(hw)))
    ids = np.flatnonzero(reliable)
    if len(ids) < 2*_MIN_HELD:
        return None
    train = np.zeros(len(K), bool)
    train[ids[::2]] = True
    held = reliable & ~train
    if covered.any():
        # Preserve existing cameras exactly. Use the dominant stable view
        # only as an orientation reference, never as a new per-frame fit.
        a, b = max(intervals(covered), key=lambda pair: pair[1]-pair[0])
        if b-a < 2*_MIN_HELD or not np.allclose(existing[a:b], existing[a], atol=1e-7, rtol=0):
            return None
        path = np.repeat(existing[a:a+1], len(K), axis=0)
    elif displacement:
        # A static reprojection fit would rotate the estimated camera to
        # absorb the pan. Estimate orientation from centered offsets only.
        check()
        samples = ids[::2]
        samples = samples[np.linspace(0, len(samples)-1, min(len(samples), 96), dtype=int)]
        observed = points[samples][:, MH].astype(float)
        rotation = _pose_seed(body[samples], observed, np.eye(3))
        delta = np.average(observed-body[samples] @ rotation.T, axis=1, weights=_WEIGHT)
        translation = np.median(delta, axis=0)
        if -rotation[:, 1] @ translation < 0:
            return None
        path = np.tile(np.eye(4), (len(K),1,1))
        path[:, :3, :3], path[:, :3, 3] = rotation, translation
    else:
        return None
    seed = Camera(path, K, reliable, np.zeros(len(K), np.int32), hw)
    scale_change = _scale_change(seed, body, target, visible)
    if not displacement and not scale_change:
        return None
    # Penalize spurious dolly motion during a pan. Favor depth only when
    # both sides of the torso provide sustained evidence of a scale change.
    prior = (.035, .055, .001) if scale_change else (.01, .015, .01)
    depth = _depth_prior(path, existing, covered, train, body, points) if covered.any() else None
    if depth is not None:
        prior = (.002, .002, .003)
    _, initial, _ = _validate(path, K, body, target, visible, span, reliable)
    # A calibrated depth observation constrains travel directly. Excess
    # smoothing in this case delays stops and overshoots the final zoom.
    correction = smooth_translation(path, K, body, target, visible, train,
        smoothness=2.5 if depth is not None else 3.5,
        prior=prior, estimate=None if depth is None else depth[0],
        check=check, locked=covered, wrist_weight=0.)
    path[:, :3, 3] += correction
    good, typical, limbs = _validate(path, K, body, target, visible, span, reliable)
    if strict_edges:
        from .fixed_camera_refinement import _errors
        errors = _errors(path, K, joints, target, visible)
        good &= ~(errors > .25*span[:,None]).any(1)
    if depth is not None:
        _, predicted, reference, _ = depth
        good &= (reference > .1) & (abs(predicted + correction[:, 2] - reference) <= .20*reference)
    mask = _verified(good & ~covered, held, typical, limbs)
    # Don't attach a new curve to an accepted path with a discontinuous step.
    path[covered] = existing[covered]
    for lo, hi in intervals(mask):
        left = lo-1 if lo and covered[lo-1] else lo
        right = hi+1 if hi < len(mask) and covered[hi] else hi
        if not _same_shot_step(path[left:right]):
            mask[lo:hi] = False
    test = mask & held
    if test.sum() < _MIN_HELD or np.median(typical[test]) >= .8*np.median(initial[test]):
        return None
    return mask, path, dict(method='held_out_smooth_translation', validation_frames=int(test.sum()),
        matched_displacement_px=float(displacement), scale_change=bool(scale_change),
        calibrated_depth_scale=None if depth is None else depth[-1],
        validation_error_fraction=float(np.median(typical[test])),
        validation_limb_error_fraction=float(np.median(limbs[test])))
