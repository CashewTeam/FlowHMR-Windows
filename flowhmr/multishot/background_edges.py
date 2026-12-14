"""Test for camera travel where a large, low-texture surface has few corners."""
import cv2
import numpy as np


def long_edge(image, box, K):
    """Location along the normal of a dominant edge outside the person."""
    from .background_camera import _background_view

    gray, mask, _, scale = _background_view(image, box, K)
    h, w = gray.shape
    if min(h, w) < 100 or mask is None:
        return None
    # Exclude corner titles and letterboxing. Keep polarity: the opposite
    # side of a stripe must not become a match when a person passes it.
    mask[:h//10] = mask[-h//10:] = 0
    mask[:, :w//25] = mask[:, -w//25:] = 0
    gray = cv2.GaussianBlur(gray, (5,5), 1.)
    dx = cv2.Sobel(gray, cv2.CV_32F, 1, 0)
    dy = cv2.Sobel(gray, cv2.CV_32F, 0, 1)
    y, x = np.nonzero((mask != 0) & (dx*dx + dy*dy >= 144))
    if len(x) < 100:
        return None
    angle = np.arctan2(dy[y,x], dx[y,x])
    x, y = x-w/2, y-h/2
    radius = int(np.ceil(np.hypot(w,h)))
    votes, result = 0, None
    bins = np.histogram(angle, bins=36, range=(-np.pi,np.pi))[0]
    for i in np.argsort(bins)[-3:]:
        mid = (i+.5)*np.pi/18 - np.pi
        select = np.cos(angle-mid) > .965
        if select.sum() < 100:
            continue
        u, v = x[select], y[select]
        for theta in mid+np.deg2rad(np.arange(-6, 7, 2)):
            a, b = np.cos(theta), np.sin(theta)
            position = u*a + v*b
            counts = np.bincount(np.rint(position).astype(int) + radius)
            peaks = np.convolve(counts, np.ones(13), mode='same')
            peak = int(peaks.argmax())
            if peaks[peak] < max(.45*max(w,h), votes):
                continue
            distance = peak-radius
            near = abs(position-distance) <= 6.5
            tangent = (v*a-u*b)[near]
            if len(tangent) < 2 or np.ptp(tangent) < .35*max(w,h):
                continue
            # Require distributed support, not two isolated outlying pixels.
            if np.unique(np.floor(tangent/(.05*max(w,h)))).size < 6:
                continue
            votes = peaks[peak]
            result = (theta, distance/scale)
    return result


def edge_shift(samples, minimum):
    """Allow a constrained translation fit only, never infer a 3D path from one line."""
    best = 0.
    for item in samples:
        if item is None:
            continue
        matches = [(i, d) for i, row in enumerate(samples) if row is not None
                   for angle, d in [row] if np.cos(angle-item[0]) > np.cos(np.deg2rad(5))]
        if len(matches) < max(6, .5*len(samples)):
            continue
        ids, pos = np.asarray(matches).T
        steps = np.diff(pos)
        # The same edge must travel in a consistent direction over several
        # samples. A jump between parallel but stationary lines is insufficient.
        for i in range(len(steps)-2):
            if ids[i+3]-ids[i] > 5:
                continue
            delta = steps[i:i+3]
            if (np.max(abs(delta)) < 8*minimum and
                    (np.all(delta > .45*minimum) or np.all(delta < -.45*minimum))):
                best = max(best, float(abs(delta.sum())))
    return best
