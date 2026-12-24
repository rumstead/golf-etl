"""One video in, one session folder out."""

import logging
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import cache
from importlib.resources import as_file, files
from pathlib import Path

import numpy as np

from golf_etl import render
from golf_etl.audio import SAMPLE_RATE, Onset, find_onsets
from golf_etl.ball import (
    LEAVE_FRAMES,
    REF_FPS,
    BallFlight,
    RestSpot,
    grade_session,
    on_rest_spot,
    track_ball,
    write_ball_json,
)
from golf_etl.club import DEFAULT as DEFAULT_CLUB
from golf_etl.config import Settings
from golf_etl.detect import (
    Detection,
    Rejected,
    ScreenChanged,
    Swing,
    confirm_candidates,
    keep_swings,
)
from golf_etl.frames import (
    CLUB_ADDRESS_S,
    Positions,
    Timing,
    after_shot_time,
    club_start,
    pick_positions,
    sharpest,
    swing_timing,
)
from golf_etl.measures import body_measures
from golf_etl.media import VideoInfo, encode_clip, probe, read_audio, read_frames
from golf_etl.panel import FIELDS, Box
from golf_etl.pose import PoseEstimator, clockwise_turns, toes_direction, write_pose_csv
from golf_etl.session import (
    SUMMARY,
    SessionSummary,
    session_id,
    video_time,
    write_session_md,
    write_summary_json,
)
from golf_etl.sim import (
    MIN_COMPARED,
    MIN_PANEL_READS,
    SAMPLE_FPS,
    START_AFTER_S,
    Glyphs,
    Panel,
    SimShot,
    before_window,
    blank_shot,
    counts_from,
    field_reads,
    fields_read,
    find_panel,
    pick_panel,
    read_shot,
    same_panel,
    same_shot,
    screen_changed,
    shot_window,
    smash_value,
    write_sim_json,
)
from golf_etl.sim_layout import broken, cell_texts, shipped_holds, solve_layout
from golf_etl.sim_left import (
    MIN_SHARED,
    SHARED,
    find_left_panel,
    left_reads,
    pick_left_panel,
    read_left,
    settle_left_panel,
)
from golf_etl.strike import (
    BEFORE_S,
    Strike,
    diameters,
    read_strike,
    session_radius,
    write_strike_json,
)

Detector = Callable[[Path, VideoInfo, Settings], Detection]
log = logging.getLogger(__name__)
PANEL_CANDIDATES = 5  # confirmed candidates whose after-frames are searched for the panel
PANEL_AFTER_S = (3.0, 4.0, 5.0)  # after each impact, when the panel shows that swing's shot
PANEL_CHECKS = (1, 3)  # of each swing's frames read, searched again for the panel
# A swing whose panel is farther than this on an edge from the session's box was moved, and its
# fields are left blank. Reads stay right with the box off by up to 5px every way on every fixture
# (the first wrong read is 6px diagonal), IMG_4457 drifts 3px over its session, and a camera bump
# that moves the panel a row moves it about 40px.
PANEL_MOVED_PX = 5
CHANGE_AFTER_S = 5.0  # the screen check reads from START_AFTER_S to this long after a candidate
# After each of those impacts, when carry (game) and total length have stopped counting
LAYOUT_AFTER_S = (13.5, 14.5, 16.0, 19.0)
LEFT_CANDIDATES = 6  # swings whose frames are searched for the left panel
# Before and after each of those impacts: at address the golfer stands clear of the left panel
LEFT_SEARCH_S = (-1.0, 5.0, 9.0)
LEFT_SETTLE_FRAMES = 8  # frames the left panel's box is settled on
# Frames read for the left panel after the readout's window, spread evenly up to
# LEFT_BEFORE_NEXT_S before the next impact (LEFT_LAST_S after the window for the last swing).
# The golfer stands in front of the panel on and off, and the screen still shows this shot.
LEFT_EXTRA_FRAMES = 12
LEFT_BEFORE_NEXT_S = 0.75
LEFT_LAST_S = 20.0
UPRIGHT_FRAMES = 12  # frames spread over the video that say which way up the golfer is
CLUB_LONG_EDGE = 960  # frames read to see the club leave the ball
SHEET_SWINGS = 12  # swings on one contact sheet, in rows of four
SHEET_CELL_EDGE = 960  # a swing's picture is kept this large, at most, until the sheets are made
CROP_PAD_S = 0.2  # the sequence crop follows the golfer from this long before address and after
# the finish


@dataclass(frozen=True)
class SheetCells:
    """One swing's pictures for the session's contact sheets."""

    takeaway: np.ndarray  # the takeaway panel of the sequence sheet
    takeaway_s: float
    ball: np.ndarray  # the ball at contact, or the impact frame's zoom band without a rest spot
    ball_s: float
    ball_name: str  # "contact" or "impact"


@dataclass(frozen=True)
class SessionResult:
    session_id: str
    session_dir: Path
    swings: int
    rejected: list[Rejected]
    venue: str  # "sim" when the readout panel was found in the video, otherwise "range"
    strikes: int = 0  # swings with a Strike read


def probe_upright(video: Path, cfg: Settings) -> VideoInfo:
    """The video's info, turned so the golfer stands upright. A phone that starts recording
    while tilted saves the wrong rotation."""
    info = probe(video)
    at = np.linspace(0, info.duration_s, UPRIGHT_FRAMES + 2)[1:-1]
    frames = (
        frame
        for t in at
        for frame in list(read_frames(video, info, t, t + 1.5 / info.fps, cfg.pose_long_edge))[:1]
    )
    try:
        turns = clockwise_turns(PoseEstimator(cfg.pose_model_path).track(frames))
    except Exception:
        # a frame that does not decode costs the turn, not the session
        log.exception("%s: could not tell which way is up", video.name)
        return info
    if turns:
        log.info("%s: turned %d degrees clockwise to stand upright", video.name, 90 * turns)
    return info.turned(turns)


def detect_video(video: Path, info: VideoInfo, cfg: Settings) -> Detection:
    onsets: list[Onset] = []
    if info.has_audio:
        samples = read_audio(video, info, SAMPLE_RATE)
        onsets = find_onsets(
            samples,
            SAMPLE_RATE,
            cfg.onset_highpass_hz,
            cfg.onset_delta,
            cfg.impact_audio_lag_ms / 1000,
        )
    estimator = PoseEstimator(cfg.pose_model_path)

    def track_for(start_s: float, end_s: float):
        frames = read_frames(video, info, start_s, end_s, cfg.pose_long_edge, cfg.pose_max_fps)
        return estimator.track(frames)

    confirmed, rejected = confirm_candidates(onsets, track_for, cfg)
    times = [onset.time_s for onset, _ in confirmed]
    panel = _panel_or_none(video, info, times, cfg)
    check = _screen_change_check(video, info, panel, cfg, times) if panel is not None else None
    detection = keep_swings(confirmed, rejected, track_for, info.duration_s, cfg, check)
    return replace(detection, panel=panel, panel_searched=True)


def _panel_or_none(video: Path, info: VideoInfo, times: list[float], cfg: Settings) -> Panel | None:
    try:
        return _find_panel(video, info, times, cfg)
    except Exception:
        # a panel search bug costs the session its sim numbers, not the rest of the session
        log.exception("readout panel search failed")
        return None


def _screen_change_check(
    video: Path, info: VideoInfo, panel: Panel, cfg: Settings, times: list[float]
) -> ScreenChanged:
    """A ScreenChanged for the confirmed candidates at `times`, read through `panel`.

    A candidate's before-screen is read as the sim's unchanged check reads it, and its
    after-screen from START_AFTER_S to CHANGE_AFTER_S after it, voted. A screen an earlier
    candidate already showed after it is not credited again, and a candidate with nothing
    readable before it changed the screen only when its after-screen is a new one. Anything
    that stops the read means the screen cannot tell, so the hand-speed rule decides."""
    times = sorted(times)
    seen: dict[str, str | None] | None = None  # the last after-screen that read enough fields

    def check(t: float) -> bool | None:
        nonlocal seen
        earlier = [u for u in times if u < t]
        try:
            start, end = before_window(t, earlier[-1] if earlier else None)
            step = 1 / SAMPLE_FPS
            before = read_frames(video, info, start, end, step_s=step) if start < end else []
            after_end = min(t + CHANGE_AFTER_S, info.duration_s)
            after = read_frames(video, info, t + START_AFTER_S, after_end, step_s=step)
            # the counting fields are still moving this soon after impact, so they stay out
            values = read_shot(after, panel, _glyphs(), counts_from_s=None).values
            changed = screen_changed(field_reads(before, panel, _glyphs()), values)
        except Exception:
            log.exception("screen check failed at %.2fs", t)
            return None
        readable = sum(v is not None for v in values.values()) >= MIN_COMPARED
        if changed is None and readable and seen is not None:
            # nothing readable before this candidate: a new screen is one the last candidate
            # did not already show
            changed = not same_shot(seen, values)
        elif changed and same_shot(seen, values):
            changed = False  # an earlier candidate already brought this screen up
        if readable:
            seen = values
        return changed

    return check


def process_video(
    video: Path,
    out_root: Path,
    cfg: Settings,
    *,
    source_name: str,
    checksum: str,
    uploaded_at: datetime,
    duplicates: list[str] | None = None,
    version: str = "dev",
    detect: Detector = detect_video,
    club: str = DEFAULT_CLUB,
) -> SessionResult:
    info = probe_upright(video, cfg)
    detection = detect(video, info, cfg)
    sid = session_id(info.creation_time or uploaded_at, checksum)
    session_dir = out_root / sid
    session_dir.mkdir(parents=True, exist_ok=True)
    impacts = [s.impact_s for s in detection.swings]
    if detection.panel_searched:
        panel = detection.panel
    else:
        panel = _panel_or_none(video, info, impacts, cfg)
    venue = "sim" if panel is not None else "range"
    left = _left_panel_or_none(video, info, impacts, panel) if panel is not None else None
    balls, timings, sims, bodies, strikes = [], [], [], [], []
    cells: dict[int, SheetCells] = {}
    last_read: dict[str, str | None] | None = None  # the latest swing the screen gave numbers for
    for n, swing in enumerate(detection.swings, 1):
        next_impact = impacts[n] if n < len(impacts) else None
        neighbors = (impacts[n - 2] if n > 1 else None, next_impact)
        out = session_dir / f"swing-{n:02d}"
        flight, timing, body, strike, cells[n] = write_swing(
            video, info, swing, out, cfg, next_impact
        )
        balls.append(flight)
        timings.append(timing)
        bodies.append(body)
        strikes.append(strike)
        if panel is not None:
            shot = _write_sim(
                video, info, swing.impact_s, neighbors, panel, out, cfg, last_read, left
            )
            sims.append(shot)
            if shot is not None and any(shot.values.values()):
                last_read = shot.values
            if shot is not None and shot.unchanged:
                del cells[n]  # the simulator did not register a shot
    # one ball is too few pixels to set the scale, so every strike uses the session's
    radius = session_radius(strikes)
    for n, strike in enumerate(strikes, 1):
        write_strike_json(session_dir / f"swing-{n:02d}" / "strike.json", strike, radius)
    strikes = [diameters(s, radius) for s in strikes]
    smashes = [smash_value(s) for s in sims] if sims else [None] * len(balls)
    balls, ball_median, basis = grade_session(balls, smashes, cfg)
    good, poor = (
        (cfg.smash_good, cfg.smash_poor) if basis == "sim_smash" else (cfg.ball_good, cfg.ball_poor)
    )
    for n, flight in enumerate(balls, 1):
        write_ball_json(
            session_dir / f"swing-{n:02d}" / "ball.json",
            flight,
            median=ball_median,
            good=good,
            poor=poor,
            basis=basis,
        )
    summary = SessionSummary(
        session_id=sid,
        source_name=source_name,
        captured=info.creation_time or uploaded_at,
        checksum=checksum,
        version=version,
        swings=detection.swings,
        rejected=detection.rejected,
        duplicates=duplicates or [],
        balls=balls,
        ball_median=ball_median,
        timings=timings,
        sims=sims,
        venue=venue,
        grade_basis=basis,
        bodies=bodies,
        club=club,
        strikes=strikes,
        processed=datetime.now(UTC).date(),
        sheets=bool(cells),
    )
    if cells:
        write_sheets(session_dir, cells, cfg)
    write_session_md(session_dir / "session.md", summary)
    write_summary_json(session_dir / SUMMARY, summary)
    read = sum(s is not None for s in strikes)
    log.info("%s: strike read on %d of %d swings", sid, read, len(strikes))
    return SessionResult(
        sid, session_dir, len(detection.swings), detection.rejected, venue, strikes=read
    )


def write_swing(
    video: Path,
    info: VideoInfo,
    swing: Swing,
    out: Path,
    cfg: Settings,
    next_impact_s: float | None = None,
) -> tuple[BallFlight, Timing, dict[str, float | str | None], Strike | None, SheetCells]:
    """Write the swing's clip, follow the ball in it, then write the frames, time the swing
    with impact at the last frame before the ball leaves its spot, and measure the body and
    where on the face the ball was struck. The last value is its pictures for the session's
    contact sheets."""
    out.mkdir(parents=True, exist_ok=True)
    positions = pick_positions(
        swing.track, swing.impact_s, cfg.still_speed, cfg.transition_s, cfg.follow_through_s
    )
    address_pose = swing.track.nearest(positions.address_s)
    clip_start = max(0.0, swing.impact_s - cfg.pre_impact_s)
    encode_clip(
        video,
        info,
        clip_start,
        swing.impact_s + cfg.post_impact_s,
        out / "clip.mp4",
        cfg.clip_long_edge,
        cfg.clip_crf,
    )
    try:
        flight = track_ball(out / "clip.mp4", swing.impact_s - clip_start, address_pose)
    except Exception:
        # a tracking bug costs this swing its grade, not the whole session
        log.exception("ball tracking failed for %s", out.name)
        flight = BallFlight("lost: tracking error")

    impact_frames, i, impact_s = _impact_frames(video, info, swing.impact_s, flight.rest)
    positions = pick_positions(
        swing.track,
        impact_s,
        cfg.still_speed,
        cfg.transition_s,
        cfg.follow_through_s,
        cfg.takeaway_before_top_s,
        cfg.takeaway_belt_fraction,
    )
    positions = _from_club(video, info, positions, flight.rest)
    dt = 1 / info.fps
    picked: dict[str, tuple[float, np.ndarray]] = {"impact": impact_frames[i]}
    for name, t in positions.sequence():
        if name != "impact":
            r = cfg.sharpness_radius + 0.5
            window = list(read_frames(video, info, t - r * dt, t + r * dt))
            if not window:
                raise RuntimeError(f"no frames decoded around {name} at {t:.2f}s")
            picked[name] = sharpest(window)

    strike = _strike(video, info, impact_frames, i, impact_s, flight.rest, swing, address_pose)
    names = {-1: "impact -1", 0: "impact", 1: "impact +1"}
    zoomed, middle = impact_frames, i
    if strike is not None:
        names = {-1: "contact -1", 0: "contact", 1: "contact +1"}
        zoomed, middle = _around(video, info, impact_frames, strike.contact)
    strip = np.vstack(
        [
            render.label(render.zoom_crop(img, address_pose), names[j - middle])
            for j, (_, img) in enumerate(zoomed)
        ]
    )
    ball_s, ball_img = zoomed[middle]
    if flight.rest is not None:
        ball_img = render.ball_crop(ball_img, flight.rest.x, flight.rest.y, flight.rest.radius)
    else:
        ball_img = render.zoom_crop(ball_img, address_pose)
    zoom = render.fit(strip, cfg.frame_long_edge, cfg.frame_max_pixels)
    render.save_jpeg(zoom, out / "05-impact-zoom.jpg", cfg.jpeg_quality)

    swing_s = (swing.track.times >= positions.address_s - CROP_PAD_S) & (
        swing.track.times <= positions.finish_s + CROP_PAD_S
    )
    ball = (flight.rest.x, flight.rest.y) if flight.rest is not None else None
    x0, x1, y0, y1 = render.golfer_crop(
        swing.track.landmarks[swing_s], picked["impact"][1].shape, ball
    )
    panels, labels = [], []
    for name, _ in positions.sequence():
        ft, img = picked[name]
        panels.append(img[y0:y1, x0:x1])
        labels.append(f"{name} {video_time(ft)}")
    sheet = render.grid(panels, labels, 4, cfg.frame_long_edge, cfg.frame_max_pixels)
    render.save_jpeg(sheet, out / "06-sequence.jpg", cfg.jpeg_quality)

    # On a simulator or launch monitor the screen shows this shot's numbers only seconds
    # after impact; every earlier frame shows the previous shot's.
    after = after_shot_time(
        swing.impact_s, cfg.after_shot_s, info.duration_s, next_impact_s, cfg.pre_impact_s
    )
    window = list(read_frames(video, info, after, after + 1.5 * dt))
    if not window:  # the video's last frame can sit before its stated end
        window = list(read_frames(video, info, max(swing.impact_s, after - 1.0), after))[-1:]
    if not window:
        raise RuntimeError(f"no frames decoded for the after-shot frame at {after:.2f}s")
    ft, img = window[0]
    frame = render.fit(img, cfg.frame_long_edge, cfg.frame_max_pixels)
    text = f"after shot {video_time(ft)}"
    render.save_jpeg(render.label(frame, text), out / "07-after-shot.jpg", cfg.jpeg_quality)

    write_pose_csv(swing.track, out / "pose.csv", positions.impact_s, clip_start, info.fps)
    body = body_measures(swing.track, positions)
    takeaway_s, takeaway = picked["takeaway"]
    cells = SheetCells(
        render.fit(takeaway[y0:y1, x0:x1], SHEET_CELL_EDGE),
        takeaway_s,
        render.fit(ball_img, SHEET_CELL_EDGE),
        ball_s,
        names[0],
    )
    return flight, swing_timing(positions, clip_start, info.fps), body, strike, cells


def write_sheets(session_dir: Path, cells: dict[int, SheetCells], cfg: Settings) -> None:
    """Write `takeaways-NN.jpg` and `impacts-NN.jpg`: the takeaway panel and the ball at
    contact of the swings in `cells` (by swing number), SHEET_SWINGS to a sheet in the order
    hit."""
    numbers = sorted(cells)
    for page, start in enumerate(range(0, len(numbers), SHEET_SWINGS), 1):
        on_page = numbers[start : start + SHEET_SWINGS]
        sheets = {
            "takeaways": [(cells[n].takeaway, cells[n].takeaway_s, "takeaway") for n in on_page],
            "impacts": [(cells[n].ball, cells[n].ball_s, cells[n].ball_name) for n in on_page],
        }
        for name, shown in sheets.items():
            labels = [
                f"swing-{n:02d} {what} {video_time(t)}"
                for n, (_, t, what) in zip(on_page, shown, strict=True)
            ]
            images = [img for img, _, _ in shown]
            cols = min(4, len(images))
            sheet = render.tile(images, labels, cols, cfg.frame_long_edge, cfg.frame_max_pixels)
            render.save_jpeg(sheet, session_dir / f"{name}-{page:02d}.jpg", cfg.jpeg_quality)


def _strike(
    video: Path,
    info: VideoInfo,
    frames: list[tuple[float, np.ndarray]],
    impact: int,
    impact_s: float,
    rest: RestSpot | None,
    swing: Swing,
    address_pose: np.ndarray,
) -> Strike | None:
    """Where on the face the ball was struck, None without a rest spot or face-on, where the
    camera looks along the face. `impact` is the impact frame's index in `frames`."""
    side = toes_direction(address_pose, swing.track.aspect)
    if rest is None or rest.face_on or not side:
        return None
    try:
        before = list(
            read_frames(video, info, impact_s - BEFORE_S, impact_s - BEFORE_S + 1.5 / info.fps)
        )
        if not before:
            return None
        return read_strike(frames, impact, before[0][1], rest, side)
    except Exception:
        # a bug here costs the swing its strike, not the whole session
        log.exception("strike read failed at %.2fs", impact_s)
        return None


def _around(
    video: Path, info: VideoInfo, frames: list[tuple[float, np.ndarray]], k: int
) -> tuple[list[tuple[float, np.ndarray]], int]:
    """Frame k of `frames` with the frame either side of it, reading one more from the video
    when k is at an end, and k's place in that list."""
    dt = 1 / info.fps
    out, middle = frames[max(0, k - 1) : k + 2], min(k, 1)
    if k == len(frames) - 1:
        t = frames[k][0]
        out += list(read_frames(video, info, t + dt / 2, t + 1.5 * dt))[:1]
    if k == 0:
        t = frames[0][0]
        before = list(read_frames(video, info, t - 1.5 * dt, t - dt / 2))[-1:]
        out, middle = before + out, len(before)
    return out, middle


def _from_club(video: Path, info: VideoInfo, p: Positions, rest: RestSpot | None) -> Positions:
    """The positions with the takeaway starting when the club leaves the ball, when the ball's
    rest spot was found and the club is seen leaving it."""
    if rest is None:
        return p
    try:
        start_s = p.address_s - CLUB_ADDRESS_S[0]
        end_s = p.takeaway_s if p.hip_line_s is None else p.hip_line_s
        frames = read_frames(video, info, start_s, end_s + 1 / info.fps, CLUB_LONG_EDGE)
        start = club_start(frames, rest, p.address_s, end_s)
    except Exception:
        # a bug here costs the swing its club start, not the whole session
        log.exception("club start failed at %.2fs", p.impact_s)
        return p
    if start is None:
        return p
    return replace(p, takeaway_start_s=start, start_from_club=True)


@cache
def _glyphs() -> Glyphs:
    with as_file(files("golf_etl") / "sim_glyphs.npz") as path:
        return Glyphs.load(path)


def _find_panel(video: Path, info: VideoInfo, impacts: list[float], cfg: Settings) -> Panel | None:
    """The simulator's readout panel, or None when the video shows none.

    One frame is searched at each PANEL_AFTER_S after the first PANEL_CANDIDATES times (the
    confirmed candidates, or the swings for a detector that did not search), when it falls
    inside that candidate's shot window, and the frames must agree on the box. The box must
    also read MIN_PANEL_READS fields in one of those frames, so a panel-shaped box with no
    numbers is not the readout.
    """
    images, found = [], []
    for n, impact in enumerate(impacts[:PANEL_CANDIDATES], 1):
        next_impact = impacts[n] if n < len(impacts) else None
        start, end = shot_window(impact, info.duration_s, next_impact, cfg.pre_impact_s)
        for t in (impact + after for after in PANEL_AFTER_S):
            if start <= t < end:
                window = list(read_frames(video, info, t, min(t + 1.5 / info.fps, end)))
                images += [img for _, img in window[:1]]
    found = [find_panel(img) for img in images]
    panel = pick_panel(found)
    if panel is None:
        matched = sum(p is not None for p in found)
        log.info("no readout panel: %d of %d frames matched", matched, len(found))
        return None
    panel = _with_layout(panel, _settled_frames(video, info, impacts))
    if all(fields_read(img, panel, _glyphs()) < MIN_PANEL_READS for img in images):
        log.info("no readout panel: no searched frame reads %d fields in it", MIN_PANEL_READS)
        return None
    return panel


def _settled_frames(video: Path, info: VideoInfo, impacts: list[float]) -> list[np.ndarray]:
    """One frame at each LAYOUT_AFTER_S after the first PANEL_CANDIDATES impacts that comes
    before the next swing. Carry (game) and total length count up while the ball flies and
    rolls, and until they stop they break the checks a layout is told by."""
    images = []
    for n, impact in enumerate(impacts[:PANEL_CANDIDATES], 1):
        last = impacts[n] - LEFT_BEFORE_NEXT_S if n < len(impacts) else info.duration_s
        for t in (impact + after for after in LAYOUT_AFTER_S):
            if t < last:
                images += [
                    img for _, img in list(read_frames(video, info, t, t + 1.5 / info.fps))[:1]
                ]
    return images


def _with_layout(panel: Panel, images: list[np.ndarray]) -> Panel:
    """The panel with the field in each cell told from the numbers in `images`. When they do
    not settle it, the panel is read as the simulator ships it, unless the numbers contradict
    that too: then no cell is read, because a number under the wrong name is worse than none."""
    samples = [cell_texts(img, panel.box, _glyphs()) for img in images]
    layout = solve_layout(samples)
    if layout is None and shipped_holds(samples):
        log.info("the readout's layout is not settled by its numbers; reading it as shipped")
        return panel
    if layout is None:
        log.info("the readout's numbers fit no layout; its tiles are not read")
        return replace(panel, layout=(None,) * len(FIELDS))
    if layout != FIELDS:
        log.info("the readout's tiles are not where the simulator ships them: %s", layout)
    return replace(panel, layout=layout)


def _write_sim(
    video: Path,
    info: VideoInfo,
    impact_s: float,
    neighbors: tuple[float | None, float | None],
    panel: Panel,
    out: Path,
    cfg: Settings,
    previous: dict[str, str | None] | None = None,
    left: Box | None = None,
) -> SimShot | None:
    """Read the panel over the swing's shot window and write sim.json; None when the read fails.
    With the `left` panel's box, its fields are read from the same frames and a few more up to
    the next swing, and added to the shot.

    `neighbors` are the previous and next swings' impacts. A window the next swing cuts off
    before the readout appears reads no frames, so every field is blank. The frames just before
    impact, and `previous`, the latest swing's numbers, tell whether the screen changed."""
    previous_impact_s, next_impact_s = neighbors
    start, end = shot_window(impact_s, info.duration_s, next_impact_s, cfg.pre_impact_s)
    before_start, before_end = before_window(impact_s, previous_impact_s)
    found: list[Panel | None] = []
    try:
        frames = read_frames(video, info, start, end, step_s=1 / SAMPLE_FPS) if start < end else []
        frames = _searched(frames, found)
        on_left: list[dict[str, str | None]] = []
        if left is not None:
            frames = _reading_left(frames, left, on_left)
        before = (
            read_frames(video, info, before_start, before_end, step_s=1 / SAMPLE_FPS)
            if before_start < before_end
            else []
        )
        counts_from_s = counts_from(impact_s, end)
        shot = read_shot(frames, panel, _glyphs(), before, counts_from_s, previous)
    except Exception:
        # a read bug costs this swing its numbers, not the whole session
        log.exception("sim read failed for %s", out.name)
        return None
    # a frame with no panel found (someone in front of the screen) is no evidence either way
    boxes = [p for p in found if p is not None]
    if boxes and not any(same_panel(p, panel, PANEL_MOVED_PX) for p in boxes):
        log.info(
            "%s: readout panel moved to %s; sim fields left blank", out.name, [p.box for p in boxes]
        )
        shot = blank_shot(shot.frames)
    failed, _ = broken(shot.values)
    if failed:
        # numbers that contradict each other: a misread, or a tile that is not where it was
        log.info("%s: %s do not fit each other; left blank", out.name, sorted(failed))
        shot = replace(
            shot,
            values={f: None if f in failed else v for f, v in shot.values.items()},
            votes={f: 0 if f in failed else n for f, n in shot.votes.items()},
        )
    if shot.unchanged:
        log.info("%s: the screen did not change after impact; sim fields left blank", out.name)
    elif left is not None and any(shot.values.values()):
        shot = _with_left(video, info, shot, left, on_left, end, next_impact_s)
    write_sim_json(out / "sim.json", shot, panel, left)
    return shot


def _reading_left(
    frames: Iterable[tuple[float, np.ndarray]], left: Box, reads: list[dict[str, str | None]]
) -> Iterator[tuple[float, np.ndarray]]:
    """The frames, with the left panel read in each and added to `reads`."""
    for frame in frames:
        reads.append(left_reads(frame[1], left, _glyphs()))
        yield frame


def _with_left(
    video: Path,
    info: VideoInfo,
    shot: SimShot,
    left: Box,
    reads: list[dict[str, str | None]],
    window_end_s: float,
    next_impact_s: float | None,
) -> SimShot:
    """The shot with the left panel's fields, voted over `reads` from the shot's window and
    over LEFT_EXTRA_FRAMES frames read after it, up to the next swing. The golfer stands in
    front of the left panel on and off, and until the next shot the screen still shows this
    one. A frame counts only when its left panel agrees with the shot's readout."""
    last_s = window_end_s + LEFT_LAST_S
    if next_impact_s is not None:
        last_s = next_impact_s - LEFT_BEFORE_NEXT_S
    last_s = min(last_s, info.duration_s - 2 / info.fps)
    try:
        for t in np.linspace(window_end_s, last_s, LEFT_EXTRA_FRAMES):
            if last_s > window_end_s:
                for _, img in list(read_frames(video, info, t, t + 1.5 / info.fps))[:1]:
                    reads.append(left_reads(img, left, _glyphs()))
        values, votes = read_left(reads, shot.values)
    except Exception:
        # a read bug costs this swing its left panel numbers, not the readout's
        log.exception("left panel read failed at %.2fs", window_end_s)
        return shot
    return replace(shot, values=shot.values | values, votes=shot.votes | votes)


def _left_panel_or_none(
    video: Path, info: VideoInfo, impacts: list[float], panel: Panel
) -> Box | None:
    try:
        return _find_left_panel(video, info, impacts, panel)
    except Exception:
        # a search bug costs the session its left panel numbers, not the rest of the session
        log.exception("left panel search failed")
        return None


def _find_left_panel(
    video: Path, info: VideoInfo, impacts: list[float], panel: Panel
) -> Box | None:
    """The simulator's left panel, or None when the video shows none.

    One frame is searched at each LEFT_SEARCH_S around the first LEFT_CANDIDATES impacts, when
    the readout panel reads MIN_SHARED of the numbers both panels show in it. The boxes found
    must agree, and the box is then settled on the LEFT_SETTLE_FRAMES of those frames that
    read the most of the panel."""
    found = []  # (box, frame, the readout's values in the frame)
    for impact in impacts[:LEFT_CANDIDATES]:
        for t in (impact + at for at in LEFT_SEARCH_S):
            if not 0 <= t < info.duration_s:
                continue
            for _, img in list(read_frames(video, info, t, t + 1.5 / info.fps))[:1]:
                reads = field_reads([(t, img)], panel, _glyphs())
                values = {field: read[0][1] for field, read in reads.items()}
                if sum(values[f] is not None for f in SHARED) < MIN_SHARED:
                    continue
                box = find_left_panel(img, panel, values, _glyphs())
                if box is not None:
                    found.append((box, img, values))
    box = pick_left_panel([b for b, _, _ in found])
    if box is None:
        log.info("no left panel: %d frames matched", len(found))
        return None
    near = [(img, values) for b, img, values in found if pick_left_panel([b, box]) is not None]
    # the frames that show the most of the panel settle the most of its edges

    def cells_read(sample: tuple[np.ndarray, dict[str, str | None]]) -> int:
        return sum(v is not None for v in left_reads(sample[0], box, _glyphs()).values())

    near.sort(key=cells_read, reverse=True)
    return settle_left_panel(near[:LEFT_SETTLE_FRAMES], box, _glyphs())


def _searched(
    frames: Iterable[tuple[float, np.ndarray]], found: list[Panel | None]
) -> Iterator[tuple[float, np.ndarray]]:
    """The frames, with the panel searched in those at PANEL_CHECKS and added to `found`.

    A bumped camera moves the panel after the session's box was found, and a box a row off
    reads other fields' numbers."""
    for i, frame in enumerate(frames):
        if i in PANEL_CHECKS:
            found.append(find_panel(frame[1]))
        yield frame


def _impact_frames(
    video: Path, info: VideoInfo, impact_s: float, rest: RestSpot | None
) -> tuple[list[tuple[float, np.ndarray]], int, float]:
    """The impact frame and its neighbors, which of them is impact, and the impact time.
    Face-on impact is the last frame with the ball on its rest spot, within LEAVE_FRAMES
    frames of the sound. Down the line it is the frame before that: the ball leaves along the
    camera's line of sight and still covers its spot the frame after contact. Without a ball
    seen leaving its spot there, it is the frame nearest the sound, at the time of the sound."""
    dt = 1 / info.fps
    reach = LEAVE_FRAMES / REF_FPS if rest is not None else 2 * dt
    near: list[tuple[float, np.ndarray]] = []  # the two frames a side of the sound
    recent: deque[tuple[float, np.ndarray]] = deque(maxlen=3)
    seen_ball = False
    # two frames before the search, so impact down the line still has a frame before it
    for frame in read_frames(video, info, impact_s - reach - 2.5 * dt, impact_s + reach + dt / 2):
        if abs(frame[0] - impact_s) <= 2.5 * dt:
            near.append(frame)
        if rest is not None:
            if on_rest_spot(frame[1], rest):
                seen_ball = True
            elif seen_ball:
                window = [*recent, frame]
                i = max(0, len(recent) - (1 if rest.face_on else 2))
                lo = max(0, i - 1)
                return window[lo : i + 2], i - lo, window[i][0]
        recent.append(frame)
    if not near:
        raise RuntimeError(f"no frames decoded around impact at {impact_s:.2f}s")
    i = int(np.argmin([abs(ft - impact_s) for ft, _ in near]))
    lo = max(0, i - 1)
    return near[lo : i + 2], i - lo, impact_s
