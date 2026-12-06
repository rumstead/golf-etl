import cv2
import numpy as np
import pytest

from golf_etl.ball import RestSpot
from golf_etl.frames import (
    _last_up_crossing,
    after_shot_time,
    club_start,
    pick_positions,
    sharpest,
    swing_timing,
)
from golf_etl.pose import (
    LEFT_HIP,
    LEFT_SHOULDER,
    LEFT_WRIST,
    RIGHT_HIP,
    RIGHT_SHOULDER,
    RIGHT_WRIST,
)
from tests.poses import swing_track


def test_positions_on_a_clean_swing():
    p = pick_positions(swing_track(10.0), 10.0, still_speed=0.15)
    assert p.top_s == pytest.approx(9.6, abs=0.05)
    assert 8.0 <= p.address_s <= 8.85  # still before takeaway at 8.8
    assert p.impact_s == 10.0
    assert p.finish_s == pytest.approx(10.8, abs=0.05)  # hands highest after impact


def test_positions_without_pose_fall_back_to_offsets():
    track = swing_track(10.0, missing=(7.0, 12.0))
    p = pick_positions(track, 10.0, still_speed=0.15)
    assert (p.address_s, p.top_s, p.finish_s) == pytest.approx((8.2, 9.2, track.times[-1]))
    assert p.takeaway_s == pytest.approx(p.top_s - 0.33)
    assert p.halfway_s == pytest.approx(max(8.2 + 2 / 3, p.takeaway_s))
    assert not p.top_in_frame


def test_takeaway_is_when_the_hands_reach_the_hips():
    p = pick_positions(swing_track(10.0), 10.0, still_speed=0.15, takeaway_belt_fraction=0.0)
    assert p.takeaway_s == pytest.approx(8.9, abs=1 / 60)  # the hips 0.1s after the takeaway start


def test_takeaway_falls_back_to_a_fixed_time_before_the_top_without_hips():
    track = swing_track(10.0)
    track.landmarks[:, [LEFT_HIP, RIGHT_HIP]] = np.nan
    p = pick_positions(track, 10.0, still_speed=0.15)
    assert p.takeaway_s == pytest.approx(p.top_s - 0.33)
    p = pick_positions(track, 10.0, still_speed=0.15, takeaway_before_top_s=0.5)
    assert p.takeaway_s == pytest.approx(p.top_s - 0.5)


def test_takeaway_falls_back_when_the_hands_never_reach_the_hip_line():
    track = swing_track(10.0)
    track.landmarks[:, [LEFT_HIP, RIGHT_HIP], 1] = 0.1  # hips above the hands all swing long
    p = pick_positions(track, 10.0, still_speed=0.15, takeaway_belt_fraction=0.0)
    assert p.takeaway_s == pytest.approx(p.top_s - 0.33)


def test_takeaway_is_never_before_the_takeaway_start():
    p = pick_positions(swing_track(10.0), 10.0, still_speed=0.15)
    assert p.takeaway_s >= p.takeaway_start_s
    track = swing_track(10.0)
    track.landmarks[:, [LEFT_HIP, RIGHT_HIP]] = np.nan
    p = pick_positions(track, 10.0, still_speed=0.15, takeaway_before_top_s=2.0)
    assert p.takeaway_s == p.takeaway_start_s


def _hands_at_hip_height_with_jitter():
    track = swing_track(10.0)
    track.landmarks[:, [LEFT_HIP, RIGHT_HIP], 1] = 0.6  # legs 0.3 long, hands level with hips
    address = track.times - 10.0 <= -1.2
    jitter = np.where(np.arange(address.sum()) % 2 == 0, 0.008, -0.008)
    track.landmarks[address, LEFT_WRIST, 1] += jitter
    track.landmarks[address, RIGHT_WRIST, 1] += jitter
    return track


def test_takeaway_for_hands_addressing_at_hip_height_is_where_they_rise_above_the_hip_line():
    p = pick_positions(
        _hands_at_hip_height_with_jitter(), 10.0, still_speed=0.15, takeaway_belt_fraction=0.0
    )
    assert p.takeaway_start_s == pytest.approx(8.8, abs=0.05)
    # the line sits 0.1 leg lengths (0.03) above address; the hands rise 0.5 a second going back
    assert p.takeaway_s == pytest.approx(8.86, abs=0.05)
    assert p.takeaway_s >= p.takeaway_start_s


def test_takeaway_is_when_the_hands_reach_the_belt():
    p = pick_positions(swing_track(10.0), 10.0, still_speed=0.15, takeaway_belt_fraction=0.25)
    assert p.takeaway_s == pytest.approx(9.025, abs=1 / 60)
    assert p.hip_line_s == pytest.approx(8.9, abs=1 / 60)


def test_takeaway_start_does_not_move_with_the_belt_line():
    hips = pick_positions(swing_track(10.0), 10.0, still_speed=0.15, takeaway_belt_fraction=0.0)
    belt = pick_positions(swing_track(10.0), 10.0, still_speed=0.15, takeaway_belt_fraction=0.25)
    assert belt.takeaway_start_s == hips.takeaway_start_s


def test_takeaway_ignores_a_bump_above_the_belt_after_address():
    track = swing_track(10.0)
    rel = track.times - 10.0
    bump = (rel > -1.15) & (rel < -1.10)  # just after address, above the belt and back
    track.landmarks[bump, LEFT_WRIST, 1] = 0.45
    track.landmarks[bump, RIGHT_WRIST, 1] = 0.45
    p = pick_positions(track, 10.0, still_speed=0.15, takeaway_belt_fraction=0.25)
    assert p.takeaway_s == pytest.approx(9.025, abs=1 / 60)


def test_takeaway_is_the_hip_crossing_without_shoulders():
    track = swing_track(10.0)
    track.landmarks[:, [LEFT_SHOULDER, RIGHT_SHOULDER]] = np.nan
    p = pick_positions(track, 10.0, still_speed=0.15, takeaway_belt_fraction=0.25)
    assert p.takeaway_s == pytest.approx(8.9, abs=1 / 60)


def test_takeaway_is_the_hip_crossing_when_the_belt_is_never_reached():
    track = swing_track(10.0)
    track.landmarks[:, [LEFT_SHOULDER, RIGHT_SHOULDER], 1] = 0.1  # belt line at 0.1, above the top
    p = pick_positions(track, 10.0, still_speed=0.15, takeaway_belt_fraction=1.0)
    assert p.takeaway_s == pytest.approx(8.9, abs=1 / 60)


def test_last_up_crossing_takes_the_final_crossing():
    t = np.arange(7.0)
    below = np.array([1.0, -1.0, 1.0, np.nan, 1.0, -1.0, -1.0])
    assert _last_up_crossing(t, below, 0.0, 6.0) == 5.0
    assert _last_up_crossing(t, np.ones(7), 0.0, 6.0) is None


def test_halfway_back_is_when_the_hands_reach_the_shoulders():
    p = pick_positions(swing_track(10.0), 10.0, still_speed=0.15)
    assert p.halfway_s == pytest.approx(9.4, abs=1 / 60)


def test_positions_without_hips_or_shoulders_space_the_backswing_in_time():
    track = swing_track(10.0)
    track.landmarks[:, [LEFT_HIP, RIGHT_HIP, LEFT_SHOULDER, RIGHT_SHOULDER]] = np.nan
    p = pick_positions(track, 10.0, still_speed=0.15)
    back = p.top_s - p.address_s
    assert p.takeaway_s == pytest.approx(p.top_s - 0.33)
    assert p.halfway_s == pytest.approx(p.address_s + 2 * back / 3)


def test_transition_and_follow_through_sit_at_fixed_offsets_from_impact():
    p = pick_positions(
        swing_track(10.0), 10.0, still_speed=0.15, transition_s=0.1, follow_through_s=0.15
    )
    assert p.transition_s == pytest.approx(9.9)
    assert p.follow_through_s == pytest.approx(10.15)


def test_offsets_never_cross_the_top_or_the_finish():
    p = pick_positions(
        swing_track(10.0), 10.0, still_speed=0.15, transition_s=1.0, follow_through_s=5.0
    )
    assert p.transition_s == p.top_s
    assert p.follow_through_s == p.finish_s


def test_takeaway_start_is_where_the_hands_start_rising():
    p = pick_positions(swing_track(10.0), 10.0, still_speed=0.15)
    assert p.takeaway_start_s == pytest.approx(8.8, abs=0.05)


def test_takeaway_start_ignores_jitter_at_address():
    # pose jitter on a close camera leaves no still stretch to end the address on
    track = swing_track(10.0)
    address = track.times - 10.0 <= -1.2
    jitter = np.where(np.arange(address.sum()) % 2 == 0, 0.008, -0.008)
    track.landmarks[address, LEFT_WRIST, 1] += jitter
    track.landmarks[address, RIGHT_WRIST, 1] += jitter
    p = pick_positions(track, 10.0, still_speed=0.15)
    assert p.takeaway_start_s == pytest.approx(8.8, abs=0.05)


def test_top_is_flagged_when_the_hands_leave_the_frame():
    track = swing_track(10.0)
    rel = track.times - 10.0
    out = (rel > -0.6) & (rel < -0.2)  # the hands go above the frame through the top
    track.landmarks[out, LEFT_WRIST, 2] = 0.2
    track.landmarks[out, RIGHT_WRIST, 2] = 0.3
    assert not pick_positions(track, 10.0, still_speed=0.15).top_in_frame
    assert pick_positions(swing_track(10.0), 10.0, still_speed=0.15).top_in_frame


def test_timing_counts_clip_frames_from_the_clip_start():
    p = pick_positions(swing_track(10.0), 10.0, still_speed=0.15)
    t = swing_timing(p, clip_start_s=7.5, fps=120.0)
    assert t.takeaway_start_frame == round((p.takeaway_start_s - 7.5) * 120)
    assert t.top_frame == round((p.top_s - 7.5) * 120)
    assert t.impact_frame == 300
    assert t.backswing_s == pytest.approx(p.top_s - p.takeaway_start_s)
    assert t.downswing_s == pytest.approx(10.0 - p.top_s)
    assert t.tempo == pytest.approx(t.backswing_s / t.downswing_s)
    assert t.top_in_frame


def test_order_is_address_top_impact_finish():
    p = pick_positions(swing_track(10.0), 10.0, still_speed=0.15)
    assert p.address_s < p.top_s < p.impact_s < p.finish_s


def test_sharpest_prefers_the_unblurred_frame():
    rng = np.random.default_rng(0)
    crisp = (rng.random((120, 160, 3)) * 255).astype(np.uint8)
    blurred = cv2.GaussianBlur(crisp, (9, 9), 4)
    t, img = sharpest([(1.0, blurred), (1.1, crisp), (1.2, blurred)])
    assert t == 1.1 and img is crisp


def test_sequence_has_eight_positions_in_time_order():
    p = pick_positions(swing_track(10.0), 10.0, still_speed=0.15)
    seq = p.sequence()
    assert [name for name, _ in seq] == [
        "address",
        "takeaway",
        "halfway back",
        "top",
        "transition",
        "impact",
        "follow-through",
        "finish",
    ]
    times = [t for _, t in seq]
    assert times == sorted(times)
    assert dict(seq)["takeaway"] == p.takeaway_s
    assert dict(seq)["transition"] == p.transition_s


def test_after_shot_time_defaults_to_the_delay():
    assert after_shot_time(10.0, 8.0, duration_s=600.0) == pytest.approx(18.0)


def test_after_shot_time_stops_before_the_next_swing_starts():
    # next impact at 20s; its clip window starts 2.5s earlier
    assert after_shot_time(10.0, 8.0, 600.0, next_impact_s=20.0, pre_impact_s=2.5) == 17.5


def test_after_shot_time_stays_inside_the_video():
    assert after_shot_time(10.0, 8.0, duration_s=12.0) == pytest.approx(11.95)


def test_after_shot_time_is_never_before_impact():
    assert after_shot_time(10.0, 8.0, duration_s=10.02) == 10.0


REST = RestSpot(0.6, 0.8, 0.02, "white", 200.0, 80.0, face_on=False)


def _club_frames(leaves_s: float | None, fps: float = 120.0, waggle_s: float | None = None):
    """A 480x270 mat with the ball on REST and a clubhead beside it until leaves_s, when it
    slides away over 0.1s. A waggle lifts the club off the ball for 0.3s from waggle_s."""
    rng = np.random.default_rng(0)
    for t in np.arange(8.0, 9.2, 1 / fps):
        img = np.full((270, 480, 3), 70, np.uint8)
        img = np.clip(img + rng.integers(-3, 4, img.shape), 0, 255).astype(np.uint8)
        cv2.circle(img, (288, 216), 5, (255, 255, 255), -1)
        away = 0.0 if leaves_s is None else float(np.clip((t - leaves_s) / 0.1, 0, 1))
        if waggle_s is not None and waggle_s <= t < waggle_s + 0.3:
            away = 1.0
        x = round(270 - 60 * away)
        cv2.rectangle(img, (x - 12, 208), (x + 4, 222), (200, 200, 200), -1)
        yield float(t), img


def test_club_start_is_when_the_club_leaves_the_ball():
    start = club_start(_club_frames(8.7), REST, address_s=8.75, before_s=9.1)
    assert start == pytest.approx(8.7, abs=2 / 120)


def test_club_start_is_none_when_the_club_never_leaves():
    assert club_start(_club_frames(None), REST, address_s=8.75, before_s=9.1) is None


def test_club_start_is_none_when_the_club_is_not_still_at_address():
    frames = _club_frames(8.7, waggle_s=8.2)
    assert club_start(frames, REST, address_s=8.75, before_s=9.1) is None


def test_club_start_is_none_far_from_address():
    assert club_start(_club_frames(8.7), REST, address_s=9.05, before_s=9.1) is None


def test_club_start_is_none_without_frames_at_address():
    late = [f for f in _club_frames(8.7) if f[0] > 8.65]
    assert club_start(late, REST, address_s=8.75, before_s=9.1) is None
