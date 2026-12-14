"""Recheck short losses against the source before choosing a person."""
from dataclasses import replace

import cv2
import numpy as np

from flowhmr.multishot.shot_detection import ShotDetector


# At 30 fps bound the local search to two thirds of a second.
# This is a search bound only. Unobserved frames never qualify as detections.
MAX_SEARCH = 20


def _near(left, right):
    a, b = left[2:] - left[:2], right[2:] - right[:2]
    delta = (right[:2] + right[2:] - left[:2] - left[2:]) * .5
    return (min(*a, *b) >= 16 and np.all(np.minimum(a, b) >= .56*np.maximum(a, b))
            and np.linalg.norm(delta) <= .24*np.linalg.norm((a+b)*.5))


def _step(previous, current, left, right):
    """Require bidirectional flow on the body interior."""
    a = left[2:] - left[:2]
    b = right[2:] - right[:2]
    delta = (right[:2] + right[2:] - left[:2] - left[2:]) * .5
    mask = np.zeros_like(previous)
    x, y = (left[:2] + a*[.23, .17]).astype(int)
    u, v = (left[:2] + a*[.77, .73]).astype(int)
    mask[max(0,y):v, max(0,x):u] = 255
    p = cv2.goodFeaturesToTrack(previous, 64, .012, 4, mask=mask)
    if p is None or len(p) < 6:
        return False
    settings = dict(flags=cv2.OPTFLOW_USE_INITIAL_FLOW, winSize=(15, 15), maxLevel=2)
    q, forward, err = cv2.calcOpticalFlowPyrLK(previous, current, p, (p+delta).astype('f'), **settings)
    back, reverse, _ = cv2.calcOpticalFlowPyrLK(current, previous, q, (q-delta).astype('f'), **settings)
    kept = ((forward & reverse).ravel().astype(bool) & (err.ravel() < 25)
            & (np.linalg.norm((back-p)[:,0], axis=1) < 1.5)
            & (q[:,0] > right[:2]).all(1) & (q[:,0] < right[2:]).all(1))
    if kept.sum() < 6:
        return False
    # Fast turns can leave few repeatable corners. In that case require
    # consistent intensity structure inside the two normalized body crops.
    if kept.sum() < .25*len(p):
        def patch(gray, box):
            x, y, u, v = np.maximum(0, box).astype(int)
            return cv2.resize(gray[y:v,x:u], (40,64))[8:48, 9:31]
        first, second = patch(previous, left), patch(current, right)
        if (min(first.std(), second.std()) < 9 or abs(first.mean()-second.mean()) > 38
                or cv2.matchTemplate(first, second, cv2.TM_CCOEFF_NORMED)[0,0] < .25):
            return False
    drift = np.median((q-p)[kept,0], axis=0) - delta
    return np.linalg.norm(drift) < .17*np.linalg.norm((a+b)*.5)


def find_bridge(video, start, end, left, right, detector, check):
    """Return measured boxes strictly between two anchors or reject the whole link."""
    if not 1 < end-start <= MAX_SEARCH+1:
        return None
    from .runtime_video_processing import open_video_at_frame
    left, right = np.asarray(left, float), np.asarray(right, float)
    size = np.maximum(left[2:]-left[:2], right[2:]-right[:2])
    if (min(size) < 20 or np.linalg.norm(left[:2]+left[2:]-right[:2]-right[2:]) > 1.6*np.linalg.norm(size)):
        return None
    check()
    try:
        cap = open_video_at_frame(str(video), int(start), check)
    except (ValueError, cv2.error):
        return None
    cuts = ShotDetector()
    found, crops, uncertain = [], [], []
    try:
        for frame in range(start, end+1):
            check()
            ok, image = cap.read()
            if not ok:
                return None
            cuts.observe(image)
            h, w = image.shape[:2]
            if frame == start:
                # Keep one search window and a bounded flow resolution through the gap.
                pad = np.maximum(.45*size, .24*size.max())
                x, y = np.maximum(0, np.minimum(left[:2], right[:2])-pad).astype(int)
                u, v = np.minimum([w,h], np.maximum(left[2:], right[2:])+pad).astype(int)
                if min(u-x, v-y) < 32:
                    return None
                scale = min(1., 480./max(u-x, v-y))
            roi = image[y:v, x:u]
            gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
            if scale < 1.:
                gray = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
            if frame in (start, end):
                box = (left if frame == start else right) - [x,y,x,y]
            else:
                rows = detector.run_human_detection(roi, det_cat_id=0, bbox_thr=.27,
                                                    nms_thr=.3, default_to_full_image=False)
                # Do not select the nearest of competing people.
                if rows is None or len(rows) != 1 or not np.isfinite(rows).all():
                    return None
                box = np.clip(rows[0,:4], 0, [u-x,v-y,u-x,v-y])
                found.append(box + [x,y,x,y])
            x1, y1, x2, y2 = np.clip(box, 0, [u-x,v-y,u-x,v-y]).astype(int)
            if min(x2-x1, y2-y1) < 16:
                return None
            crops.append(cv2.resize(roi[y1:y2,x1:x2], (128,256)))
            if frame != start:
                if not _near(prev_box, box):
                    return None
                # A sharp change of clothing can coexist with strong flow on
                # the static background visible inside a loose detection box.
                colors = [np.median(c[48:176:5,32:96:4], axis=(0,1)) for c in crops[-2:]]
                if (np.linalg.norm(colors[0]-colors[1]) > 95 or
                        not (_step(previous, gray, prev_box*scale, box*scale)
                             or _step(gray, previous, box*scale, prev_box*scale))):
                    uncertain.append(len(crops)-1)
            previous, prev_box = gray, box
        shots, textured = cuts.finish()
        if len(shots) != 1 or not textured.all():
            return None
        if uncertain and not _consistent_appearance(crops, uncertain, check):
            return None
        return np.asarray(found, dtype=np.float32)
    except cv2.error:
        # An optional second look must not invalidate the original tracks.
        return None
    finally:
        cap.release()


def _matching_views(features, split):
    """Require consistent views within each side and between the pooled descriptors."""
    from .track_appearance import BODY_AGREES, BODY_DISAGREES

    left, right = features[:split], features[split:]
    if min(len(left), len(right)) < 3 or not np.isfinite(features).all():
        return False
    cross = left @ right.T
    if np.min(cross) < BODY_DISAGREES or np.median(cross) < .55:
        return False
    descriptors = []
    for part in (left, right):
        mean = part.mean(0)
        mean /= max(np.linalg.norm(mean), 1e-8)
        if np.min(part @ mean) < BODY_AGREES:
            return False
        descriptors.append(mean)
    return bool(descriptors[0] @ descriptors[1] >= BODY_AGREES)


def _consistent_appearance(crops, uncertain, check, *, alternating=False):
    """Use local person re-identification when motion blur defeats optical flow."""
    from .track_appearance import AppearanceExtractor, BODY_AGREES, BODY_DISAGREES

    try:
        model = AppearanceExtractor()
    except (cv2.error, OSError):
        return False
    features = []
    for crop in crops:
        check()
        try:
            feature = model.body(crop)
        except cv2.error:
            return False
        if feature is None or not np.isfinite(feature).all():
            return False
        features.append(feature)
    features = np.stack(features)
    score = features @ features.T
    adjacent = np.diag(score, 1)
    if score[0,-1] < BODY_DISAGREES or np.median(adjacent) < BODY_AGREES:
        return False
    weak = []
    for i in uncertain:
        if score[i-1,i] < BODY_DISAGREES:
            return False
        if np.median(score[max(0,i-2):i,i:i+2]) < .55:
            weak.append(i)
    if not weak:
        return True
    # A turn with skipped frames may have one abrupt pose change. Only the
    # alternating-ID case has independent spatial evidence on both sides.
    if not alternating or len(weak) != 1:
        return False
    return _matching_views(features, weak[0])


def _occluded_identity(video, first, second, check):
    """Verify reacquisition after a brief local loss of visibility, not a scene cut."""
    from .track_appearance import AppearanceExtractor, SAMPLES_PER_SHOT, FACE_DISAGREES
    from .runtime_video_processing import open_video_at_frame

    count = SAMPLES_PER_SHOT
    frames = np.r_[first.frames[-count:], second.frames[:count]]
    boxes = np.vstack((first.bboxes[-count:], second.bboxes[:count]))
    if (frames[count-1]-frames[0] > 2*count or frames[-1]-frames[count] > 2*count
            or not np.isfinite(boxes).all()):
        return False
    if not _near(np.median(boxes[:count], 0), np.median(boxes[count:], 0)):
        return False
    x, y = np.maximum(0, boxes[:, :2].min(0)).astype(int)
    u, v = np.ceil(boxes[:, 2:].max(0)).astype(int)
    if np.min(boxes[:, 2:] - boxes[:, :2]) < 24:
        return False
    samples = dict(zip(frames, boxes))
    views, center, missing = [], [], []
    check()
    try:
        cap = open_video_at_frame(str(video), int(frames[0]), check)
    except (ValueError, cv2.error):
        return False
    try:
        for f in range(frames[0], frames[-1]+1):
            check()
            ok, image = cap.read()
            if not ok or u > image.shape[1] or v > image.shape[0]:
                return False
            # The surroundings must survive the occlusion. A blank full
            # image or a different scene is not evidence of one identity.
            gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
            small = gray[::4, ::4]
            if f == frames[0]:
                outside = np.ones_like(small, bool)
                outside[y//4:(v+3)//4, x//4:(u+3)//4] = False
                if outside.mean() < .25:
                    return False
                reference = small[outside].astype(float)
            elif np.median(np.abs(small[outside]-reference)) > 12:
                return False
            window = image[y:v,x:u]
            if frames[count-1] < f < frames[count]:
                if np.ptp(gray) < 12:
                    return False
                missing.append(gray[y:v,x:u].std())
            elif f in samples:
                a,b,c,d = np.maximum(0, samples[f]).astype(int)
                views.append((cv2.resize(window, (128,256)), cv2.resize(image[b:d,a:c], (128,256))))
                center.append(gray[y:v,x:u].std())
        # A detector failure in a still-visible crowd must not qualify.
        if min(center) < 9 or np.percentile(missing, 75) > .5*np.median(center):
            return False
        try:
            model = AppearanceExtractor()
        except OSError:
            return False
        # Similar clothing cannot override a clear face mismatch.
        faces = [[], []]
        for index, (_, crop) in enumerate(views):
            check()
            face = model.face(crop)
            if face is not None and not np.isfinite(face).all():
                return False
            if face is not None:
                faces[index // count].append(face)
        if faces[0] and faces[1] and np.max(np.stack(faces[0]) @ np.stack(faces[1]).T) < FACE_DISAGREES:
            return False
        # Check both the common region and detector crops: a similar static
        # background by itself must not establish a match.
        for crops in zip(*views):
            features = []
            for crop in crops:
                check()
                vector = model.body(crop)
                if vector is None:
                    return False
                features.append(vector)
            if not _matching_views(np.stack(features), count):
                return False
        return True
    except cv2.error:
        return False
    finally:
        cap.release()


def _alternating_identity(video, first, second, check):
    """Verify a brief A-B-A-B switch without inventing detections in its gaps."""
    from .runtime_video_processing import open_video_at_frame

    # Require real observations of both IDs on opposite sides of the overlap.
    left = np.searchsorted(first.frames, second.frames[0]) - 1
    right = np.searchsorted(second.frames, first.frames[-1], side="right")
    if left < 0 or right >= len(second.frames):
        return False
    start, end = int(first.frames[left]), int(second.frames[right])
    if end-start > MAX_SEARCH:
        return False
    frames = np.r_[first.frames[left:], second.frames[:right+1]]
    order = frames.argsort()
    gaps = np.diff(frames[order])
    if gaps.min() <= 0 or gaps.max() > 3:
        return False  # A true simultaneous detection always vetoes the merge.
    boxes = np.vstack((first.bboxes[left:], second.bboxes[:right+1]))[order]
    sizes = boxes[:, 2:] - boxes[:, :2]
    if not np.isfinite(boxes).all() or sizes.min() < 24:
        return False
    # A fast turn can hide the torso. A partial box must stay inside the body,
    # and neither observation may shrink to a small accessory.
    area = sizes.prod(1)
    overlap = (np.minimum(boxes[1:, 2:], boxes[:-1, 2:]) -
               np.maximum(boxes[1:, :2], boxes[:-1, :2]))
    if (np.any(overlap <= 0) or np.any(overlap.prod(1) < .65*np.minimum(area[1:], area[:-1]))
            or area.min() < .20*area.max()):
        return False

    # Compare the same region in every frame, including those without a box.
    # Using the changing detector crop would compare a leg to a whole person.
    x, y = np.maximum(0, boxes[:, :2].min(0)).astype(int)
    u, v = np.ceil(boxes[:, 2:].max(0)).astype(int)
    if (u-x)*(v-y) > 2*area.max():
        return False
    check()
    try:
        cap = open_video_at_frame(str(video), start, check)
    except (ValueError, cv2.error):
        return False
    crops = []
    try:
        for _ in range(start, end+1):
            check()
            ok, image = cap.read()
            if not ok or u > image.shape[1] or v > image.shape[0]:
                return False
            crop = cv2.resize(image[y:v, x:u], (128, 256))
            if cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY).std() < 9:
                return False
            crops.append(crop)
    except cv2.error:
        return False
    finally:
        cap.release()
    return _consistent_appearance(crops, range(1, len(crops)), check, alternating=True)


def _combine(track, pieces, **fields):
    frames = np.concatenate([f for f, _ in pieces])
    order = frames.argsort()
    boxes = np.concatenate([b for _, b in pieces])[order]
    return replace(track, frames=frames[order], bboxes=boxes, length=len(frames),
                   avg_area=float(np.prod(boxes[:, 2:] - boxes[:, :2], axis=1).mean()), **fields)


def recover_tracks(result, video, detector, check):
    """Rejoin isolated IDs in one shot, keeping only measured boxes."""
    tracks = result.tracks
    if not tracks or not result.shots:
        return
    candidates = []
    for i, t in enumerate(tracks):
        if t.length < 12 or t.sam2_object_ids or t.source_fragments:
            continue
        for k in np.flatnonzero((np.diff(t.frames) >= 3) & (np.diff(t.frames) <= MAX_SEARCH+1)):
            candidates.append((int(t.frames[k]), int(t.frames[k+1]), i, i, k))
    ordered = sorted(range(len(tracks)), key=lambda i: tracks[i].frames[0])
    links, additions = {}, {}
    interrupted = set()
    for i, j in zip(ordered, ordered[1:]):
        a, b = tracks[i], tracks[j]
        if (min(a.length,b.length) < 12 or a.sam2_object_ids or b.sam2_object_ids
                or a.source_fragments or b.source_fragments):
            continue
        start, end = int(a.frames[-1]), int(b.frames[0])
        if 1 < end-start <= MAX_SEARCH+1:
            candidates.append((start,end,i,j,-1))
        elif (len(tracks) == 2 and len(result.shots) == 1 and 0 < start-end < MAX_SEARCH
              and a.observed_frames is None and b.observed_frames is None
              and _alternating_identity(video, a, b, check)):
            links[i] = j
    # Bound extra work even for crowded, noisy clips.
    first, last = result.scanned_range or (0, result.total_frames-1)
    budget = max(32, (last-first+1)//8)
    for start,end,i,j,k in sorted(candidates):
        check()
        if budget < end-start-1:
            continue
        if not any(lo <= start < end < hi for lo,hi in result.shots):
            continue
        if any(idx not in (i,j) and t.frames[0] <= end+2 and t.frames[-1] >= start-2
               for idx,t in enumerate(tracks)):
            continue
        budget -= end-start-1
        boxes = find_bridge(video, start, end, tracks[i].bboxes[k], tracks[j].bboxes[k+1], detector, check)
        if boxes is None:
            if (i != j and len(tracks) == 2 and len(result.shots) == 1 and end-start > 4
                    and tracks[i].observed_frames is None and tracks[j].observed_frames is None
                    and _occluded_identity(video, tracks[i], tracks[j], check)):
                links[i] = j
                interrupted.add(i)
            continue
        additions.setdefault(i, []).append((np.arange(start+1,end), boxes))
        if i != j:
            links[i] = j
    if not additions and not links:
        return
    merged = []
    consumed = set(links.values())
    for i,t in enumerate(tracks):
        if i in consumed:
            continue
        if i not in additions and i not in links:
            merged.append(t)
            continue
        parts, ids = [], []
        keep_fragments = i in interrupted
        while True:
            part = tracks[i]
            if i in additions:
                part = _combine(part, [(part.frames, part.bboxes), *additions[i]])
            parts.append(part)
            ids.extend(part.bytetrack_ids)
            if i not in links:
                break
            i = links[i]
        if len(parts) == 1:
            merged.append(parts[0])
        else:
            merged.append(_combine(t, [(p.frames, p.bboxes) for p in parts],
                                   source_fragments=tuple(parts) if keep_fragments else (),
                                   bytetrack_ids=tuple(dict.fromkeys(ids))))
    result.tracks = merged


def recover_saved_join(video, parts, detector, check):
    """Recheck a previously confirmed selection before its first body pass.

    Do not label interpolated boxes as observed. The caller switches to a
    single motion window only if every source frame has direct evidence.
    """
    boxes = [parts[0][4]]
    for left, right in zip(parts, parts[1:]):
        start, end = left[1], right[0]
        bridge = find_bridge(video, start, end, left[4][-1], right[4][0], detector, check)
        if bridge is None:
            return None
        boxes.extend((bridge, right[4]))
    return np.concatenate(boxes)
