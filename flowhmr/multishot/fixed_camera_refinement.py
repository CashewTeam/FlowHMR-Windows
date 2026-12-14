"""Try a measured moving-camera path when fixed-camera recovery disagrees with the image."""
from dataclasses import replace

import numpy as np

from .alignment import MH, SM, body_facing_rotation, fit_shot
from .camera import project
from .gravity import MAX_DISPERSION_DEG
from .similarity import transform_camera
from .timeline import intervals

_TORSO = np.isin(SM, [16, 17, 1, 2])


def body_evidence(points, K, eligible, hw):
    """Reuse source pixels even when a camera proposal changes focal length."""
    target, depth = project(np.broadcast_to(np.eye(4), (len(K), 4, 4)), K, points[:, MH])
    visible = ((target >= 0).all(2) & (target < np.asarray(hw)[::-1]).all(2)
               & (depth > .05) & eligible[:, None])
    low = np.where(visible[..., None], target, np.inf).min(1)
    high = np.where(visible[..., None], target, -np.inf).max(1)
    span = np.where(visible.any(1), np.linalg.norm(high-low, axis=1), 0.)
    return target, visible, np.maximum(span, .10 * min(hw))


def _errors(rt, K, joints, target, visible):
    uv, depth = project(rt, K, joints[:, SM])
    return np.where(visible, np.where(depth > .05, np.linalg.norm(uv-target, axis=2), 1e6), np.nan)


def _summary(errors, span, frames):
    pixels = errors[frames]
    normalized = pixels / span[frames, None]
    return dict(median_px=float(np.nanmedian(pixels)), p90_px=float(np.nanpercentile(pixels, 90)),
                median_fraction=float(np.nanmedian(normalized)), p90_fraction=float(np.nanpercentile(normalized, 90)))


def _background_shift(textures, matcher, minimum_shift):
    import cv2
    from .background_camera import _matches

    best = 0.
    for stride in (1, 2):
        for left, right in zip(textures, textures[stride:]):
            if left is None or right is None:
                continue
            indices, other = _matches(left[1], right[1], matcher)
            if len(indices) < 24:
                continue
            x, y = left[0][indices], right[0][other]
            _, support = cv2.findHomography(x, y, cv2.RANSAC, 3.)
            if support is None:
                continue
            use = support.ravel().astype(bool)
            if use.sum() < 24 or np.min(np.ptp(x[use], axis=0) / left[3][::-1]) < .20:
                continue
            best = max(best, float(np.median(np.linalg.norm(y[use]-x[use], axis=1)) / left[-1]))
            if best >= minimum_shift:
                return best
    return best


def _background_validation(textures, sampled, rt, K, matcher):
    """Triangulate static tracks on two images and predict a third, held-out image."""
    from .background_camera import _landmarks, _matches, _project

    calibrated = [None if feature is None else
                  (feature[0], feature[1], np.diag([feature[-1], feature[-1], 1.]) @ k, *feature[3:])
                  for feature, k in zip(textures, K)]
    errors, ranges = [], []
    for start in range(len(calibrated) - 4):
        a, mid, b = start, start+2, start+4
        x, test, y = calibrated[a], calibrated[mid], calibrated[b]
        if x is None or test is None or y is None:
            continue
        world, desc = _landmarks(x, y, rt[a], rt[b], matcher)
        if len(world) < 18:
            continue
        indices, other = _matches(desc, test[1], matcher)
        pred, depth = _project(world[indices], test[2] @ rt[mid, :3])
        error = np.linalg.norm(pred-test[0][other], axis=1) / test[-1]
        good = (depth > .05) & np.isfinite(error)
        if good.sum() >= 12:
            errors.append(error[good])
            if np.percentile(error[good], 75) <= 8.:
                ranges.append([int(sampled[a]), int(sampled[b])])
    if len(errors) < 2:
        return None
    residual = np.concatenate(errors)
    median, p75 = np.percentile(residual, (50, 75))
    if median > 5. or p75 > 12.:
        return None
    return dict(heldout_matches=len(residual), heldout_views=len(errors), verified_step_ranges=ranges,
                median_px=float(median), p75_px=float(p75))


def _verify_steps(rt, K, background):
    from scipy.spatial.transform import Rotation
    from .background_camera import _camera_centers

    travel = np.linalg.norm(np.diff(_camera_centers(rt), axis=0), axis=1)
    turn = Rotation.from_matrix(rt[1:, :3, :3] @ rt[:-1, :3, :3].transpose(0,2,1)).magnitude()
    zoom = abs(np.diff(np.log(K[:, 0, 0])))
    unusual = (travel > .30) | (turn > np.deg2rad(6)) | (zoom > .10)
    # A fast move can be real. Require local held-out background support
    # instead of rejecting a measured dolly just because its speed is high.
    for a,b in background['verified_step_ranges']:
        unusual[a:b] = False
    return not unusual.any()


def _fit_path(rt, K, old_K, joints, points, visible, up, check, hw):
    # Each SAM keypoint was generated with old_K. Re-express its ray using the
    # proposed lens so the target stays on the exact same original pixel.
    rays = np.linalg.solve(K, old_K)
    observed = np.einsum('tij,tkj->tki', rays, points[:, MH])
    training = np.flatnonzero(visible[:, _TORSO].sum(1) >= 3)[::2]
    if len(training) < 8:
        return None
    motion = joints[:, SM]
    facing = body_facing_rotation(rt[training], observed[training], motion[training])
    fit = fit_shot(rt[training], K[training], observed[training], motion[training], up, facing, 1.,
                   image_size_hw=hw, fit_joints=_TORSO, ground_min=0., check=check)
    return transform_camera(rt, fit['world_rotation'], fit['world_scale'], fit['world_translation']), training


def _quality_mask(errors, span, holdout, previous, missing):
    # For a shot with no old fit, only publish coherent intervals that have
    # enough image evidence. A few bad frames cannot authorize a whole motion.
    if previous.any():
        common = holdout & previous
        if common.sum() < 8:
            return None
        before = _summary(missing, span, common)
        after = _summary(errors, span, common)
        if (after['p90_fraction'] >= .8 * before['p90_fraction']
                or after['median_fraction'] > 1.15 * before['median_fraction'] + .008
                or after['p90_fraction'] > .20):
            return None
        return previous.copy(), before, after

    normalized = np.ma.median(np.ma.masked_invalid(errors / span[:, None]), axis=1).filled(np.inf)
    supported = normalized <= .15
    mask = np.zeros(len(previous), dtype=bool)
    for a,b in intervals(supported):
        if b-a >= 15 and np.count_nonzero(holdout[a:b]) >= 7:
            mask[a:b] = True
    if not mask.any():
        return None
    after = _summary(errors, span, mask & holdout)
    if after['p90_fraction'] > .24:
        return None
    return mask, None, after


def refine_fixed_shots(video, camera, report, raw_rt, K, joints, points, boxes, shots,
                       eligible, valid, *, estimate, measure_gravity, check, notify, framing_support=None):
    """Replace a fixed shot only with a track supported by background and body evidence."""
    import cv2
    from .background_camera import _features
    from .background_edges import long_edge, edge_shift

    if boxes is None:
        return camera
    hw = np.asarray(camera.image_size_hw)
    target, visible, span = body_evidence(points, K, eligible, hw)
    original_errors = _errors(camera.RT, camera.K, joints, target, visible)
    detector = cv2.SIFT_create(nfeatures=1000, contrastThreshold=.018)
    matcher = cv2.BFMatcher(cv2.NORM_L2)
    cap = cv2.VideoCapture(str(video))
    candidates = {}
    rejected = {r['shot'] for r in report['shots'] if framing_support is not None
                and 'incompatible_observation_fragments' in r.get('labels', ())}
    displacement_by_run = {}
    edge_by_run = {}
    proposal_rt, proposal_K = raw_rt.copy(), K.copy()
    try:
        for shot in shots:
            check()
            a, b = shot['start'], shot['end']
            sl = slice(a,b)
            seen = visible[sl].sum(1) >= 4
            if (visible[sl][:, _TORSO].sum(1) >= 3).sum() < 16:
                continue
            compared = seen & camera.camera_valid[sl]
            moderate = False
            if compared.sum() >= .9 * seen.sum():
                p90 = _summary(original_errors[sl], span[sl], compared)['p90_fraction']
                if p90 < .08:
                    continue
                moderate = p90 < .12
            # Even a small image shift can corrupt an otherwise good fit.
            # Require independent, frame-by-frame background measurements.
            # Do not start the expensive moving-camera solver on this basis.
            if camera.camera_valid[sl].all() and eligible[sl].all():
                from .pivot_camera import background_shift_path
                try:
                    shifted = background_shift_path(cap, camera.track_start+a, boxes[sl], K[sl], points[sl], check)
                except (ValueError, cv2.error):
                    shifted = None
                if shifted is not None:
                    proposal_rt[sl], candidates[shot['id']] = shifted
                    continue
            if moderate:
                continue
            sampled = np.unique(np.linspace(a,b-1,min(15,b-a)).round().astype(int))
            pictures, edges = [], []
            need_edges = (shot['id'] in rejected and camera.camera_valid[sl].any()
                          and np.count_nonzero(eligible[sl] & ~camera.camera_valid[sl]) >= 14)
            for frame in sampled:
                check()
                cap.set(cv2.CAP_PROP_POS_FRAMES, int(camera.track_start+frame))
                ok, image = cap.read()
                box = boxes[frame]
                pictures.append(_features(image, box, K[frame], detector)
                                if ok and np.isfinite(box).all() else None)
                if need_edges:
                    edges.append(long_edge(image, box, K[frame]) if ok and np.isfinite(box).all() else None)
            threshold = .010 * np.hypot(*hw)
            displacement = _background_shift(pictures, matcher, threshold)
            if displacement < threshold:
                if need_edges:
                    for start, end in intervals(valid[sl]):
                        lo, hi = a+start, a+end
                        shift = edge_shift([e for t,e in zip(sampled, edges) if lo <= t < hi], threshold)
                        if shift >= threshold:
                            edge_by_run[lo, hi] = shift
                if camera.camera_valid[sl].all() and eligible[sl].all():
                    from .pivot_camera import reframed_path
                    try:
                        reframed = reframed_path(cap, camera.track_start+a, K[sl], points[sl], check)
                    except (ValueError, cv2.error):
                        reframed = None
                    if reframed is not None:
                        proposal_rt[sl], candidates[shot['id']] = reframed
                continue
            if shot['id'] in rejected:
                for start, end in intervals(valid[sl]):
                    lo, hi = a+start, a+end
                    local = [picture for t, picture in zip(sampled, pictures) if lo <= t < hi]
                    shift = (displacement if len(local) == len(pictures)
                             else _background_shift(local, matcher, threshold))
                    if shift >= threshold:
                        displacement_by_run[lo, hi] = shift
            notify(f'反求镜头 {shot["id"]+1} 的推拉与转向', 96)
            background = None
            if estimate is not None:
                try:
                    rt, lens = estimate(a,b)
                    background = _background_validation(pictures, sampled-a, rt[sampled-a], lens[sampled-a], matcher)
                except (OSError, RuntimeError, ValueError, np.linalg.LinAlgError, cv2.error) as exc:
                    print(f'  [camera] moving proposal skipped: {type(exc).__name__}: {exc}', flush=True)
            if background is None and camera.camera_valid[sl].all():
                # Panning around one pivot has no stereo baseline. Validate
                # it independently of VGGT and keep the same body error gates.
                from .pivot_camera import pivot_path
                try:
                    pivot = pivot_path(cap, camera.track_start+a, boxes[sl], K[sl], pictures, sampled-a,
                                       detector, matcher, check)
                except (ValueError, np.linalg.LinAlgError, cv2.error):
                    pivot = None
                if pivot is not None:
                    rt, background = pivot
                    lens = K[sl]
            if background is not None:
                proposal_rt[sl], proposal_K[sl] = rt, lens
                candidates[shot['id']] = dict(background, matched_displacement_px=displacement)
    finally:
        cap.release()
    if not candidates and not rejected:
        return camera

    selected = [shot for shot in shots if shot['id'] in candidates]
    gravity = measure_gravity(proposal_rt, proposal_K, selected) if selected else {}
    final_rt, final_K, coverage = camera.RT.copy(), camera.K.copy(), camera.camera_valid.copy()
    accepted = []
    for shot in shots:
        check()
        sid = shot['id']
        if sid not in candidates:
            continue
        row = gravity.get(sid, {})
        up = np.array(row.get('mean_world_up', [0., 0., 0.]))
        if (up.shape != (3,) or not np.isfinite(up).all() or np.linalg.norm(up) < .5
                or row.get('dispersion_max_deg', np.inf) > MAX_DISPERSION_DEG):
            continue
        a, b = shot['start'], shot['end']
        sl = slice(a,b)
        lens, rt = proposal_K[sl], proposal_rt[sl]
        try:
            fitted = _fit_path(rt, lens, K[sl], joints[sl], points[sl], visible[sl], up, check, hw)
        except (ValueError, np.linalg.LinAlgError):
            continue
        if fitted is None:
            continue
        aligned, training = fitted
        if not _verify_steps(aligned, lens, candidates[sid]):
            continue
        error = _errors(aligned, lens, joints[sl], target[sl], visible[sl])
        holdout = visible[sl].sum(1) >= 4
        holdout[training] = False
        decision = _quality_mask(error, span[sl], holdout, coverage[sl], original_errors[sl])
        if decision is None:
            continue
        mask, before, after = decision
        # A single missing detection in an otherwise verified run can follow
        # the measured background path. Keep genuine motion gaps independent.
        for lo,hi in intervals(~mask & ~eligible[sl]):
            if (0 < lo < hi < len(mask) and hi-lo <= 3 and valid[a+lo:a+hi].all()
                    and mask[lo-1] and mask[hi]):
                mask[lo:hi] = True
        final_rt[sl], final_K[sl], coverage[sl] = aligned, lens, mask
        details = dict(shot=sid, source_frames=[a,b], labels=['background_validated_motion_camera'],
                       gravity_source='image', gravity_method=row.get('method'),
                       gravity_dispersion_deg=row['dispersion_max_deg'], holdout_before=before,
                       holdout_after=after, background=candidates[sid],
                       valid_ranges=[[a+lo,a+hi] for lo,hi in intervals(mask)])
        for previous in report['shots']:
            if previous['shot'] == sid and previous.get('gravity_source'):
                previous['superseded'] = True
        report['shots'].append(details)
        accepted.append(details)
    # A failed full similarity can still have sufficient image evidence
    # for a constrained framing curve. Keep any accepted background solve.
    from .consensus_camera import recover_framing
    from .camera_extensions import bracketed_runs, extend_travel
    approved = {row['shot'] for row in accepted}
    for shot in shots:
        sid = shot['id']
        if sid not in rejected:
            continue
        a, b = shot['start'], shot['end']
        for start, stop in intervals(valid[a:b]):
            lo, hi = start+a, stop+a
            sl = slice(lo, hi)
            # A measured shift from another motion interval cannot justify
            # introducing travel on this side of an unobserved gap.
            edge = edge_by_run.get((lo, hi), 0.)
            displacement = displacement_by_run.get((lo, hi), edge)
            try:
                framed = None
                if sid not in approved:
                    framed = recover_framing(K[sl], joints[sl], points[sl], framing_support[sl], hw,
                                              final_rt[sl], coverage[sl], displacement, check,
                                              strict_edges=bool(edge))
                if framed is None and (sid in approved or displacement):
                    framed = extend_travel(final_K[sl], K[sl], joints[sl], points[sl],
                        framing_support[sl], hw, final_rt[sl], coverage[sl], check, measured=sid in approved)
            except (np.linalg.LinAlgError, ValueError, FloatingPointError):
                continue
            if framed is None:
                continue
            mask, path, proof = framed
            if edge:
                proof['background_edge_shift_px'] = edge
            idx = lo + np.flatnonzero(mask)
            final_rt[idx], coverage[idx] = path[mask], True
            details = dict(shot=sid, source_frames=[lo,hi], labels=['framing_validated'],
                           gravity_source='image' if sid in approved else 'body_consensus', **proof,
                           valid_ranges=[[lo+x,lo+y] for x,y in intervals(mask)])
            report['shots'].append(details)
            accepted.append(details)
        if sid not in approved:
            for start, stop in intervals(valid[a:b]):
                lo, hi = start+a, stop+a
                sl = slice(lo,hi)
                try:
                    patches = list(bracketed_runs(final_rt[sl], final_K[sl], joints[sl], target[sl],
                        visible[sl], span[sl], framing_support[sl], coverage[sl], hw, check))
                except (np.linalg.LinAlgError, ValueError, FloatingPointError):
                    continue
                for ids, path, proof in patches:
                    idx = lo+ids
                    final_rt[idx], coverage[idx] = path, True
                    ranges = intervals(np.isin(np.arange(hi-lo), ids))
                    details = dict(shot=sid, source_frames=[int(idx[0]),int(idx[-1])+1],
                        labels=['framing_validated'], method='bracketed_poses',
                        gravity_source='body_consensus', **proof,
                        valid_ranges=[[lo+x,lo+y] for x,y in ranges])
                    report['shots'].append(details)
                    accepted.append(details)
    if not accepted:
        return camera
    method = ('shot_trajectory_with_background_and_body_validation' if approved
              else 'held_out_smooth_translation')
    report['camera_path_refinement'] = dict(method=method,
                                            accepted_shots=sorted({row['shot'] for row in accepted}))
    report['shots'].sort(key=lambda row: row['source_frames'][0])
    return replace(camera, RT=final_rt, K=final_K, camera_valid=coverage)
