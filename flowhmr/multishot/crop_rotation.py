"""Verify short gaps next to a close-up by directly registering the background."""

from dataclasses import replace

import cv2
import numpy as np
from scipy.spatial.transform import Rotation

from .background_camera import _camera_centers, _features, _matches, _same_shot_step
from .timeline import intervals


def _rays(points, lens):
    rays = np.column_stack([points, np.ones(len(points))]) @ np.linalg.inv(lens).T
    return rays / np.linalg.norm(rays, axis=1, keepdims=True)


def _rotation(u, v):
    left, _, right = np.linalg.svd(v.swapaxes(-1, -2) @ u)
    left[..., :, 2] *= np.linalg.det(left @ right)[..., None]
    return left @ right


def _register(first, second, expected, matcher):
    """Only accept a common optical rotation supported across the background."""
    a, b = _matches(first[1], second[1], matcher)
    reverse_b, reverse_a = _matches(second[1], first[1], matcher)
    reverse = np.full(len(second[1]), -1)
    reverse[reverse_b] = reverse_a
    mutual = reverse[b] == a
    a, b = a[mutual], b[mutual]
    if len(a) < 64:
        return None
    src, dst = first[0][a], second[0][b]
    left = _rays(src, first[2])
    right = _rays(dst, second[2])
    # Split by feature rank before generating hypotheses or selecting inliers.
    train = np.arange(len(a)) % 2 == 0
    samples = np.random.default_rng(0).choice(np.flatnonzero(train), (96, 3))
    candidates = _rotation(left[samples], right[samples])
    predicted = left[train] @ candidates.swapaxes(1, 2)
    radius = 5. * second[4] / second[2][0, 0]
    counts = (np.linalg.norm(predicted - right[train], axis=2) < radius).sum(1)
    rotation = candidates[counts.argmax()]

    def errors(view):
        uv = left @ view.T @ second[2].T
        return np.linalg.norm(uv[:, :2] / np.maximum(uv[:, 2:], 1.e-8) - dst, axis=1) / second[4]

    for limit in (7., 4.):
        fit = train & (errors(rotation) < limit)
        if fit.sum() < 24:
            return None
        rotation = _rotation(left[fit], right[fit])
    deviation = Rotation.from_matrix(expected @ rotation.T).magnitude()
    if deviation > np.deg2rad(1.5):
        return None
    err = errors(rotation)
    held = ~train & (err < 5.)
    if held.sum() < max(24, .45 * (~train).sum()) or np.median(err[held]) > 3.:
        return None
    for pts, shape in ((src, first[3]), (dst, second[3])):
        area = pts[held] / np.asarray(shape[::-1])
        if (np.ptp(area, axis=0).min() < .3 or
                cv2.contourArea(cv2.convexHull(area.astype('f4'))) < .08):
            return None
    return rotation, int(held.sum()), float(np.median(err[held]))


def _edges(camera, report, allowed):
    # A rejected visible pose must never become a background-only success.
    anchors = {}
    for row in report['shots']:
        if 'cropped_body_validated' not in row.get('labels', ()):
            continue
        lo, hi = row['source_frames']
        scale = row.get('scale', 0.)
        if hi-lo >= 6 and 0. < scale < np.inf and camera.camera_valid[lo:hi].all():
            anchors[lo] = anchors[hi-1] = scale
    for start, end in intervals(allowed):
        sides = [i for i in (start-1, end) if i in anchors]
        if len(sides) != 1:
            continue
        anchor = sides[0]
        step = 1 if anchor < start else -1
        for distance in range(1, min(end-start, 6)+1):
            frame = anchor + step * distance
            other = frame + step
            if (camera.shot_ids[frame] != camera.shot_ids[anchor]
                    or 0 <= other < len(allowed) and camera.camera_valid[other]):
                break
            yield anchor, frame, anchors[anchor]


def continue_crop_rotation(video, camera, raw, boxes, valid, support, textured, report, check):
    """Estimate only orientation for short detector losses with negligible translation."""
    if boxes is None or support is None:
        return camera, []
    allowed = ~support & valid & textured & ~camera.camera_valid
    edges = list(_edges(camera, report, allowed))
    if not edges:
        return camera, []
    poses = camera.RT.copy()
    covered = camera.camera_valid.copy()
    matcher = cv2.BFMatcher(cv2.NORM_L2)
    detector = cv2.SIFT_create(nfeatures=1400, contrastThreshold=.018)
    cap = cv2.VideoCapture(str(video))
    result = []
    raw_centers = _camera_centers(raw)

    def sample(index):
        box = boxes[index]
        if (not np.isfinite(box).all() or (box[2:] <= box[:2]).any()
                or not cap.set(cv2.CAP_PROP_POS_FRAMES, int(camera.track_start + index))):
            return None
        ok, image = cap.read()
        if not ok or tuple(image.shape[:2]) != tuple(camera.image_size_hw):
            return None
        return _features(image, box, camera.K[index], detector)

    try:
        for anchor, frame, scale in edges:
            check()
            step = 1 if frame > anchor else -1
            if not covered[frame-step]:
                continue
            distance = np.linalg.norm(raw_centers[frame] - raw_centers[anchor]) * scale
            if not np.isfinite(distance) or distance > .08:
                continue
            # Always measure against the original body-verified frame.
            try:
                if abs(frame-anchor) == 1:
                    reference = sample(anchor)
                target = sample(frame)
                if reference is None or target is None:
                    continue
                expected = raw[frame, :3, :3] @ raw[anchor, :3, :3].T
                if not np.isfinite(expected).all():
                    continue
                match = _register(reference, target, expected, matcher)
            except (cv2.error, np.linalg.LinAlgError):
                continue
            if match is None:
                continue
            rotation, count, error = match
            pose = camera.RT[anchor].copy()
            pose[:3] = rotation @ pose[:3]
            if not _same_shot_step(np.stack([poses[frame-step], pose])):
                continue
            poses[frame] = pose
            covered[frame] = True
            source = int(camera.track_start + frame)
            result.append(dict(method='crop_background_rotation', shot=int(camera.shot_ids[frame]),
                               source_frames=[source, source+1], reference_source_frames=[int(camera.track_start + anchor)],
                               minimum_background_inliers=count, median_reprojection_px=error,
                               raw_travel_m=float(distance), translation_estimated=False))
    finally:
        cap.release()
    return replace(camera, RT=poses, camera_valid=covered), result
