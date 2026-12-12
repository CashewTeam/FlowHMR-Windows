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


def recover_supported_run(rt, K, joints, points, usable, image_size_hw, up, scale_prior, *, check, ground_min,
                          joined=False):
    """Publish one coherent raw-camera path confirmed by held-out joints and frames.

    Close-ups without enough shared torso and limb landmarks stay uncovered.
    One similarity applies to the entire verified run and never edits the motion.
    """
    if len(rt) < (_MIN_FIXED_RUN if joined else 2 * _WINDOW):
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
        if b-a < max(minimum, window):
            continue
        for start in np.unique(np.linspace(a, b-window, min(7, 1+(b-a)//30), dtype=int)):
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
            validation = np.arange(start+1, start+window, 2)
            if supported[validation].mean() < .78:
                continue
            for lo, hi in intervals(supported):
                if hi-lo < minimum or lo >= start+window or hi <= start:
                    continue
                score = (hi-lo, -float(np.median(limbs[lo:hi])))
                if best is None or score > best[0]:
                    indices = np.arange(lo, hi)
                    held_out = validation[supported[validation]]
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
    if not stationary:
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
