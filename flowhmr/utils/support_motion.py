"""Recover coherent support motion that a single stationary floor cannot model."""
import numpy as np
from scipy.ndimage import median_filter

from flowhmr.multishot.timeline import intervals


def _levels(sole, torso):
    """Fit two stable heights linked by short monotone ramps, not a flight."""
    smooth = median_filter(sole, size=3, mode='nearest')
    low, high = np.percentile(smooth, [5, 95])
    if not .12 <= high-low <= .48 or np.max(abs(np.diff(smooth))) > .095:
        return None
    runs = []
    for h in (low, high):
        for a, b in intervals(abs(smooth-h) < .016):
            if b-a >= 9:
                runs.append((a, b, np.median(smooth[a:b]), np.median(torso[a:b], axis=0)))
    runs.sort(key=lambda r: r[0])
    if len(runs) not in (2, 3) or runs[0][0] != 0 or runs[-1][1] != len(sole):
        return None
    result = np.full(len(sole), runs[0][2])
    for (_, a, before, body), (b, _, after, next_body) in zip(runs, runs[1:]):
        delta = after-before
        if not 2 <= b-a <= 18 or abs(delta) < .11 or np.max(abs(next_body-body-delta)) > .05:
            return None
        if np.min(np.sign(delta)*np.diff(smooth[a-1:b+1])) < -.008:
            return None
        result[a:b] = np.linspace(before, after, b-a+2)[1:-1]
        result[b:] = after
    if np.max(abs(sole-result)) > .03:
        return None
    return result-result[0]


def _slide(points, joints, distance):
    from flowhmr.multishot.alignment import MH, SM, body_facing_rotation

    root = joints[:, [1, 2]].mean(1)
    if np.linalg.norm(np.ptp(root[:, [0, 2]], axis=0)) > .10:
        return None
    identity = np.broadcast_to(np.eye(4), (7, 4, 4))
    try:
        first, last = (body_facing_rotation(identity, points[sl][:, MH], joints[sl][:, SM])[:, 0]
                       for sl in (slice(0, 7), slice(-7, None)))
    except (ValueError, np.linalg.LinAlgError):
        return None
    if first @ last < .985 or max(abs(first[1]), abs(last[1])) > .15:
        return None
    axis = first + last
    axis[1] = 0.
    axis /= np.linalg.norm(axis)
    delta = (distance - (root[-1]-root[0]) @ axis)*axis
    return np.linspace(np.zeros(3), delta, len(points), dtype=np.float32)


def support_offsets(points, K, boxes, observed, joints, lift, stationary, image_size_hw):
    """Keep planted feet relative to a translating support in a fixed shot.

    Limit this to fully observed, short, single shots. Independent evidence
    from the body, feet, bounding box and scene must agree. Do not replace
    normal walks, free flights, or known camera motion with a rigid shift.
    """
    n = len(points)
    if not 30 <= n <= 300 or not observed.all() or not np.isfinite(boxes).all():
        return None
    body = points[:, [5,6,9,10,13,14,15,16,17,18,19,20]]
    if not np.isfinite(body).all() or (body[:,:,2] <= .05).any() or not np.allclose(K, K[0]):
        return None
    depth = np.median(body[:, :4, 2], axis=1)
    scale = np.median(depth)
    if np.ptp(depth) > .065*scale:
        return None
    normalized = body[:,:,:2]/body[:,:,2:]
    uv = normalized*K[0, [0,1], [0,1]] + K[0, :2, 2]
    if (uv < 0).any() or (uv >= image_size_hw[::-1]).any():
        return None
    x, y = normalized[:,:,0]*scale, -normalized[:,:,1]*scale
    feet = y[:,6:].reshape(n,2,3).min(2)
    sole = feet.min(1)
    bottom = -(boxes[:,3]-K[0,1,2])*scale/K[0,1,1]
    if np.ptp(feet[:,0]-feet[:,1]) > .05 or np.max(abs(sole-bottom)) > .08:
        return None

    if lift.any():
        # Both legs and the upper body have the same velocity even outside
        # flight. A stationary takeoff and landing are handled separately.
        t = np.arange(n, dtype=float)
        speed = np.polyfit(t, np.median(x[:,:6], axis=1), 1)[0]
        distance = speed*(n-1)
        residual = x[:,:6] - (t*speed)[:,None]
        if (not .35 <= abs(distance) <= 3. or abs(speed) > .06
                or np.max(abs(residual-np.median(residual, axis=0))) > .05):
            return None
        if stationary(0, n//2, n-1) is not True:
            return None
        return _slide(points, joints[0:n], distance)

    if np.ptp(x[:,:6].mean(1)) > .10 or np.ptp(depth) > .04*scale:
        return None
    levels = _levels(sole, y[:,:4])
    if levels is None:
        return None
    # Check the raised/lowered interval, even if it falls between the usual
    # start/middle/end background samples.
    extremes = np.flatnonzero(abs(levels) >= .95*np.max(abs(levels)))
    if stationary(0, int(np.median(extremes)), n-1) is not True:
        return None
    ankles = joints[0:n][:, [7,8], 1].min(1)
    if np.ptp(ankles) > .06:
        return None
    delta = np.zeros((n,3), np.float32)
    delta[:,1] = levels
    return delta


def place_support(output, offsets):
    """Apply after foot locking. Support movement does not break contacts."""
    import torch

    trans = output['trans']
    result = dict(output, trans=trans+torch.as_tensor(offsets, device=trans.device, dtype=trans.dtype))
    for key in ('local_joints_positions', 'smooth_root_pos', 'pelvis_world'):
        result.pop(key, None)
    return result
