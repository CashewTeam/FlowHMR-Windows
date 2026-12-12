"""Conservative recovery of missed vertical motion for fixed 30 fps footage."""
import numpy as np
from scipy.ndimage import median_filter
from scipy.signal import find_peaks

from flowhmr.multishot.timeline import intervals


def fixed_background(video, first, boxes, K, start, peak, end, check):
    """Require stationary landmarks outside the subject before, during and after flight."""
    import cv2
    from flowhmr.multishot.background_camera import _features, _matches

    capture = cv2.VideoCapture(str(video))
    try:
        detector = cv2.SIFT_create(nfeatures=600, contrastThreshold=.018)
        matcher = cv2.BFMatcher(cv2.NORM_L2)
        samples = {start, (start+peak)//2, peak, (peak+end)//2, end}
        if not capture.set(cv2.CAP_PROP_POS_FRAMES, int(first+start)):
            return False
        for i in range(start, end+1):
            check()
            if not capture.grab():
                return False
            if i not in samples:
                continue
            ok, image = capture.retrieve()
            if not ok:
                return False
            feature = _features(image, boxes[i], K[i], detector)
            if feature is None:
                return False
            if i == start:
                anchor = feature
                continue
            a, b = _matches(anchor[1], feature[1], matcher)
            if len(a) < 20:
                return False
            positions = anchor[0][a]
            stable = np.linalg.norm(positions-feature[0][b], axis=1) < 3.
            if (stable.sum() < 20 or stable.mean() < .65
                    or np.min(np.ptp(positions[stable], axis=0) / anchor[3][::-1]) < .2):
                return False
        return True
    except cv2.error:
        return False
    finally:
        capture.release()


def jump_lift(points, K, boxes, observed, joints, image_size_hw, stationary):
    """Return only the vertical displacement missing from the generated pose.

    Fit a flight arc to the common residual of shoulders, hips and the lower
    ankle. Knee flexion alone can lift both feet far above the pelvis trajectory.
    Each arc starts and ends at zero, between two observed ground references.
    """
    lift = np.zeros(len(points), dtype=np.float32)
    # MHR70 in OpenCV coordinates. Use the lowest toe or heel of either foot.
    body = points[:, [5, 6, 9, 10, 13, 14, 15, 16, 17, 18, 19, 20]]
    depth = body[:, :, 2]
    pixels = body[:, :, :2] / np.maximum(depth[:, :, None], .05)
    pixels = pixels * K[:, None, [0, 1], [0, 1]] + K[:, None, :2, 2]
    visible = ((depth > .05) & (pixels >= 0).all(2) & (pixels < image_size_hw[::-1]).all(2))
    usable = visible.all(1) & np.isfinite(boxes).all(1)
    # A rapid change in arm span can drop one or two detector boxes even
    # though SAM still sees the body in each frame. Only bridge such misses
    # if every measured joint stays close to its two observed neighbours.
    for a, b in intervals(~observed):
        if a == 0 or b == len(points) or b-a > 2 or not usable[a-1:b+1].all():
            usable[a:b] = False
            continue
        expected = np.linspace(pixels[a-1], pixels[b], b-a+2)[1:-1]
        error = np.linalg.norm(pixels[a:b]-expected, axis=2)
        if np.max(error * depth[a:b] / K[a:b, 1, 1, None]) > .06:
            usable[a:b] = False
    screen = -pixels[:, :, 1]
    soles = screen[:, 6:].min(1)
    generated = np.column_stack((joints[:, [16, 17], 1].mean(1), joints[:, [1, 2], 1].mean(1),
                                 joints[:, [7, 8], 1].min(1)))
    tracked = np.column_stack((screen[:, :2].mean(1), screen[:, 2:4].mean(1), screen[:, 4:6].min(1)))
    for lo, hi in intervals(usable):
        if hi-lo < 9:
            continue
        scale = np.median(depth[lo:hi, :4]) / np.median(K[lo:hi, 1, 1])
        feet = median_filter(soles[lo:hi], size=3, mode='nearest')
        peaks, spans = find_peaks(feet, prominence=.09/scale, width=3, rel_height=.9, wlen=35)
        for peak, left, right in zip(peaks, spans['left_ips'], spans['right_ips']):
            start, end, peak = lo+int(np.floor(left)), lo+int(np.ceil(right)), lo+int(peak)
            if min(peak-start, end-peak) < 3 or not 7 <= end-start <= 30:
                continue
            if start < lo+2 or end+2 >= hi or lift[start:end].any():
                continue
            sl = slice(start, end+1)
            if (not observed[start-2:start+1].all() or not observed[end:end+3].all()
                    or not observed[peak] or (~observed[sl]).sum() > 2):
                continue
            z = np.median(depth[sl, :4], axis=1)
            metres = np.median(z) / np.median(K[sl, 1, 1])
            # Abrupt changes in subject scale or inconsistent crops are not jumps.
            if (np.ptp(z) > .18*np.median(z)
                    or np.max(np.abs(soles[sl]+boxes[sl, 3])) * metres > .14):
                continue
            t = np.linspace(0., 1., end-start+1)
            arc = 4*t*(1-t)

            def relative(values):
                before = np.median(values[start-2:start+1], axis=0)
                after = np.median(values[end:end+3], axis=0)
                return values[sl] - (before + t[:, None] * (after-before))

            clearance = relative(soles[:, None])[:, 0] * metres
            motion = relative(tracked) * metres
            residual = motion - relative(generated)
            middle = (arc >= .75) & observed[sl]
            if middle.sum() < 3:
                continue
            missing = np.median(residual[middle]/arc[middle, None], axis=0)
            if (np.median(clearance[middle]) < .08 or np.median(motion[middle, 1]) < .06
                    or missing.min() < .045 or np.ptp(missing) > .18):
                continue
            height = min(np.median(missing), np.median(clearance[middle]/arc[middle]))
            if not .065 <= height <= .8:
                continue
            if stationary(start, peak, end):
                lift[sl] = arc * height
    return lift


def apply_lift(output, lift):
    """Move the entire skeleton before foot IK and clear false contacts only in flight."""
    import torch

    result = dict(output)
    trans = output['trans'].clone()
    delta = torch.as_tensor(lift, device=trans.device, dtype=trans.dtype)
    trans[0, :, 1] += delta
    result['trans'] = trans
    if 'foot_contacts' in output:
        contacts = output['foot_contacts'].clone()
        contacts[0, delta > 0] = 0
        result['foot_contacts'] = contacts
    for key in ('local_joints_positions', 'smooth_root_pos', 'pelvis_world'):
        result.pop(key, None)
    return result
