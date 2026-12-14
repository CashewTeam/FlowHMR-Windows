"""Recover fast push-ins and short tails of an accepted background solve."""
import numpy as np

from .alignment import MH, SM
from .background_camera import _same_shot_step
from .consensus_camera import _pose_seed, _validate, _verified, _WEIGHT
from .fixed_camera_refinement import _TORSO, body_evidence, _errors
from .framing import smooth_translation
from .timeline import intervals


def bracketed_runs(existing, lens, joints, target, visible, span, support, covered, hw, check):
    """Verify short gaps bracketed by two independent poses in one motion world."""
    from scipy.spatial.transform import Rotation, Slerp
    from .background_camera import _camera_centers

    reliable = (support & (visible.sum(1) >= 6) & (visible[:, _TORSO].sum(1) >= 2)
                & (span >= .15*min(hw)))
    for a,b in intervals(~covered):
        if not 8 <= b-a <= 20 or a < 4 or b+4 > len(covered):
            continue
        if not (covered[a-4:a].all() and covered[b:b+4].all()):
            continue
        check()
        sl = slice(a-1,b+1)
        seen = reliable[sl].copy()
        seen[[0,-1]] = False
        ids = np.flatnonzero(seen)
        if len(ids) < max(8,b-a-2) or np.any(np.diff(ids) > 2):
            continue
        ends = existing[[a-1,b]]
        rotation = Rotation.from_matrix(ends[:,:3,:3])
        if (rotation[0].inv()*rotation[1]).magnitude() > np.deg2rad(10):
            continue
        times = np.linspace(0., 1., b-a+2)
        rot = Slerp([0.,1.], rotation)(times).as_matrix()
        centers = _camera_centers(ends)
        center = centers[0]+times[:,None]*(centers[1]-centers[0])
        path = np.tile(np.eye(4), (len(times),1,1))
        path[:,:3,:3] = rot
        path[:,:3,3] = -(rot @ center[:,:,None])[:,:,0]
        if not _same_shot_step(path) or np.max(abs(np.diff(np.log(lens[sl,0,0])))) > .10:
            continue
        train = np.zeros_like(seen)
        train[ids[::2]] = True
        held = seen & ~train
        body = joints[sl][:,SM].astype(float)
        locked = np.zeros_like(train)
        locked[[0,-1]] = True
        shift = smooth_translation(path, lens[sl], body, target[sl], visible[sl], train,
            smoothness=2.5, prior=(.002,.002,.003), check=check, locked=locked, wrist_weight=0.)
        if np.max(np.linalg.norm(shift,axis=1)) > .10:
            continue
        path[:,:3,3] += shift
        good, typical, limbs = _validate(path, lens[sl], body, target[sl], visible[sl], span[sl], seen)
        errors = _errors(path, lens[sl], joints[sl], target[sl], visible[sl])
        if (not good[seen].all() or np.any(errors[seen] > .25*span[sl][seen,None])
                or np.median(typical[held]) > .08 or np.median(limbs[held]) > .12
                or not _same_shot_step(path) or _camera_centers(path)[:,1].min() < 0):
            continue
        yield a-1+ids, path[ids], dict(validation_frames=int(held.sum()),
            validation_error_fraction=float(np.median(typical[held])),
            validation_limb_error_fraction=float(np.median(limbs[held])))


def extend_travel(lens, source_K, joints, points, eligible, hw, existing, covered, check, *, measured):
    """Keep the lens and orientation fixed to independent evidence.

    A new fit requires verified scenery motion and large depth change. If
    there is already a background solve, only allow small framing residuals
    and keep all accepted matrices exactly as they are.
    """
    if (not measured and covered.any()) or (measured and covered.sum() < 14):
        return None
    target, visible, span = body_evidence(points, source_K, eligible, hw)
    reliable = (eligible & np.isfinite(points).all((1,2)) & (visible.sum(1) >= 6)
                & (visible[:, _TORSO].sum(1) >= 2) & (span >= .15*min(hw)))
    ids = np.flatnonzero(reliable)
    if len(ids) < 14 or np.count_nonzero(reliable & ~covered) < (8 if measured else 14):
        return None
    train = np.zeros(len(lens), bool)
    samples = ids[::2]
    train[samples] = True
    held = reliable & ~train
    check()
    body = joints[:, SM].astype(float)
    if measured:
        path = existing.copy()
        _, before, _ = _validate(path, lens, body, target, visible, span, reliable)
        shift = smooth_translation(path, lens, body, target, visible, train, check=check,
            smoothness=3., prior=(.05,.05,.02), locked=covered, wrist_weight=0.)
        if np.max(np.linalg.norm(shift, axis=1)) > .25:
            return None
        method = 'background_path_extension'
    else:
        observed = points[samples][:, MH].astype(float)
        depth = np.median(observed[:, _TORSO, 2], axis=1)
        near, far = np.percentile(depth, [15,85])
        if near < .2 or far < 1.5*near:
            return None
        # Confirm the change in projected scale, independently of the body
        # translation estimate. Staggered samples keep the holdout unseen.
        sizes = span[samples]
        if np.median(sizes[depth <= near]) < 1.2*np.median(sizes[depth >= far]):
            return None
        rot = _pose_seed(body[samples], observed, np.eye(3))
        dt = np.average(observed-body[samples] @ rot.T, axis=1, weights=_WEIGHT)
        center = np.median(dt, axis=0)
        path = np.tile(np.eye(4), (len(lens),1,1))
        path[:,:3,:3], path[:,:3,3] = rot, center
        _, before, _ = _validate(path, lens, body, target, visible, span, reliable)
        guess = np.stack([np.interp(np.arange(len(path)), samples, values)
                          for values in (dt-center).T], axis=1)
        shift = smooth_translation(path, lens, body, target, visible, train, check=check,
            estimate=guess, smoothness=2., prior=(.001,.001,.005), wrist_weight=0.)
        method = 'background_supported_depth_travel'
    path[:,:3,3] += shift
    good, typical, limbs = _validate(path, lens, body, target, visible, span, reliable)
    errors = _errors(path, lens, joints, target, visible)
    good &= ~covered & ~(errors > .25*span[:,None]).any(1)
    good &= np.einsum('ni,ni->n', path[:,:3,1], path[:,:3,3]) <= 0
    if measured:
        # Require a nearby accepted part of this same measured path.
        mask = np.zeros_like(covered)
        for a,b in intervals(good):
            nearby = covered[max(0,a-5):min(b+5,len(covered))]
            val = held[a:b]
            if (b-a >= 8 and nearby.any() and val.sum() >= 4
                    and np.median(typical[a:b][val]) <= .08 and np.median(limbs[a:b][val]) <= .12):
                mask[a:b] = True
    else:
        mask = _verified(good, held, typical, limbs)
    for a,b in intervals(mask):
        # Include the measured trajectory through any short detection loss.
        section = slice(max(0,a-5),min(b+5,len(path))) if measured else slice(a,b)
        if (not _same_shot_step(path[section])
                or np.max(abs(np.diff(np.log(lens[section,0,0])))) > .10):
            mask[a:b] = False
    test = mask & held
    if test.sum() < (4 if measured else 7) or np.median(typical[test]) >= .8*np.median(before[test]):
        return None
    return mask, path, dict(method=method, validation_frames=int(test.sum()),
        validation_error_fraction=float(np.median(typical[test])),
        validation_limb_error_fraction=float(np.median(limbs[test])))
