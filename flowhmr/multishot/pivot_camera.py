"""Recover short camera pans with no triangulable translation."""
import numpy as np

from .background_camera import _background_view, _features, _matches


def _rays(points, K):
    xyz = np.column_stack((points, np.ones(len(points)))) @ np.linalg.inv(K).T
    return xyz / np.linalg.norm(xyz, axis=1, keepdims=True)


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


def _tracked_pivot(capture, first, boxes, K, check):
    """Track sparse or repetitive scenery directly from the first frame.

    Use the last estimate only to initialize the search. Always fit to the
    reference image to avoid integrating frame-to-frame drift.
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
    return _result(path, errors, 'fixed_pivot_bidirectional_tracks')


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
