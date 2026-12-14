"""Correct the final stitched motion before it is frozen for camera retries."""
import numpy as np
from scipy.ndimage import gaussian_filter1d, maximum_filter1d, median_filter
from scipy.spatial.transform import Rotation

from .alignment import MH, SM
from .arm_curve import fit_curve
from .consensus_camera import _pose_seed
from .fixed_camera_refinement import _TORSO, body_evidence
from .timeline import intervals
from .wrist_alignment import (ARM_BLEND_STEP, ARM_UPDATE_STEP, WRIST_CORRECTION_ACCEL,
                              _swing, motion_skeleton)


def _bounded_curve(local, parent, bone, chain, delta, active, check):
    """Check the resulting FK path, including the zero corrections at gaps."""
    turn = ARM_UPDATE_STEP + ARM_BLEND_STEP
    curve = fit_curve(local, delta, active, chain, parent, bone, np.zeros(len(chain), int),
                      WRIST_CORRECTION_ACCEL, turn, check)
    if curve is None:
        return None
    length = np.linalg.norm(bone, axis=2).sum(1)
    budget = WRIST_CORRECTION_ACCEL*length[1:-1]
    # The observations and motion use different skeletons. Leave some of
    # the inferred pose intact even when both arm directions are visible.
    weight = np.full(len(chain), .70)
    for _ in range(24):
        check()
        change = curve * weight[:,None,None]
        rotations = Rotation.from_rotvec(change.reshape(-1,3)).as_matrix().reshape(local.shape) @ local
        upper = parent @ rotations[:,0]
        elbow = chain[:,0] + (upper @ bone[:,0,:,None])[:,:,0]
        wrist = elbow + (upper @ rotations[:,1] @ bone[:,1,:,None])[:,:,0]
        accel = np.linalg.norm(np.diff(wrist-chain[:,2], n=2, axis=0), axis=1)
        steps = np.linalg.norm(np.diff(change, axis=0), axis=2).max(1)
        spikes = np.flatnonzero(accel > budget+1e-6)
        fast = np.flatnonzero(steps > turn)
        if not len(spikes) and not len(fast):
            return rotations, elbow, wrist
        taper = np.ones(len(chain))
        for offset in range(3):
            np.minimum.at(taper, spikes+offset, .8*budget[spikes]/accel[spikes])
        for offset in range(2):
            np.minimum.at(taper, fast+offset, .8*turn/steps[fast])
        weight *= gaussian_filter1d(taper, 1., mode='nearest')
    return None


def _arm(local, parent, world, chain, observed, active, check):
    # Use bone directions relative to the shoulder. A reframing error must
    # not pull one wrist along with the entire person's screen displacement.
    bones = np.diff(chain, axis=1)
    target = np.diff(observed, axis=1)
    lengths = np.linalg.norm(bones, axis=2)
    measured = np.linalg.norm(target, axis=2)
    active &= ((measured > .5*lengths) & (measured < 1.6*lengths)).all(1)
    # Do not disturb well-aligned arms, or introduce a new handoff at
    # a cut. Only a sustained offset can activate the surrounding curve.
    residual = np.linalg.norm((target-bones).sum(1),axis=1) / np.maximum(lengths.sum(1), .01)
    trend = median_filter(np.where(active, residual, 0.), size=5, mode='constant')
    active &= maximum_filter1d(trend, size=13, mode='constant') > .25
    active[:2] = active[-2:] = False
    # Disable both sides of a handoff when the *difference* from the
    # generated wrist travels more than an arm length in a single frame.
    step = np.linalg.norm(np.diff((target-bones).sum(1), axis=0), axis=1)
    jump = (step > lengths[:-1].sum(1)) & active[:-1] & active[1:]
    active[:-1] &= ~jump
    active[1:] &= ~jump
    for a,b in intervals(active):
        if b-a < 3:
            active[a:b] = False
    if active.sum() < 3:
        return None
    first = _swing(bones[:,0], target[:,0])
    second = _swing((first @ bones[:,1,:,None])[:,:,0], target[:,1])
    upper = first @ world[:,0]
    lower = second @ first @ world[:,1]
    top = parent.transpose(0,2,1) @ upper
    bottom = upper.transpose(0,2,1) @ lower
    relative = np.stack([top,bottom],axis=1) @ local.transpose(0,1,3,2)
    delta = Rotation.from_matrix(relative.reshape(-1,3,3)).as_rotvec().reshape(-1,2,3)
    delta *= np.minimum(1., np.deg2rad(70)/np.maximum(np.linalg.norm(delta,axis=2),.01))[:,:,None]
    delta[~active] = 0.
    # An isolated outward and return jump is usually a hand swap. Give
    # it no pull on the solution and keep the continuity constraints.
    step = np.diff(target.sum(1), axis=0)
    reverse = (np.sum(step[:-1]*step[1:], axis=1) < -.035)
    fast = np.linalg.norm(step, axis=1) > .23
    isolated = reverse & fast[:-1] & fast[1:] & active[:-2] & active[1:-1] & active[2:]
    delta[np.flatnonzero(isolated)+1] = 0.
    rest = np.einsum('tnji,tnj->tni', world, bones)
    solution = _bounded_curve(local, parent, rest, chain, delta, active, check)
    if solution is None:
        return None
    rotations, elbow, wrist = solution
    # Compare in shoulder space after normalizing to the actual limb lengths.
    goal = (target * (lengths/np.maximum(measured, 1e-6))[:,:,None]).cumsum(1)
    before = np.linalg.norm(bones.cumsum(1)-goal, axis=2)
    after = np.linalg.norm(np.stack([elbow,wrist],axis=1)-chain[:,:1]-goal, axis=2)
    if (np.mean(after[active,1]) > .9*np.mean(before[active,1])
            or np.mean(after[active]) >= np.mean(before[active])):
        return None
    return np.flatnonzero(active), rotations[active]


def align_fragment_arms(motion, model_path, points, K, support, valid, shots, hw, check):
    """Fit each motion interval independently, never through a cut or missing action."""
    joints, world, parents = motion_skeleton(motion, model_path)
    poses = motion['poses'].copy()
    usable = support & valid & np.isfinite(points).all((1,2))
    _, visible, span = body_evidence(points, K, usable, hw)
    usable &= (visible[:,_TORSO].sum(1) >= 2) & (span >= .15*min(hw))
    changed = np.zeros((len(poses),2), bool)
    for shot in shots:
        start, stop = shot['start'], shot['end']
        for a,b in intervals(valid[start:stop]):
            check()
            lo, hi = start+a, start+b
            segment = slice(lo,hi)
            train = np.flatnonzero(usable[segment])
            if len(train) < 14:
                continue
            body = joints[segment][:,SM].astype(float)
            observed = np.nan_to_num(points[segment][:,MH].astype(float))
            # Use the non-wrist skeleton to estimate one common coordinate
            # frame. Reject cases dominated by turns of the camera itself.
            try:
                basis = _pose_seed(body[train], observed[train], np.eye(3))
            except (ValueError, np.linalg.LinAlgError):
                continue
            reference = observed @ basis
            torso = body[train][:,_TORSO]
            target = reference[train][:,_TORSO]
            error = (torso-torso.mean(1,keepdims=True)) - (target-target.mean(1,keepdims=True))
            if np.median(np.linalg.norm(error, axis=2)) > .12:
                continue
            for side in range(2):
                indices = [side,side+2,side+4]
                active = usable[segment] & visible[segment][:,indices].all(1)
                bones = [16+side,18+side]
                local = Rotation.from_rotvec(poses[segment][:,bones].reshape(-1,3)).as_matrix()
                # Monocular depth alone is not reliable enough to edit an arm.
                # Require a persistent transverse error in camera coordinates.
                observed_arm = observed[:,indices]
                arm = body[:,indices] @ basis.T
                offset = (observed_arm[:,2]-observed_arm[:,0]) - (arm[:,2]-arm[:,0])
                size = np.linalg.norm(np.diff(arm,axis=1),axis=2).sum(1)
                lateral = np.linalg.norm(offset[:,:2],axis=1)/np.maximum(size, .01)
                peak = median_filter(np.where(active,lateral,0.), size=5, mode='constant')
                active &= maximum_filter1d(peak, size=13, mode='constant') > .18
                result = _arm(local.reshape(-1,2,3,3), world[segment,parents[bones[0]]],
                              world[segment][:,bones], body[:,indices], reference[:,indices], active, check)
                if result is None:
                    continue
                ids, rotations = result
                angles = Rotation.from_matrix(rotations.reshape(-1,3,3)).as_rotvec()
                poses[np.ix_(lo+ids,bones)] = angles.reshape(-1,2,3)
                changed[lo+ids,side] = True
    return poses, changed, joints[:,18:22]
