"""Recheck shot framing after the motion gate, without tracking the actor frame by frame."""
from dataclasses import replace

import numpy as np
from scipy.optimize import least_squares
from scipy.spatial.transform import Rotation

from .alignment import SM, yaw_matrix
from .camera import project
from .fixed_camera_refinement import _TORSO, _errors, body_evidence
from .similarity import transform_camera


def _fit(rt, K, joints, target, visible, span, train, check, *, relative_only):
    # Calibrate the travel direction separately from optical yaw. The entire
    # centre path still receives just one similarity, including stationary
    # intervals. No frame-wise offsets or changes to camera pitch and roll.
    x = joints[train][:, SM]
    center = np.median(x[:, _TORSO], axis=(0, 1))
    used = visible[train]
    observed = target[train][used]
    size = np.broadcast_to(span[train, None], used.shape)[used]
    normalization = size[:, None] if relative_only else np.sqrt(size[:, None] * np.median(size))

    centers = -np.einsum('tji,tj->ti', rt[:, :3, :3], rt[:, :3, 3])
    travel = centers - np.median(centers[train], axis=0)

    def transform(indices, params):
        rotation = yaw_matrix(params[0])
        scale = np.exp(params[4])
        direction = Rotation.from_rotvec(params[5:]).as_matrix()
        shift = travel[indices] @ (direction.T - np.eye(3))
        offset = params[1:4] + center - scale*(rotation @ center)
        return transform_camera(rt[indices], rotation, scale, offset + scale*(shift @ rotation.T))

    def residual(params):
        check()
        pixels, depth = project(transform(train, params), K[train], x)
        # Pixel-only fitting overweights close-ups in a shot with a zoom.
        offsets = (pixels[used] - observed) / normalization
        return np.r_[offsets.ravel(), np.minimum(depth[used] - .05, 0.) * 10.,
                     params[:5] * .25, params[5:] * 1.2]

    bounds = np.array([np.deg2rad(10.), 1., .5, 1., np.log(1.6), .1, .06, .1])
    result = least_squares(residual, np.zeros(8), bounds=(-bounds, bounds),
                           loss='soft_l1', f_scale=.12, max_nfev=40)
    if not result.success:
        return None
    return transform(slice(None), result.x), result.x


def _score(error, span, frames):
    pixels = error[frames]
    normalized = pixels / span[frames, None]
    typical = np.nanmedian(normalized, axis=1)
    return dict(mean_fraction=float(np.mean(typical)), p90_fraction=float(np.percentile(typical, 90)),
                p95_px=float(np.nanpercentile(pixels, 95)), median_px=float(np.nanmedian(pixels)))


def _refine_shot(shot, source_K, points, joints, eligible, previous, check):
    from .quality import projection_check

    target, visible, span = body_evidence(points, source_K, eligible, shot.image_size_hw)
    seen = visible.sum(1) >= 6
    reliable = np.flatnonzero(seen & (visible[:, _TORSO].sum(1) >= 3))
    if len(reliable) < 18:
        return None
    train = reliable[::3]
    held = seen.copy()
    held[train] = False
    old = _errors(shot.RT, shot.K, joints, target, visible)
    baseline = _score(old, span, held)
    minimum_height = min(0., shot.centers[:, 1].min()) - .001
    previous_count = sum(hi - lo for lo, hi in previous)
    for relative_only in (False, True):
        try:
            fit = _fit(shot.RT, shot.K, joints, target, visible, span, train, check,
                       relative_only=relative_only)
        except (ValueError, np.linalg.LinAlgError, FloatingPointError):
            return None
        if fit is None:
            return None
        candidate, params = fit
        updated = replace(shot, RT=candidate)
        if updated.centers[:, 1].min() < minimum_height:
            return None
        new = _errors(candidate, shot.K, joints, target, visible)
        if not np.isfinite(new[visible]).all() or (new[visible] >= 1e6).any():
            return None
        score = _score(new, span, held)
        if (score['mean_fraction'] > .97 * baseline['mean_fraction']
                or score['p90_fraction'] > .96 * baseline['p90_fraction']
                or score['p95_px'] > baseline['p95_px']
                or score['median_px'] > baseline['median_px'] + 1.):
            return None
        if (np.nanpercentile(new[seen], 95) > np.nanpercentile(old[seen], 95)
                or np.nanmedian(new[seen]) > np.nanmedian(old[seen]) + 1.):
            return None
        ranges = projection_check(updated, source_K, points, joints, eligible)['warning_ranges']
        if sum(hi - lo for lo, hi in ranges) >= previous_count:
            return None
        # A shorter total can hide a new alert on a previously good frame.
        # Retry once with equal weight per body span, using the same training frames.
        if any(not any(lo <= a and b <= hi for lo, hi in previous) for a, b in ranges):
            continue
        details = dict(validation_frames=int(held.sum()), relative_only=relative_only,
                       holdout_before=baseline, holdout_after=score, scale_ratio=float(np.exp(params[4])),
                       yaw_deg=float(np.rad2deg(params[0])), translation_m=params[1:4].tolist(),
                       travel_rotation_vector_rad=params[5:].tolist())
        return candidate, details
    return None


def refine_projection(camera, source_K, points, joints, eligible, report, *, check):
    """Only replace an already valid shot if unseen frames confirm lower projection error."""
    before = report['projection_check']
    if not before['warning_ranges']:
        return camera
    from .quality import projection_check

    affected = {camera.shot_ids[a-camera.track_start] for a, _ in before['warning_ranges']}
    # A background-only registration may be tied to a different shot. Preserve
    # those cameras and their references as a unit.
    for row in report.get('background_alignment', []):
        affected.discard(row['shot'])
        for frame in row.get('reference_source_frames', []):
            local = frame - camera.track_start
            if 0 <= local < len(camera.RT):
                affected.discard(camera.shot_ids[local])
    output = camera.RT.copy()
    accepted = []
    for sid in sorted(affected):
        check()
        idx = np.flatnonzero(camera.shot_ids == sid)
        if not camera.camera_valid[idx].all() or np.any(np.diff(idx) != 1):
            continue
        shot = replace(camera, RT=camera.RT[idx], K=camera.K[idx], camera_valid=camera.camera_valid[idx],
                       shot_ids=camera.shot_ids[idx], track_start=int(camera.track_start + idx[0]))
        previous = [(lo, hi) for lo, hi in before['warning_ranges']
                    if camera.shot_ids[lo - camera.track_start] == sid]
        result = _refine_shot(shot, source_K[idx], points[idx], joints[idx], eligible[idx], previous, check)
        if result is not None:
            output[idx], details = result
            accepted.append(dict(shot=int(sid), **details))
    if not accepted:
        return camera
    result = replace(camera, RT=output)
    report['projection_refinement'] = dict(method='shot_center_similarity_and_optical_yaw',
                                           before=before, accepted=accepted)
    report['projection_check'] = projection_check(result, source_K, points, joints, eligible)
    return result
