"""Jointly smooth wrist displacement and local arm corrections at fixed bone lengths."""

import numpy as np
from scipy import sparse
from scipy.sparse.linalg import spsolve
from scipy.spatial.transform import Rotation


def _blocks(data):
    index = np.arange(len(data))
    return sparse.bsr_matrix((data, index, np.arange(len(data) + 1)),
                             shape=(3 * len(data), 6 * len(data))).tocsr()


def _fit(local, delta, active, joints, parent, bone, same, acceleration, turn, check):
    """Gauss-Newton fit with six variables per active frame and narrow temporal bands."""
    n = len(delta)
    length = np.maximum(np.linalg.norm(bone, axis=2).sum(1), 1.e-6)
    ids = np.flatnonzero(active)
    local, bone, parent = local[ids], bone[ids], parent[ids]
    relative = joints[ids, :1] - joints[ids][:, [2, 1]]

    def path(x):
        changes = Rotation.from_rotvec(x.reshape(-1, 3)).as_matrix().reshape(-1, 2, 3, 3)
        top = parent @ changes[:, 0] @ local[:, 0]
        lower = top @ changes[:, 1] @ local[:, 1]
        upper_bone = np.einsum('tij,tj->ti', top, bone[:, 0])
        forearm = np.einsum('tij,tj->ti', lower, bone[:, 1])
        return (np.stack([upper_bone + forearm, upper_bone], axis=1) + relative) / length[ids, None, None]

    # Omit unobserved variables entirely. Constraints at either end see zero
    # correction outside a run. Never fit through a cut or across a missing wrist.
    first = sparse.diags([-1., 1.], [0, 1], shape=(n-1, n), format='csr')[same][:, ids]
    within = same[1:] & same[:-1] & active[1:-1]
    second = sparse.diags([1., -2., 1.], [0, 1, 2], shape=(n-2, n), format='csr')[within][:, ids]
    d1 = sparse.kron(first, sparse.eye(6), format='csr')
    d2 = sparse.kron(second, sparse.eye(3), format='csr')
    x = delta[ids].copy()
    anchor = x.ravel()
    goal = path(x)
    speed_weight = np.full(first.shape[0], .015)
    bend_weight = np.full(second.shape[0], .4)
    for iteration in range(6):
        check()
        current = path(x)
        # Perturb the same axis in every independent frame in parallel.
        jac = np.empty((len(ids), 6, 6))
        for axis in range(6):
            shifted = x.copy()
            shifted[:, axis//3, axis%3] += 1.e-5
            jac[:, :, axis] = (path(shifted)-current).reshape(-1, 6) * 1.e5
        wrist, elbow = _blocks(jac[:, :3]), _blocks(jac[:, 3:])
        flat = x.ravel()
        offset = current[:, 0].ravel() - wrist @ flat
        accel = d2 @ wrist
        weighted_speed = d1.T.multiply(np.repeat(speed_weight, 6))
        weighted_bend = accel.T.multiply(np.repeat(bend_weight, 3))
        lhs = (wrist.T @ wrist + .45 * (elbow.T @ elbow) + .01 * sparse.eye(len(flat))
               + weighted_speed @ d1 + weighted_bend @ accel)
        rhs = (wrist.T @ (goal[:, 0].ravel() - offset)
               + .45 * (elbow.T @ ((goal[:, 1] - current[:, 1]).ravel() + elbow @ flat))
               + .01 * anchor - weighted_bend @ (d2 @ offset))
        proposal = spsolve(lhs.tocsc(), rhs, permc_spec='NATURAL')
        if not np.isfinite(proposal).all():
            return None
        x = proposal.reshape(-1, 2, 3)
        speed = np.linalg.norm((d1 @ proposal).reshape(-1, 2, 3), axis=-1).max(axis=1)
        bend = np.linalg.norm(second @ path(x)[:, 0], axis=1)
        # Tighten only where needed. The caller checks actual FK again with
        # hard bounds on angular steps and wrist acceleration.
        speed_weight *= np.clip((speed / (.82 * turn))**3, 1., 15.)
        bend_weight *= np.clip((bend / (.78 * acceleration))**3, 1., 15.)
        if iteration >= 2 and (speed < .96 * turn).all() and (bend < .96 * acceleration).all():
            break
    return x


def fit_curve(local, delta, active, joints, parent, bone, shot_ids, acceleration, turn, check):
    if len(delta) < 3 or active.sum() < 3:
        return None
    result = np.zeros_like(delta)
    same = (shot_ids[:-1] == shot_ids[1:]) & (shot_ids[:-1] >= 0)
    # Bound solver memory even for a continuous take. Include margins, then
    # validate the concatenated trajectory in the same FK pass as short clips.
    for pos in range(0, len(delta), 4096):
        start = max(0, pos-16)
        stop = min(len(delta), pos+4096+16)
        block = slice(start, stop)
        if not active[block].any():
            continue
        fit = _fit(local[block], delta[block], active[block], joints[block], parent[block],
                   bone[block], same[start:stop-1], acceleration, turn, check)
        if fit is None:
            return None
        frames = np.flatnonzero(active[block]) + start
        keep = (frames >= pos) & (frames < pos+4096)
        result[frames[keep]] = fit[keep]
    return result
