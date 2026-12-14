"""Correct coherent sideways drift in a single world-space motion before foot IK."""

import numpy as np
from scipy.linalg import solveh_banded

from flowhmr.multishot.alignment import MH, SM, body_facing_rotation, fit_shot
from flowhmr.multishot.fixed_camera_refinement import _TORSO, _errors, body_evidence
from flowhmr.multishot.timeline import intervals


def _lateral_curve(body, observed, pose, train, axis, check):
    """Solve one displacement along the horizontal ground axis per frame.

    A point (X,Y,Z) on image ray (u,v,1) satisfies X-uZ = Y-vZ = 0.
    Only shoulder and hip rays contribute. The second-difference prior
    selects slow drift over pose jitter or a single bad detection.
    """
    n = len(body)
    xyz = body[train][:, _TORSO] @ pose[:3, :3].T + pose[:3, 3]
    points = observed[train][:, _TORSO]
    rays = points[..., :2] / points[..., 2:]
    residual = xyz[..., :2] - rays * xyz[..., 2:]
    direction = pose[:3, :3] @ axis
    jac = direction[:2] - rays * direction[2]
    # Normal equations for the [1, -2, 1] stencil, in band storage.
    band = np.zeros((3, n))
    interior = np.ones(n - 2)
    band[0] = np.convolve(interior, [1., 4., 1.])
    band[1, :-1] = np.convolve(interior, [-2., -2.])
    band[2, :-2] = 1.
    band *= 15. ** 4  # half a second at the pipeline's 30 fps
    band[0] += .015
    shift = np.zeros(n)
    rhs = np.zeros(n)
    for _ in range(4):
        check()
        error = residual + shift[train, None, None] * jac
        weight = .25 / np.sqrt(1. + (error**2).sum(2) / .10**2)
        normal = band.copy()
        normal[0, train] += (weight * (jac**2).sum(2)).sum(1)
        rhs[train] = -(weight * (jac * residual).sum(2)).sum(1)
        shift = solveh_banded(normal, rhs, lower=True)
    return shift[:, None] * axis


def fixed_drift_offsets(points, K, observed, joints, image_size_hw, stationary, *, check):
    """Use independent scene, limb and held-out frame evidence to authorize a correction.

    Call only for an unedited single-person track in fixed-camera mode.
    Rotation, vertical position, depth along the viewing direction on the
    ground, and the initial world position are never fitted per frame.
    """
    n = len(points)
    if n < 90 or not np.allclose(K, K[0]) or not np.isfinite(K).all():
        return None
    target, visible, span = body_evidence(points, K, observed, image_size_hw)
    reliable = visible[:, _TORSO].all(1) & visible[:, 8:].all(1)
    if reliable.mean() < .9 or any(b-a > 6 for a, b in intervals(~reliable)):
        return None
    train = np.flatnonzero(reliable)[::2]
    held = np.flatnonzero(reliable)[1::2]
    sample = train[np.linspace(0, len(train)-1, min(240, len(train))).astype(int)]
    skeleton = joints[0:n]
    body, source = skeleton[:, SM], points[:, MH]
    if not np.isfinite(body).all() or not np.isfinite(source[sample]).all():
        return None
    raw = np.broadcast_to(np.eye(4), (len(sample), 4, 4))
    try:
        facing = body_facing_rotation(raw, source[sample], body[sample])
        # Jointly estimating camera distance and drift from the initial
        # trajectory can explain travel by shrinking the actor. Re-estimate
        # the single camera once after removing the provisional displacement.
        # Neither pass sees validation frames. Both solve against the
        # original skeleton so a displacement is never applied twice.
        offset = np.zeros((n, 3))
        for iteration in range(2):
            fit = fit_shot(raw, K[sample], source[sample], body[sample] + offset[sample, None],
                           facing[1], facing, 1., image_size_hw=image_size_hw, check=check)
            pose = fit['RT'][0]
            if abs(pose[0, 1]) > .25 or pose[1, 1] > -.75:
                return None
            path = np.broadcast_to(pose, (n, 4, 4))
            if iteration == 0:
                before = _errors(path, K, skeleton, target, visible)
                poor = np.zeros(n, bool)
                poor[reliable] = np.nanmedian(before[reliable], axis=1) > .12 * span[reliable]
                if not any(b-a >= 6 for a, b in intervals(poor)):
                    return None
            axis = pose[0, :3].copy()
            axis[1] = 0.
            axis /= np.linalg.norm(axis)
            offset = _lateral_curve(body, source, pose, train, axis, check)
    except (ValueError, np.linalg.LinAlgError):
        return None
    if (np.max(np.linalg.norm(offset, axis=1)) > .75
            or np.max(np.linalg.norm(np.diff(offset, axis=0), axis=1)) > .012):
        return None
    after = _errors(path, K, skeleton + offset[:, None], target, visible)
    # Never move the feet just because the torso turns. Only the shoulder
    # and hip rays enter the curve. Check held-out arms and feet separately.
    for group, ratio in ((_TORSO, .85), (slice(10, 12), .90), (slice(2, 6), 1.)):
        old, new = before[held][:, group], after[held][:, group]
        if not np.isfinite(old).any():
            continue
        if (np.nanmedian(new) >= ratio * np.nanmedian(old)
                or np.nanpercentile(new, 95) > np.nanpercentile(old, 95)):
            return None
    if np.any((np.nanmedian(after[reliable], axis=1) > .12 * span[reliable]) & ~poor[reliable]):
        return None
    # A static-camera request alone is not evidence that the scene is
    # stationary. Recheck the background throughout long recordings.
    edges = np.linspace(0, n-1, 1 + (n+299)//300, dtype=int)
    for a, b in zip(edges[:-1], edges[1:]):
        check()
        if stationary(int(a), int((a+b)//2), int(b)) is not True:
            return None
    return (offset - offset[0]).astype(np.float32)
