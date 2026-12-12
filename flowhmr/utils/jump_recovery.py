"""Conservative recovery of missed vertical motion for fixed 30 fps footage."""
import numpy as np
from scipy.ndimage import median_filter
from scipy.signal import find_peaks

from flowhmr.multishot.timeline import intervals


def fixed_background(video, first, boxes, K, start, peak, end, check, *, allow_plain=False):
    """Require stationary landmarks outside the subject before, during and after flight."""
    import cv2
    from flowhmr.multishot.background_camera import _background_view, _features, _matches

    capture = cv2.VideoCapture(str(video))
    try:
        detector = cv2.SIFT_create(nfeatures=600, contrastThreshold=.018)
        matcher = cv2.BFMatcher(cv2.NORM_L2)
        samples = {start, (start+peak)//2, peak, (peak+end)//2, end}
        plain = []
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
            if allow_plain:
                # An almost uniform background has no usable tracking features.
                # Distinguish it from a failed match, moving scenery or a cut.
                gray, mask, _, _ = _background_view(image, boxes[i], K[i])
                outside = gray[(mask > 0)]
                if len(outside) >= .35 * gray.size and outside.std() <= 2.:
                    plain.append(float(outside.mean()))
                    continue
                if plain:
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
        if plain:
            return 'plain' if len(plain) == len(samples) and np.ptp(plain) <= 2. else False
        return True
    except cv2.error:
        return False
    finally:
        capture.release()


def _flight_supported(clearance, motion, crop_error, arc, height, *, braced=False):
    """Reject steps and check extra cues for low hops or briefly hidden shoes."""
    error = np.percentile(abs(clearance - height*arc), 80)
    if height < .065 or error > max(.025, .14*height):
        return False
    # A person can move up onto a platform and stay there. A long flat top
    # is inconsistent with the rise and descent of a jump of this height.
    if np.count_nonzero(clearance > .9*height) > .55*len(arc):
        return False
    cropped = np.abs(crop_error) > .14
    if not cropped.any() and height >= .10:
        return True

    # At 30 fps, a symmetric flight lasting t seconds rises g*t^2/8.
    # Only use this as a consistency check, never to set the recovered height.
    ballistic = 9.81 / 8 * ((len(arc)-1)/30)**2
    if not .65*ballistic <= height <= 1.45*ballistic:
        return False
    if np.percentile(abs(motion - height*arc[:, None]), 85) > max(.018, .13*height):
        return False
    if cropped.any():
        # The bottom edge can stop at a stationary foreground object. Its
        # separation from the soles then narrows at the top of the jump.
        hidden = crop_error < -.06
        # With a longer occlusion require both a takeoff crouch and landing
        # compression, plus close agreement with the visible upper body.
        extended = hidden[:3].any() or hidden[-3:].any() or crop_error.min() < -.28
        if extended and (not braced or crop_error.min() < -.46 or
                         np.percentile(abs(motion[:, :2]-height*arc[:, None]), 85) > .03):
            return False
        if (height < .14 or crop_error.max() > .14
                or hidden[:2].any() or hidden[-2:].any() or len(intervals(hidden)) != 1
                or not hidden[len(arc)//2] or np.ptp((clearance-crop_error)[hidden]) > .04):
            return False
    return True


def _braced(tracked, soles, metres, start, end, lo, hi):
    """Look for hip compression relative to planted feet on both sides."""
    if start-lo < 6 or hi-end <= 6:
        return False
    for anchor, direction in ((start, -1), (end, 1)):
        ids = anchor + direction*np.arange(7)
        feet = soles[ids]
        hips = (tracked[ids, 1] - feet) * metres
        if np.ptp(feet)*metres > .04 or hips[0] - np.partition(hips[1:], 1)[1] < .035:
            return False
    return True


class JointWindows:
    """Compute only the skeleton blocks touched by a plausible flight."""

    def __init__(self, count, evaluate, block_size=256):
        self.count = count
        self.evaluate = evaluate
        self.block_size = block_size
        self.blocks = {}

    def __getitem__(self, window):
        # Flight and stance windows are short. Keep the same batch boundaries
        # as full-track inference, including a candidate across two batches.
        first = window.start // self.block_size * self.block_size
        parts = []
        for start in range(first, window.stop, self.block_size):
            if start not in self.blocks:
                self.blocks[start] = self.evaluate(slice(start, min(self.count, start+self.block_size)))
            parts.append(self.blocks[start][max(0, window.start-start):window.stop-start])
        return parts[0] if len(parts) == 1 else np.concatenate(parts)


def _runs(usable, shots):
    if not shots:
        yield from intervals(usable)
        return
    for shot in shots:
        start = shot['start']
        for lo, hi in intervals(usable[start:shot['end']]):
            yield start+lo, start+hi


def jump_lift(points, K, boxes, observed, joints, image_size_hw, stationary, *, shots=None, evidence=None):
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
    tracked = np.column_stack((screen[:, :2].mean(1), screen[:, 2:4].mean(1), screen[:, 4:6].min(1)))
    for lo, hi in _runs(usable, shots):
        if hi-lo < 9:
            continue
        scale = np.median(depth[lo:hi, :4]) / np.median(K[lo:hi, 1, 1])
        feet = median_filter(soles[lo:hi], size=3, mode='nearest')
        peaks, spans = find_peaks(feet, prominence=.06/scale, width=3, rel_height=.9, wlen=35)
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
            if np.ptp(z) > .18*np.median(z):
                continue
            t = np.linspace(0., 1., end-start+1)
            arc = 4*t*(1-t)

            def relative(values):
                before = np.median(values[:3], axis=0)
                after = np.median(values[-3:], axis=0)
                return values[2:-2] - (before + t[:, None] * (after-before))

            window = slice(start-2, end+3)
            clearance = relative(soles[window, None])[:, 0] * metres
            motion = relative(tracked[window]) * metres
            middle = (arc >= .75) & observed[sl]
            if middle.sum() < 3 or np.median(motion[middle, 1]) < .05:
                continue
            rise = np.median(clearance[middle]/arc[middle])
            crop_error = (soles[sl] + boxes[sl, 3]) * metres
            braced = (_braced(tracked, soles, metres, start, end, lo, hi)
                      and observed[start-6:start].all() and observed[end+1:end+7].all())
            if not _flight_supported(clearance, motion, crop_error, arc, rise, braced=braced):
                continue

            pose = joints[window]
            generated = np.column_stack((pose[:, [16, 17], 1].mean(1), pose[:, [1, 2], 1].mean(1),
                                         pose[:, [7, 8], 1].min(1)))
            residual = motion - relative(generated)
            missing = np.median(residual[middle]/arc[middle, None], axis=0)
            if not np.isfinite(missing).all() or missing.min() < .045 or np.ptp(missing) > .18:
                continue
            height = min(np.median(missing), rise)
            # A low hop may already have a few centimetres of predicted
            # height. Keep the stricter trajectory checks for these cases.
            if height > .8 or (rise >= .10 and height < .06):
                continue
            background = stationary(start, peak, end)
            if background == 'plain':
                ballistic = 9.81/8*((end-start)/30)**2
                if (not braced or not observed[sl].all() or np.ptp(z) > .08*np.median(z)
                        or not .8*ballistic <= rise <= 1.2*ballistic
                        or np.max(abs(crop_error)) > .08
                        or np.percentile(abs(motion-rise*arc[:, None]), 90) > .035):
                    continue
                if evidence is not None:
                    evidence.setdefault('assumed_static_ranges', []).append([int(start), int(end+1)])
            if background:
                lift[sl] = arc * height
    return lift


def landing_offsets(lift, points, observed, joints):
    """Restore a missing sideways landing only between two stationary stances.

    The movement must already be verified as airborne against a fixed
    background. Do not move planted feet to follow continuous screen drift.
    """
    from flowhmr.multishot.alignment import MH, SM, body_facing_rotation

    result = np.zeros((len(lift), 3), np.float32)
    for a, b in intervals(lift > 0):
        start, end = a-1, b
        if start < 6 or end+6 >= len(lift):
            continue
        block = slice(start-6, end+7)
        if not observed[block].all():
            continue
        scene = points[block][:, MH]
        body = joints[block][:, SM]
        if (not np.isfinite(scene).all() or (scene[:, :, 2] <= .05).any()
                or np.ptp(scene[:, 6:8, 2].mean(1)) > .25):
            continue
        # Shoulders, pelvis and ankles must all translate together in the
        # source, while the generated body remains in place.
        pairs = [0, 1, 6, 7, 10, 11]
        x = scene[:, pairs, 0].reshape(len(scene), 3, 2).mean(2)
        left, right = np.median(x[:7], axis=0), np.median(x[-7:], axis=0)
        shift = right-left
        distance = np.median(shift)
        if (not .18 <= abs(distance) <= 1.2 or np.ptp(shift) > .08
                or np.ptp(x[:7], axis=0).max() > .06 or np.ptp(x[-7:], axis=0).max() > .06
                or np.max(abs(x[6:-6]-np.linspace(left, right, end-start+1))) > .08):
            continue
        root = body[:, 6:8].mean(1)
        if np.linalg.norm(np.ptp(root[:, [0, 2]], axis=0)) > .09:
            continue
        # The camera's right vector need not be the avatar's local X axis.
        identity = np.broadcast_to(np.eye(4), (7, 4, 4))
        try:
            first = body_facing_rotation(identity, scene[:7], body[:7])[:, 0]
            last = body_facing_rotation(identity, scene[-7:], body[-7:])[:, 0]
        except (ValueError, np.linalg.LinAlgError):
            continue
        if first @ last < .985 or max(abs(first[1]), abs(last[1])) > .15:
            continue
        axis = first+last
        axis[1] = 0.
        axis /= np.linalg.norm(axis)
        existing = np.median(root[-7:], axis=0) - np.median(root[:7], axis=0)
        delta = (distance - existing @ axis) * axis
        result[start+1:end+1] = delta / (end-start)
    return np.cumsum(result, axis=0)


def apply_lift(output, lift, travel=None):
    """Move the entire skeleton before foot IK and clear false contacts only in flight."""
    import torch

    result = dict(output)
    trans = output['trans'].clone()
    delta = torch.as_tensor(lift, device=trans.device, dtype=trans.dtype)
    trans[0, :, 1] += delta
    if travel is not None:
        trans[0] += torch.as_tensor(travel, device=trans.device, dtype=trans.dtype)
    result['trans'] = trans
    if 'foot_contacts' in output:
        contacts = output['foot_contacts'].clone()
        contacts[0, delta > 0] = 0
        result['foot_contacts'] = contacts
    for key in ('local_joints_positions', 'smooth_root_pos', 'pelvis_world'):
        result.pop(key, None)
    return result
