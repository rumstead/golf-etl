"""Key swing positions from the pose track, and picking the sharpest nearby frame."""

from collections.abc import Iterable
from dataclasses import dataclass

import cv2
import numpy as np

from golf_etl.ball import RestSpot
from golf_etl.pose import LEFT_WRIST, RIGHT_WRIST, PoseTrack

STILL_MIN_S = 0.2
FINISH_AFTER_S = 0.3
RISE_LOOKBACK_S = 1.0  # the takeaway start is looked for this far before the hands reach the hips
RISE_EPS_LEGS = 0.05  # how far the hands rise before the takeaway counts as started
TAKEAWAY_RISE_LEGS = 0.1  # the hip line counts once the hands are this far above address too
BELT_FRACTION = 0.15  # the belt sits this share of the way from the hips up to the shoulders
ADDRESS_LEVEL_S = 0.2  # the address hand height is the median over this long before address
TOP_VISIBLE_MIN = 0.5  # wrist visibility below this around the top: the hands were not seen
CLUB_PATCH = (8.0, 6.0, 4.0)  # ball radii either side of the ball, above it, and below it
CLUB_ADDRESS_S = (0.6, 0.15)  # the club sits at the ball from this long to this long before address
CLUB_LEFT = 0.2  # share of the patch's change from address that counts as the club leaving
CLUB_MIN_CHANGE = 3.0  # the club leaving changes the patch this many times its change at address
CLUB_NEAR_ADDRESS_S = 0.3  # the club leaves the ball within this long of address


@dataclass(frozen=True)
class Positions:
    address_s: float  # end of the still stretch at address
    takeaway_start_s: float  # the club leaves the ball, or the hands start rising from address
    takeaway_s: float  # the hands reach the belt line going back
    halfway_s: float  # hands up to the shoulders going back
    top_s: float
    transition_s: float  # a fixed time before impact
    impact_s: float
    follow_through_s: float  # a fixed time after impact
    finish_s: float
    top_in_frame: bool = True  # False when the hands are not seen around the top
    start_from_club: bool = False  # the takeaway start is the club leaving the ball
    still_from_s: float | None = None  # start of the still stretch address ends; None without one
    hip_line_s: float | None = None  # the hands reach the hip line; the start detectors stop here

    def sequence(self) -> list[tuple[str, float]]:
        """Eight positions for the sequence sheet."""
        return [
            ("address", self.address_s),
            ("takeaway", self.takeaway_s),
            ("halfway back", self.halfway_s),
            ("top", self.top_s),
            ("transition", self.transition_s),
            ("impact", self.impact_s),
            ("follow-through", self.follow_through_s),
            ("finish", self.finish_s),
        ]


@dataclass(frozen=True)
class Timing:
    """When the takeaway starts, the top, and impact, in video seconds and clip.mp4 frames."""

    takeaway_start_s: float
    top_s: float
    impact_s: float
    takeaway_start_frame: int
    top_frame: int
    impact_frame: int
    top_in_frame: bool = True  # without it the top, and every duration using it, is a guess
    # False when the takeaway start is the hands rising, which trails the club down the line
    start_from_club: bool = False

    @property
    def backswing_s(self) -> float:
        return self.top_s - self.takeaway_start_s

    @property
    def downswing_s(self) -> float:
        return self.impact_s - self.top_s

    @property
    def tempo(self) -> float:
        """Backswing time over downswing time."""
        return self.backswing_s / self.downswing_s if self.downswing_s > 0 else float("nan")


def pick_positions(
    track: PoseTrack,
    impact_s: float,
    still_speed: float,
    transition_s: float = 0.1,
    follow_through_s: float = 0.15,
    takeaway_before_top_s: float = 0.33,
    takeaway_belt_fraction: float = BELT_FRACTION,
) -> Positions:
    """Takeaway is the last time before the top that the hands rise through the belt line,
    takeaway_belt_fraction of the way from the hips up to the shoulders (raised
    TAKEAWAY_RISE_LEGS above the address hand height, so hands that address at the line still
    get a takeaway off address). Without shoulders in the pose, or when the hands never reach
    the belt, it is the hip line crossing, found the same way but first rather than last.
    Without hips, or when the hands never reach the hip line either, it is
    takeaway_before_top_s before the top. It is never before the takeaway start, which is
    found looking back from the hip line crossing to where the hands left their address
    height, and is address when there is no such moment. Halfway back is when the hands reach
    the shoulders, or without shoulders two thirds of the time from address to top.
    Transition and follow-through sit transition_s before and follow_through_s after impact,
    kept between the top and finish."""
    times = track.times
    speed = track.hand_speed()
    height = track.hand_height()
    start, end = float(times[0]), float(times[-1])

    before = (times < impact_s) & (times >= impact_s - 2.0) & ~np.isnan(height)
    if before.any():
        top_s = float(times[before][int(np.argmax(height[before]))])
    else:
        top_s = max(start, impact_s - 0.8)

    still = _last_still_before(times, speed, top_s, still_speed)
    still_from_s, address_s = still if still else (None, max(start, top_s - 1.0))

    after = (times >= impact_s + FINISH_AFTER_S) & ~np.isnan(height)
    finish_s = float(times[after][int(np.argmax(height[after]))]) if after.any() else end

    back = top_s - address_s
    below_hips = track.hands_below_hips()
    line = _takeaway_line(times, below_hips, address_s, TAKEAWAY_RISE_LEGS * track.leg_length())
    at_hips = _first_above(times, below_hips - line, address_s, top_s)
    rise = None
    if at_hips is not None:
        rise = _rise_start(times, below_hips, RISE_EPS_LEGS * track.leg_length(), at_hips)
    takeaway_start_s = address_s if rise is None else rise
    fallback = top_s - takeaway_before_top_s
    hip_line_s = max(fallback if at_hips is None else at_hips, takeaway_start_s)
    below_belt = track.hands_below_belt(takeaway_belt_fraction)
    belt = _takeaway_line(times, below_belt, address_s, TAKEAWAY_RISE_LEGS * track.leg_length())
    at_belt = _last_up_crossing(times, below_belt - belt, address_s, top_s)
    takeaway_s = hip_line_s if at_belt is None else max(at_belt, hip_line_s)
    halfway = _first_above(times, track.hands_below_shoulders(), takeaway_s, top_s)
    halfway_s = max(address_s + 2 * back / 3 if halfway is None else halfway, takeaway_s)
    near_top = (times >= top_s - 0.1) & (times <= min(top_s + 0.3, impact_s - 0.1))
    visible = track.landmarks[near_top][:, [LEFT_WRIST, RIGHT_WRIST], 2].mean(axis=1)
    top_in_frame = not bool(np.any(np.nan_to_num(visible) < TOP_VISIBLE_MIN))
    return Positions(
        address_s,
        takeaway_start_s,
        takeaway_s,
        halfway_s,
        top_s,
        min(max(impact_s - transition_s, top_s), impact_s),
        impact_s,
        max(min(impact_s + follow_through_s, finish_s), impact_s),
        finish_s,
        top_in_frame,
        still_from_s=still_from_s,
        hip_line_s=hip_line_s,
    )


def swing_timing(p: Positions, clip_start_s: float, fps: float) -> Timing:
    """Timing of a swing whose clip.mp4 starts at clip_start_s of the video, at fps."""

    def frame(t: float) -> int:
        return round((t - clip_start_s) * fps)

    return Timing(
        p.takeaway_start_s,
        p.top_s,
        p.impact_s,
        frame(p.takeaway_start_s),
        frame(p.top_s),
        frame(p.impact_s),
        p.top_in_frame,
        p.start_from_club,
    )


def club_start(
    frames: Iterable[tuple[float, np.ndarray]], rest: RestSpot, address_s: float, before_s: float
) -> float | None:
    """When the club leaves the ball: the last frame before the patch around the ball's rest
    spot has changed CLUB_LEFT of the way from how it looks at address to its biggest change
    by before_s, a time the club is known to be gone. The hands barely move in the picture
    for the first part of a takeaway seen down the line, and the clubhead does.

    None when the patch at address is not still enough to compare against (a waggle, or the
    club set down late), or when the change is not within CLUB_NEAR_ADDRESS_S of address."""
    times, patches = [], []
    for t, rgb in frames:
        h, w = rgb.shape[:2]
        r = rest.radius * h
        x0, x1 = round(rest.x * w - CLUB_PATCH[0] * r), round(rest.x * w + CLUB_PATCH[0] * r)
        y0, y1 = round(rest.y * h - CLUB_PATCH[1] * r), round(rest.y * h + CLUB_PATCH[2] * r)
        patch = rgb[max(0, y0) : y1, max(0, x0) : x1]
        times.append(t)
        patches.append(cv2.cvtColor(patch, cv2.COLOR_RGB2GRAY).astype(np.float32))
    ts = np.asarray(times)
    at_address = (ts >= address_s - CLUB_ADDRESS_S[0]) & (ts <= address_s - CLUB_ADDRESS_S[1])
    after = (ts > address_s - CLUB_ADDRESS_S[1]) & (ts <= before_s)
    if at_address.sum() < 3 or not after.any() or not patches[0].size:
        return None
    stack = np.stack(patches)
    change = np.abs(stack - np.median(stack[at_address], axis=0)).mean(axis=(1, 2))
    still = float(np.median(change[at_address]))
    peak = int(np.flatnonzero(after)[np.argmax(change[after])])
    if change[peak] < CLUB_MIN_CHANGE * max(still, 1e-3):
        return None
    left = still + CLUB_LEFT * (change[peak] - still)
    if np.percentile(change[at_address], 90) > left:
        return None
    at_ball = np.flatnonzero(change[:peak] <= left)
    if not at_ball.size or abs(ts[at_ball[-1]] - address_s) > CLUB_NEAR_ADDRESS_S:
        return None
    return float(ts[at_ball[-1]])


def _rise_start(
    times: np.ndarray, below_hips: np.ndarray, eps: float, takeaway_s: float
) -> float | None:
    """Last time before the hands reach the hips that they were still within eps of their
    lowest point at address, on lightly smoothed heights so pose jitter at address does not
    count as the takeaway. None without a pose to measure it on."""
    smooth = np.convolve(np.pad(below_hips, 2, mode="edge"), np.ones(5) / 5, mode="valid")
    window = (times >= takeaway_s - RISE_LOOKBACK_S) & (times <= takeaway_s) & ~np.isnan(smooth)
    if not window.any() or not eps > 0:
        return None
    low = float(np.max(smooth[window]))
    return float(times[window & (smooth >= low - eps)][-1])


def _takeaway_line(
    times: np.ndarray, below_hips: np.ndarray, address_s: float, rise: float
) -> float:
    """How far below the hips the hands are at the takeaway position: the hip line, or rise
    above the hands at address when that is higher. 0 without a pose at address to measure."""
    at_address = (times >= address_s - ADDRESS_LEVEL_S) & (times <= address_s)
    level = below_hips[at_address & ~np.isnan(below_hips)]
    if not level.size or not rise > 0:
        return 0.0
    return min(0.0, float(np.median(level)) - rise)


def _last_up_crossing(
    times: np.ndarray, below: np.ndarray, after_s: float, before_s: float
) -> float | None:
    """Last time in [after_s, before_s] the hands rise to a body line from below it, given how
    far below it they sit, skipping samples without a pose. None when they never do."""
    window = np.flatnonzero((times >= after_s) & (times <= before_s) & ~np.isnan(below))
    up = [j for i, j in zip(window[:-1], window[1:], strict=True) if below[i] > 0 >= below[j]]
    return float(times[up[-1]]) if up else None


def _first_above(
    times: np.ndarray, below: np.ndarray, after_s: float, before_s: float
) -> float | None:
    """First time in [after_s, before_s] the hands are at or above a body line, given how far
    below it they sit. None when they never get there or the line is not in the pose."""
    window = (times >= after_s) & (times <= before_s) & (below <= 0)
    return float(times[window][0]) if window.any() else None


def _last_still_before(
    times: np.ndarray, speed: np.ndarray, before_s: float, still_speed: float
) -> tuple[float, float] | None:
    """Start and end of the last run of still samples lasting STILL_MIN_S, before before_s."""
    still = (speed < still_speed) & (times < before_s)
    run_start = None
    best = None
    for t, is_still in zip(times, still, strict=True):
        if is_still:
            run_start = t if run_start is None else run_start
            if t - run_start >= STILL_MIN_S:
                best = (float(run_start), float(t))
        else:
            run_start = None
    return best


def sharpness(rgb: np.ndarray) -> float:
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def sharpest(frames: list[tuple[float, np.ndarray]]) -> tuple[float, np.ndarray]:
    return max(frames, key=lambda f: sharpness(f[1]))


def after_shot_time(
    impact_s: float,
    delay_s: float,
    duration_s: float,
    next_impact_s: float | None = None,
    pre_impact_s: float = 2.5,
) -> float:
    """When to grab the after-shot frame: delay_s after impact, but before the next swing's
    clip window starts and inside the video."""
    t = impact_s + delay_s
    if next_impact_s is not None:
        t = min(t, next_impact_s - pre_impact_s)
    t = min(t, duration_s - 0.05)
    return max(t, impact_s)
