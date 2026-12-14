"""Independent camera availability and image-gravity diagnostics."""

from .timeline import intervals


def projection_check(camera, source_K, points, joints, eligible):
    """Check the final published path against visible source landmarks."""
    import numpy as np
    from .fixed_camera_refinement import body_evidence, _errors

    target, visible, span = body_evidence(points, source_K, eligible & camera.camera_valid,
                                          camera.image_size_hw)
    seen = visible.sum(1) >= 6
    errors = _errors(camera.RT, camera.K, joints, target, visible)
    median = np.ma.median(np.ma.masked_invalid(errors), axis=1).filled(0.)
    # Don't flag a transient occlusion or a one-frame pose error. Compare
    # against subject size so the same tolerance works in portrait and wide shots.
    poor = seen & (median > .12*span)
    ranges = []
    for a, b in intervals(poor):
        cuts = [a, *(a+1+np.flatnonzero(np.diff(camera.shot_ids[a:b]))).tolist(), b]
        ranges.extend([[lo+camera.track_start, hi+camera.track_start]
                       for lo, hi in zip(cuts, cuts[1:]) if hi-lo >= 6])
    return dict(checked_frames=int(seen.sum()), warning_ranges=ranges,
                interval_convention='half_open_source_frames',
                median_px=float(np.median(median[seen])) if seen.any() else None)


def camera_coverage(camera, report=None):
    total = len(camera.camera_valid)
    count = int(camera.camera_valid.sum())
    extra = {}
    if count < total and report and report.get('visible_ranges') is not None:
        import numpy as np
        motion = np.zeros(total, dtype=bool)
        first = camera.track_start
        for a, b in report['visible_ranges']:
            motion[max(0,a-first):max(0,b-first)] = True
        extra['missing_motion_ranges'] = [[a+first,b+first] for a,b in intervals(~motion)]
        extra['camera_only_gaps'] = [[a+first,b+first] for a,b in intervals(motion & ~camera.camera_valid)]
    return dict(status='complete' if count == total else 'partial' if count else 'unavailable', **extra,
                valid_frames=count, total_frames=total,
                interval_convention='half_open_source_frames',
                missing_source_ranges=[[a+camera.track_start, b+camera.track_start]
                                       for a, b in intervals(~camera.camera_valid)])


def camera_quality(report):
    if report.get('shared_world'):
        return dict(status='not_applicable', degraded=False, reason='shared_world')
    rows = [row for row in report.get('shots', [])
            if row.get('gravity_source') and not row.get('superseded')
            and 'failed' not in row.get('labels', [])]
    fallback = sorted({row['shot'] for row in rows if row['gravity_source'] != 'image'})
    total = len({row['shot'] for row in rows})
    diagnostic = report.get('gravity', {})
    warning = report.get('projection_check', {}).get('warning_ranges', [])
    extra = dict(projection_warning=warning[0]) if warning else {}
    if not total:
        return dict(status='unknown', degraded=True, reason='unverified', fallback_shots=[], total_shots=0, **extra)
    reason = diagnostic.get('reason')
    if fallback and not reason:
        reason = 'unstable' if diagnostic.get('status') in ('measured', 'archived') else 'legacy_fallback'
    return dict(status=('partial' if len(fallback) < total else 'fallback') if fallback else 'image',
                degraded=bool(fallback), reason=reason if fallback else None,
                fallback_shots=fallback, total_shots=total, **extra)


def read_quality(directory):
    from .runtime import load_paired_result
    try:
        _, report = load_paired_result(directory)
        return report['quality']
    except (OSError, ValueError, TypeError, KeyError):
        return dict(status='unknown', degraded=True, reason='unverified', fallback_shots=[], total_shots=0)


def ready_message(quality, coverage=None):
    notes = []
    if coverage and coverage['status'] == 'partial':
        notes.append('部分区间无可用机位')
    if quality['degraded']:
        notes.append('画面重力已降级，地面倾角可能不准确')
    return f'摄像机已就绪（{"。".join(notes)}）' if notes else '摄像机已就绪'
