"""Recover a verified part of a shot whose full alignment failed."""
import numpy as np

from .alignment import MH, SM, body_facing_rotation, fit_shot
from .camera import project
from .similarity import transform_camera
from .timeline import intervals


_TORSO = np.isin(SM, [1, 2, 16, 17])
_WINDOW = 90
_MIN_RUN = 45
_MIN_FIXED_RUN = 30


def _visible_median(errors, visible):
    return np.ma.median(np.ma.array(errors, mask=~visible), axis=1).filled(np.inf)


def _extend_crop(seed, aligned, K, joints, points, target, visible, span, usable, hw, check):
    """Extend a unique verified pose on the same continuous detection run."""
    from .background_camera import _same_shot_step
    from .fixed_camera_refinement import _errors
    from .framing import smooth_translation

    indices, original, details = seed
    start, end = indices[0], indices[-1] + 1
    lo, hi = next((a, b) for a, b in intervals(usable) if a <= start < b)
    if hi-lo == len(indices):
        return seed
    sl = slice(lo, hi)
    path = aligned[sl].copy()
    body = joints[sl][:, SM]
    seen = visible[sl]
    # Match the seed's training parity. Neither the ray fit nor its soft
    # depth prior may use the independent validation frames.
    train = ((np.arange(lo, hi) - details['training_frames'][0]) % 2 == 0) & (seen.sum(1) >= 4)
    samples = np.flatnonzero(train)
    if len(samples) < 7:
        return seed
    xyz = body @ path[:, :3, :3].transpose(0, 2, 1) + path[:, None, :3, 3]
    error = points[sl][:, MH] - xyz
    bias = np.ma.median(np.ma.array(error, mask=np.broadcast_to(~seen[..., None], xyz.shape)), axis=1)
    prior = np.column_stack([np.interp(np.arange(hi-lo), samples, values[samples]) for values in bias.T])
    shift = smooth_translation(path, K[sl], body, target[sl], seen, train, smoothness=1.35,
                               prior=(.006, .006, .025), estimate=prior, check=check)
    path[:, :3, 3] += shift
    pixels = _errors(path, K[sl], joints[sl], target[sl], seen)
    typical = _visible_median(pixels, seen) / span[sl]
    largest = np.max(np.where(seen, pixels, 0.), axis=1) / span[sl]
    # When only knees and ankles are visible, verify the feet independently.
    # SAM big/small toe midpoints and the two SMPL foot joints are unused by the fit.
    toes = np.stack([points[sl, 15:17].mean(1), points[sl, 18:20].mean(1)], axis=1)
    foot_target, depth = project(np.broadcast_to(np.eye(4), path.shape), K[sl], toes)
    foot, foot_depth = project(path, K[sl], joints[sl][:, [10, 11]])
    foot_seen = ((depth > .05) & (foot_depth > .05) & (foot_target >= 0).all(2)
                 & (foot_target < np.asarray(hw)[::-1]).all(2))
    toe_error = _visible_median(np.linalg.norm(foot - foot_target, axis=2), foot_seen) / span[sl]
    legs = seen[:, 8:].all(1) & (toe_error <= .24)
    strong = seen.sum(1) >= 6
    good = ((strong & (typical <= .12)) | (legs & (typical <= .17))) & (largest <= .30)
    old = _errors(original, K[indices], joints[indices], target[indices], visible[indices])
    new = pixels[indices-lo]
    if (np.nanmedian(new) > np.nanmedian(old) + 1e-6
            or np.nanpercentile(new, 95) > np.nanpercentile(old, 95) + 1e-6):
        return seed
    for a, b in intervals(good):
        if a+lo > start or b+lo < end or b-a <= len(indices):
            continue
        run = np.arange(a, b)
        held = run[~train[run]]
        sparse = run[~strong[run]]
        if (np.median(typical[held]) > .09 or (len(sparse) and np.median(toe_error[sparse]) > .15)
                or not _same_shot_step(path[a:b]) or np.max(abs(np.diff(np.log(K[sl][a:b, 0, 0])))) > .1):
            continue
        if np.min(-np.einsum('ti,ti->t', path[a:b, :3, 1], path[a:b, :3, 3])) < 0.:
            return seed
        return run+lo, path[a:b], dict(method='cropped_body_continuation', scale=details['scale'],
            seed_validation_limb_error_fraction=details['validation_limb_error_fraction'],
            foot_error_fraction=float(np.median(toe_error[sparse])) if len(sparse) else None,
            seed_frames=[int(start), int(end)], training_frames=[lo, hi],
            validation_frames=len(held), validation_error_fraction=float(np.median(typical[held])),
            foot_verified_frames=int(len(sparse)), visible_median_px=float(np.nanmedian(pixels[a:b])),
            raw_trajectory_preserved=False)
    return seed


def _separate_crops(rt, K, joints, points, target, visible, span, hw, up, anchor, check):
    """Independently confirm short reappearances separated by unusable frames."""
    from .background_camera import _same_shot_step
    from .fixed_camera_refinement import _errors
    from .framing import smooth_translation

    tips = np.isin(SM, [20, 21, 7, 8])
    enough = ((visible.sum(1) >= 5) & visible[:, tips].any(1) & (span >= .3 * min(hw))
              & (visible[:, :2].all(1) | visible[:, 6:8].all(1)))
    result = []
    for a, b in intervals(enough):
        if b-a < 9 or (a <= anchor[-1]+1 and b >= anchor[0]):
            continue
        check()
        sl = slice(a, b)
        train = np.arange(a, b, 2)
        obs, body = points[train][:, MH], joints[train][:, SM]
        try:
            facing = body_facing_rotation(rt[train], obs, body)
            fit = fit_shot(rt[train], K[train], obs, body, up, facing, 1.,
                           image_size_hw=hw, check=check, fit_joints=~tips)
        except (ValueError, np.linalg.LinAlgError):
            continue
        path = transform_camera(rt[sl], fit['world_rotation'], fit['world_scale'], fit['world_translation'])
        # Withhold all wrists and ankles as well as every other frame.
        shift = smooth_translation(path, K[sl], joints[sl][:, SM], target[sl], visible[sl] & ~tips,
                                   np.arange(b-a) % 2 == 0, smoothness=1.5, prior=(.035, .055, .01), check=check)
        path[:, :3, 3] += shift
        if (not _same_shot_step(path) or np.max(abs(np.diff(np.log(K[sl, 0, 0])))) > .1
                or np.linalg.norm(shift, axis=1).max() > .25):
            continue
        pixels = _errors(path, K[sl], joints[sl], target[sl], visible[sl])
        errors = pixels / span[sl, None]
        typical = np.nanmedian(errors, axis=1)
        # Reject a bad distal landmark even at a boundary. Keep only one
        # contiguous interval, never stitch across a bad frame.
        supported = intervals((typical <= .12) & (np.nanmax(errors, axis=1) <= .30))
        if len(supported) != 1:
            continue
        lo, hi = supported[0]
        held = np.arange(lo + (1 - lo % 2), hi, 2)
        distal = float(np.nanmedian(errors[lo:hi, tips]))
        centers = -np.einsum('tji,tj->ti', path[:, :3, :3], path[:, :3, 3])
        if (hi-lo < 8 or len(held) < 4 or np.median(typical[held]) > .09 or distal > .12
                or np.nanpercentile(errors[lo:hi], 95) > .18 or centers[lo:hi, 1].min() < 0.):
            continue
        result.append((np.arange(a+lo, a+hi), path[lo:hi], dict(method='cropped_body_reacquisition',
            scale=fit['world_scale'], training_frames=[a, b], validation_frames=len(held),
            validation_error_fraction=float(np.median(typical[held])), validation_limb_error_fraction=distal,
            visible_median_px=float(np.nanmedian(pixels[lo:hi])), raw_trajectory_preserved=False)))
    return result


def recover_cropped_run(rt, K, joints, points, usable, image_size_hw, up, *, check):
    """Verify a unique seed interval and independently supported close-up runs."""
    from .background_camera import _same_shot_step
    from .fixed_camera_refinement import body_evidence, _errors

    target, visible, span = body_evidence(points, K, usable, image_size_hw)
    # A two-joint shoulder or hip span alone cannot establish a camera.
    # Require both arms or both legs, with independent distal landmarks.
    enough = (visible.sum(1) >= 6) & (span >= .3 * min(image_size_hw))
    candidates = []
    for start in (0, 6):
        core, tips = slice(start, start+4), slice(start+4, start+6)
        supported = enough & visible[:, core].all(1) & visible[:, tips].any(1)
        for lo, hi in intervals(supported):
            if hi-lo < 16:
                continue
            check()
            train = np.arange(lo, hi, 2)
            obs, motion = points[train][:, MH], joints[train][:, SM]
            fit_joints = np.ones(len(SM), bool)
            fit_joints[tips] = False
            try:
                facing = body_facing_rotation(rt[train], obs, motion)
                fit = fit_shot(rt[train], K[train], obs, motion, up, facing, 1.,
                               image_size_hw=image_size_hw, check=check, fit_joints=fit_joints)
            except (ValueError, np.linalg.LinAlgError):
                continue
            sl = slice(lo, hi)
            path = transform_camera(rt[sl], fit['world_rotation'], fit['world_scale'], fit['world_translation'])
            if not _same_shot_step(path) or np.max(abs(np.diff(np.log(K[sl, 0, 0])))) > .1:
                continue
            pixels = _errors(path, K[sl], joints[sl], target[sl], visible[sl])
            errors = pixels / span[sl, None]
            typical = np.nanmedian(errors, axis=1)
            distal = np.nanmedian(errors[:, tips], axis=1)
            good = (typical <= .12) & (distal <= .2) & (np.nanmax(errors[:, core], axis=1) <= .2)
            for a, b in intervals(good):
                held = np.arange(a + (1 - a % 2), b, 2)
                if b-a < 15 or len(held) < 7 or np.median(typical[held]) > .09 or np.median(distal[held]) > .15:
                    continue
                candidates.append((np.arange(lo+a, lo+b), path[a:b], dict(
                    method='cropped_body_holdout', scale=fit['world_scale'], training_frames=[lo, hi],
                    validation_frames=len(held), validation_error_fraction=float(np.median(typical[held])),
                    validation_limb_error_fraction=float(np.median(distal[held])),
                    visible_median_px=float(np.nanmedian(pixels[a:b])), raw_trajectory_preserved=True), fit))
    if len(candidates) != 1:
        return None
    indices, path, details, fit = candidates[0]
    seed = indices, path, details
    aligned = transform_camera(rt, fit['world_rotation'], fit['world_scale'], fit['world_translation'])
    try:
        run = _extend_crop(seed, aligned, K, joints, points, target, visible, span, usable, image_size_hw, check)
        extra = _separate_crops(rt, K, joints, points, target, visible, span, image_size_hw, up, run[0], check)
    except (np.linalg.LinAlgError, FloatingPointError):
        return [seed]
    from .sparse_crop import sparse_views

    runs = [run, *extra]
    try:
        additions = sparse_views(runs, rt, K, joints, points, target, visible, span, usable, image_size_hw, check)
    except (np.linalg.LinAlgError, FloatingPointError):
        return runs
    return [*runs, *additions]


def recover_supported_run(rt, K, joints, points, usable, image_size_hw, up, scale_prior, *, check, ground_min,
                          joined=False, isolated=False):
    """Publish one coherent raw-camera path confirmed by held-out joints and frames.

    Close-ups without enough shared torso and limb landmarks stay uncovered.
    One similarity applies to the entire verified run and never edits the motion.
    """
    minimum_length = _MIN_FIXED_RUN if joined else 2 * _WINDOW
    if len(rt) < (16 if isolated else minimum_length):
        return None
    # A fixed camera has no translation scale to estimate. For explicitly
    # joined tracks, keep one verified, dominant run at a single fixed pivot.
    centers = -np.einsum('tji,tj->ti', rt[:, :3, :3], rt[:, :3, 3])
    stationary = np.linalg.norm(np.ptp(centers, axis=0)) < .015
    if stationary and not (joined and np.allclose(rt, rt[0], rtol=0, atol=1e-7)):
        return None
    if stationary:
        scale_prior = 1.
    motion, observed = joints[:, SM], points[:, MH]
    pixels, depth = project(np.broadcast_to(np.eye(4), rt.shape), K, observed)
    visible = (usable[:, None] & (depth > .05) & (pixels >= 0).all(2)
               & (pixels < np.asarray(image_size_hw)[::-1]).all(2))
    span = (np.where(visible[..., None], pixels, -np.inf).max(1)
            - np.where(visible[..., None], pixels, np.inf).min(1))
    size = np.maximum(np.linalg.norm(span, axis=1), 1.)
    good = ((visible[:, _TORSO].sum(1) >= 3) & (visible[:, ~_TORSO].sum(1) >= 3)
            & (size >= .15 * min(image_size_hw)))
    best = None
    observed_count = int(usable.sum())
    for a, b in intervals(good):
        # Never pick one of two equally plausible stationary fragments. Require
        # a majority of all observations in this span, and verify a majority
        # of that span against held-out frames and independent limb landmarks.
        if stationary and 2 * (b-a) <= observed_count:
            continue
        minimum = max(_MIN_FIXED_RUN, (b-a)//2+1) if stationary else _MIN_RUN
        window = min(_WINDOW, b-a) if stationary or len(rt) < 2 * _WINDOW else _WINDOW
        if isolated:
            # A separate generation can have a different origin. Test one
            # similarity on the run and, if necessary, on its two ends.
            minimum = 15
        if b-a < max(minimum, window):
            continue
        windows = [(int(t), window) for t in np.unique(np.linspace(a, b-window, min(7, 1+(b-a)//30), dtype=int))]
        if isolated and window > 16:
            windows.extend(((a, 16), (b-16, 16)))
        for start, window in windows:
            if isolated and best is not None and best[0][0] >= b-a:
                break
            check()
            training = np.arange(start, start+window, 2)
            try:
                facing = body_facing_rotation(rt[training], observed[training], motion[training])
                result = fit_shot(rt[training], K[training], observed[training], motion[training],
                                  up, facing, scale_prior, image_size_hw=image_size_hw,
                                  check=check, ground_min=ground_min, fit_joints=_TORSO)
            except (ValueError, np.linalg.LinAlgError):
                continue
            path = transform_camera(rt, result['world_rotation'], result['world_scale'], result['world_translation'])
            projection, fitted_depth = project(path, K, motion)
            errors = np.linalg.norm(projection-pixels, axis=2) / size[:, None]
            torso = _visible_median(errors[:, _TORSO], visible[:, _TORSO])
            limbs = _visible_median(errors[:, ~_TORSO], visible[:, ~_TORSO])
            supported = good & (torso <= .12) & (limbs <= .16) & ((fitted_depth > .05) | ~visible).all(1)
            if isolated:
                typical = _visible_median(errors, visible)
                supported &= (typical <= .12)
            validation = np.arange(start+1, start+window, 2)
            if supported[validation].mean() < .78:
                continue
            for lo, hi in intervals(supported):
                if hi-lo < minimum or lo >= start+window or hi <= start:
                    continue
                if isolated:
                    from .background_camera import _same_shot_step
                    held = validation[(validation >= lo) & (validation < hi)]
                    if (len(held) < 7 or np.median(typical[held]) > .08
                            or not _same_shot_step(path[lo:hi])
                            or np.max(abs(np.diff(np.log(K[lo:hi, 0, 0])))) > .10):
                        continue
                score = (hi-lo, -float(np.median(limbs[lo:hi])))
                if best is None or score > best[0]:
                    indices = np.arange(lo, hi)
                    held_out = held if isolated else validation[supported[validation]]
                    best = score, indices, path, supported, errors, dict(
                        method='fixed_similarity_verified_on_held_out_body_evidence',
                        scale=result['world_scale'], training_frames=[int(start), int(start+window)],
                        validation_frames=int(len(held_out)),
                        validation_limb_error_fraction=float(np.median(limbs[held_out])),
                        visible_median_px=float(np.median(np.linalg.norm(projection[indices]-pixels[indices], axis=2)[visible[indices]])),
                        raw_trajectory_preserved=True,
                    )
    if best is None:
        return None
    _, indices, path, supported, errors, report = best
    # Independently observed stretches outside the training window may
    # agree with the very same path. Do not fit a second camera or bridge
    # frames between them. Keep the dominant-run rule for fixed cameras.
    runs = [(indices, path[indices], report)]
    if not stationary and not isolated:
        from .background_camera import _same_shot_step
        start, end = report['training_frames']
        typical = _visible_median(errors, visible)
        for lo, hi in intervals(supported & (typical <= .12)):
            if (hi-lo < 15 or (lo < end and hi > start)
                    or (lo <= indices[-1] and hi > indices[0])):
                continue
            check()
            if (np.median(typical[lo:hi]) > .08 or not _same_shot_step(path[lo:hi])
                    or np.max(abs(np.diff(np.log(K[lo:hi, 0, 0])))) > .10):
                continue
            held = np.arange(lo, hi)
            px = errors[held] * size[held, None]
            runs.append((held, path[held], dict(
                method='same_similarity_verified_outside_training_window',
                scale=report['scale'], training_frames=report['training_frames'],
                validation_frames=hi-lo, validation_error_fraction=float(np.median(typical[held])),
                visible_median_px=float(np.median(px[visible[held]])), raw_trajectory_preserved=True)))
    return runs


def _refit_joined_fixed(rt, K, joints, points, hw, up, previous, check):
    """A shared pivot may pass the median test while both ends drift badly."""
    from .fixed_camera_refinement import _errors, _fit_path, body_evidence

    if not np.allclose(rt, rt[0], atol=1e-7, rtol=0):
        return None
    target, visible, span = body_evidence(points, K, np.ones(len(rt), bool), hw)
    if not ((visible[:, _TORSO].sum(1) >= 3) & (visible[:, ~_TORSO].sum(1) >= 3)).all():
        return None
    old = _errors(previous, K, joints, target, visible) / span[:, None]
    if not any(b-a >= 6 for a,b in intervals(np.nanmedian(old, axis=1) > .12)):
        return None
    try:
        fit = _fit_path(rt, K, K, joints, points, visible, up, check, hw)
    except (ValueError, np.linalg.LinAlgError):
        return None
    if fit is None:
        return None
    path, training = fit
    held = np.ones(len(path), bool)
    held[training] = False
    new = _errors(path, K, joints, target, visible) / span[:, None]
    before, after = (np.nanpercentile(e[held], [50,90,95]) for e in (old, new))
    if (not np.isfinite(new[visible]).all() or np.max(new[visible]) > 1.
            or after[0] > .08 or after[1] > .20 or np.any(after >= before)
            or after[0] > .8*before[0]
            or np.nanmedian(new[held][:, ~_TORSO]) >= np.nanmedian(old[held][:, ~_TORSO])
            or any(b-a >= 6 for a,b in intervals(np.nanmedian(new, axis=1) > .12))):
        return None
    return path, dict(method='joined_fixed_pivot_refit', validation_frames=int(held.sum()),
        validation_error_before=float(before[0]), validation_error_fraction=float(after[0]),
        raw_trajectory_preserved=True)


def recover_joined_runs(rt, K, joints, points, usable, covered, hw, up, scale, fragments,
                        first, start, stop, *, check, common_path=None):
    """Re-anchor only disjoint joined runs with their own observations.

    Never extrapolate across gaps. A shared fixed fit is replaced only when
    withheld frames and limbs independently confirm a better single pivot.
    """
    spans = sorted((max(start, int(row['start'])-first), min(stop, int(row['end'])+1-first))
                   for row in fragments if 'start' in row and 'end' in row)
    spans = [(lo, hi) for lo, hi in spans if lo < hi]
    if len(spans) < 2 or any(right < left+4 for (_,left),(right,_) in zip(spans, spans[1:])):
        return
    if any(usable[left:right].any() for (_,left),(right,_) in zip(spans, spans[1:])):
        return
    for lo, hi in spans:
        for a, b in intervals(usable[lo:hi]):
            a, b = lo+a, lo+b
            if b-a < 16:
                continue
            check()
            s = slice(a,b)
            if (covered[max(start,a-3):a].any() or covered[b:min(stop,b+3)].any()):
                continue
            if covered[s].any():
                if common_path is not None and covered[s].all():
                    candidate = _refit_joined_fixed(rt[s], K[s], joints[s], points[s], hw, up, common_path[s], check)
                    if candidate is not None:
                        path, proof = candidate
                        yield np.arange(a,b), path, dict(**proof, fragment_range=[lo,hi], training_frames=[a,b])
                continue
            recovered = recover_supported_run(rt[s], K[s], joints[s], points[s], usable[s], hw,
                up, scale, check=check, ground_min=0., joined=True, isolated=True)
            for indices, path, verified in recovered or ():
                verified['training_frames'] = [a+t for t in verified['training_frames']]
                verified['fragment_range'] = [lo, hi]
                yield a+indices, path, verified
