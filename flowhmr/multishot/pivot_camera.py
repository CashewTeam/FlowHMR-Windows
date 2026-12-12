"""Recover short camera pans with no triangulable translation."""
import numpy as np

from .background_camera import _background_view, _features, _matches


def _rays(points, K):
    xyz = np.column_stack((points, np.ones(len(points)))) @ np.linalg.inv(K).T
    return xyz / np.linalg.norm(xyz, axis=1, keepdims=True)


def reframed_path(capture, first, K, points, check):
    """Verify a digitally shifted shot from repeated image content at its borders.

    On a plain backdrop, following the silhouette alone can turn a real
    jump into camera motion. Require independent evidence of reflected
    pixels outside the source field, and validate the full overlapping area.
    """
    import cv2

    if not 16 <= len(K) <= 300 or not np.allclose(K, K[0]):
        return None
    depth = np.median(points[:, [5,6,9,10], 2])
    if not np.isfinite(depth) or depth <= .1 or not capture.set(cv2.CAP_PROP_POS_FRAMES, int(first)):
        return None
    shifts, border_errors = [], []
    for i in range(len(K)):
        check()
        ok, image = capture.read()
        if not ok:
            return None
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        scale = min(1., 800/max(gray.shape))
        if scale < 1.:
            gray = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        gray = gray.astype(np.float32)
        h, w = gray.shape
        if i == 0:
            if gray.std() < 4.:
                return None
            anchor = gray
            shifts.append([0., 0.])
            continue
        (dx, dy), response = cv2.phaseCorrelate(anchor, gray)
        if not response > .65 or max(abs(dx)/w, abs(dy)/h) > .25:
            return None
        dx, dy = round(dx), round(dy)
        transform = np.float32([[1,0,dx], [0,1,dy]])
        predicted = cv2.warpAffine(anchor, transform, (w,h), borderMode=cv2.BORDER_REFLECT)
        error = abs(predicted-gray)
        if error.mean() > 2.5 or (error > 18).mean() > .012:
            return None
        shifts.append([dx/scale, dy/scale])
        if max(abs(dx), abs(dy)) < .02*min(w,h):
            continue
        flat = cv2.warpAffine(anchor, transform, (w,h), borderMode=cv2.BORDER_REPLICATE)
        independent = abs(predicted-flat) > 22
        if independent.sum() >= max(96, .0005*w*h):
            border_errors.append(float(error[independent].mean()))
    if len(border_errors) < 4 or max(border_errors) > 12.:
        return None
    # FBX and VMD have a centred lens. Approximate the pixel translation
    # at subject depth, then check it against held-out body landmarks.
    path = np.tile(np.eye(4), (len(K), 1, 1))
    path[:, :2, 3] = np.asarray(shifts) * depth / K[:, [0,1], [0,1]]
    return path, dict(method='verified_digital_reframing', verified_step_ranges=[],
                      verified_border_frames=len(border_errors), max_border_luma_error=max(border_errors),
                      reference_depth_m=float(depth),
                      matched_displacement_px=float(np.linalg.norm(shifts, axis=1).max()))


def _turn(reference, current, matcher):
    """Fit a rotation with alternate landmarks, then check unused background rays."""
    import cv2
    from scipy.spatial.transform import Rotation

    if current is None:
        return None
    a, b = _matches(reference[1], current[1], matcher)
    if len(a) < 36:
        return None
    x, y = reference[0][a], current[0][b]
    plane, support = cv2.findHomography(x[::2], y[::2], cv2.RANSAC, 3.)
    if plane is None or support.sum() < max(14, len(a)*.24):
        return None
    train = np.flatnonzero(support.ravel())*2
    src, dst = _rays(x, reference[2]), _rays(y, current[2])
    rotation = Rotation.align_vectors(dst[train], src[train])[0].as_matrix()
    # Do not count features that disappeared between the two images.
    tracked = cv2.perspectiveTransform(x[1::2, None], plane)[:, 0]
    test = np.linalg.norm(tracked-y[1::2], axis=1) < 3.
    if test.sum() < max(12, .5*len(test)) or np.min(np.ptp(x[1::2][test], axis=0)/reference[3][::-1]) < .20:
        return None
    pred = src[1::2][test] @ rotation.T @ current[2].T
    if (pred[:, 2] <= 0.).any():
        return None
    error = np.linalg.norm(pred[:, :2]/pred[:, 2:] - y[1::2][test], axis=1)/current[-1]
    if np.percentile(error, 75) > min(10., .012*min(current[3])/current[-1]):
        return None
    return rotation, error


def _result(path, errors, method):
    errors = np.concatenate(errors)
    return path, dict(method=method, heldout_matches=len(errors), heldout_views=len(path)-1,
                      median_px=float(np.median(errors)), p75_px=float(np.percentile(errors, 75)),
                      verified_step_ranges=[])


def _tracked_pivot(capture, first, boxes, K, check, *, shift_depth=None):
    """Track sparse or repetitive scenery directly from the first frame.

    Use the last estimate only to initialize the search. Always fit to the
    reference image to avoid integrating frame-to-frame drift. When a
    reference depth is supplied, test a pure image shift instead of a turn.
    """
    import cv2
    from scipy.spatial.transform import Rotation

    if not capture.set(cv2.CAP_PROP_POS_FRAMES, int(first)):
        return None
    path = np.tile(np.eye(4), (len(K), 1, 1))
    errors = []
    settings = dict(winSize=(19, 19), maxLevel=1, flags=cv2.OPTFLOW_USE_INITIAL_FLOW)
    for i in range(len(K)):
        check()
        ok, image = capture.read()
        if not ok:
            return None
        gray, mask, lens, scale = _background_view(image, boxes[i], K[i])
        h, w = gray.shape
        if i == 0:
            anchor = gray
            corners = cv2.goodFeaturesToTrack(gray, 160, .01, 10, mask=mask, blockSize=5)
            if corners is None or len(corners) < 10:
                return None
            source = corners[:, 0].copy()
            if np.min(np.ptp(source, axis=0) / [w, h]) < .35:
                return None
            rays = _rays(source, lens)
            guess = source.copy()
            continue
        dest, forward, cost = cv2.calcOpticalFlowPyrLK(anchor, gray, source, guess, **settings)
        back, reverse, _ = cv2.calcOpticalFlowPyrLK(gray, anchor, dest, source.copy(), **settings)
        good = (forward[:, 0].astype(bool) & reverse[:, 0].astype(bool) & (cost[:, 0] < 9)
                & (np.linalg.norm(source-back, axis=1) < .8)
                & (dest > 9).all(1) & (dest < [w-10, h-10]).all(1))
        ids = np.flatnonzero(good)
        ids = ids[mask[dest[ids, 1].astype(int), dest[ids, 0].astype(int)] > 0]
        if len(ids) < max(10, .45*len(source)):
            return None
        extent = np.ptp(source[ids], axis=0) / [w, h]
        if extent.max() < .45 or extent.min() < .04:
            return None
        order = ids[np.argsort(source[ids, np.argmax(extent)])]
        train, test = order[::2], order[1::2]
        if shift_depth is not None:
            if len(ids) < 24 or extent.min() < .35:
                return None
            shift = np.median(dest[train]-source[train], axis=0)
            guess = source + shift
            residual = np.linalg.norm(guess[test]-dest[test], axis=1)/scale
            if np.percentile(residual, 90) > .9 or np.median(residual) > .45:
                return None
            path[i, :2, 3] = shift * shift_depth / lens[[0,1], [0,1]]
            errors.append(residual)
            continue
        rotation = Rotation.align_vectors(_rays(dest[train], lens), rays[train])[0].as_matrix()
        pred = rays @ rotation.T @ lens.T
        if (pred[:, 2] <= 0.).any():
            return None
        guess = (pred[:, :2]/pred[:, 2:]).astype(np.float32)
        residual = np.linalg.norm(guess[test]-dest[test], axis=1)/scale
        if np.percentile(residual, 75) > 1.5 or np.median(residual) > 1.:
            return None
        path[i, :3, :3] = rotation
        errors.append(residual)
    if shift_depth is None:
        return _result(path, errors, 'fixed_pivot_bidirectional_tracks')
    pixels = path[:, :2, 3] * K[:, [0,1], [0,1]] / shift_depth
    distance = np.linalg.norm(pixels, axis=1)
    if np.count_nonzero(distance > .02*min(h,w)/scale) < 4:
        return None
    path, report = _result(path, errors, 'background_image_shift')
    report.update(reference_depth_m=float(shift_depth), matched_displacement_px=float(distance.max()))
    return path, report


def background_shift_path(capture, first, boxes, K, points, check):
    """Approximate an independently tracked 2D shift at the actor's depth."""
    if not 16 <= len(K) <= 300 or not np.allclose(K, K[0]) or not np.isfinite(boxes).all():
        return None
    depths = np.median(points[:, [5,6,9,10], 2], axis=1)
    depth = np.median(depths)
    if not np.isfinite(depths).all() or depth <= .1 or np.ptp(depths) > .12*depth:
        return None
    return _tracked_pivot(capture, first, boxes, K, check, shift_depth=depth)


def pivot_path(capture, first, boxes, K, pictures, sampled, detector, matcher, check):
    """One pivot throughout the shot. Never extrapolate across a missing view."""
    import cv2

    if len(K) < 2 or not np.allclose(K, K[0]) or not np.isfinite(boxes).all():
        return None
    tracked = _tracked_pivot(capture, first, boxes, K, check)
    if tracked is not None or pictures[0] is None:
        return tracked
    if not all(view is not None for view in pictures):
        return None
    path = np.tile(np.eye(4), (len(K), 1, 1))
    errors = []

    def measure(i, features):
        pair = _turn(pictures[0], features, matcher)
        if pair is None:
            return False
        path[i, :3, :3], residual = pair
        errors.append(residual)
        return True

    # Fail cheaply on parallax, cuts or zoom before decoding the full shot.
    for i, view in zip(sampled[1:], pictures[1:]):
        check()
        if not measure(i, view):
            return None
    if not capture.set(cv2.CAP_PROP_POS_FRAMES, int(first)):
        return None
    known = set(sampled)
    for i in range(len(K)):
        check()
        if not capture.grab():
            return None
        if i not in known:
            ok, frame = capture.retrieve()
            if not ok or not measure(i, _features(frame, boxes[i], K[i], detector)):
                return None
    return _result(path, errors, 'fixed_pivot_held_out_rays')
