# Takeaway Panel at Belt Height Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Take the takeaway panel when the hands reach belt height going back (the coach's checkpoint: hands at the belt, clubhead level with the hands), not when they reach the pose's hip joint.

**Architecture:** `pick_positions` gains a belt line partway from the hips to the shoulders and takes the panel at the last upward crossing of it before the top. The hip-line crossing it uses today is kept as `hip_line_s` and still bounds both takeaway-start detectors, so the Timing table does not change. `chain.py` stops using takeaway labels made on the old panels.

**Tech Stack:** Python 3.12, numpy, pytest, ruff; MediaPipe pose via `golf_etl.pose.PoseTrack`.

**Spec:** the owner's decisions of 2026-12-06, recorded here since there is no separate spec:
1. The panel is early against the coach's checkpoint (hands at belt height, clubhead level with the hands). The pose hip point is the hip joint, a few inches below the belt.
2. Fix: a belt line partway from the hip point toward the shoulders. The fraction is measured by eye on the 2026-12-06 swings (16) plus one older session, not guessed (25% is a placeholder).
3. Guard: the panel is the last upward crossing of the belt line before the top, so a waggle or pose noise at address cannot trigger it.
4. Not shaft parallel: it would define a level club into the panel and hide a hanging takeaway.
5. After the change, re-label the takeaway panels and recheck the chain finding "Takeaway level or set" vs strike, -0.61 over 16 swings (`sessions/chain.md:71` in golf-sessions), before relying on it.

Measured on 2026-12-06 with the 25% placeholder (pose.csv replay): the belt crossing is 0 to 50 ms after today's panel, typically 33 ms (2 pose samples at 60/s). The raw hip line is crossed at address on IMG_5047 swings 04, 06, 10 and 11, which the existing 0.1-leg-length address guard already absorbs.

## Global Constraints

- The takeaway start, `start_from_club`, and every Timing number must not change for any swing (the start detectors keep looking back from the hip-line crossing).
- When the belt line cannot be measured or is never reached, the panel is the hip-line crossing, never the fixed time before the top while a hip crossing exists. A new rule must not make any panel earlier than today's.
- Keep the 0.1-leg-length address guard (`TAKEAWAY_RISE_LEGS`, from 2e8e60d) on the belt line.
- No em or en dashes anywhere. Comments one line, only what the code cannot show.
- Locally run ruff and the touched test files only; CI runs the full suite. The test image is not built on this machine: `podman build --target test -t localhost/golf-etl:test .` first, then use the command in the dev-loop note (`PYTHONPATH=/repo/src`, tree mounted at `/repo`).
- Work on a branch in a worktree next to `~/golf-etl`, never on `main`.

## Review Focus

1. Shoulders missing from the pose (golfer cropped at the top of the frame): the belt line is NaN, so the panel must be the hip-line crossing, as today. Test in Task 2.
2. Hands that bump above the belt line after address and drop back (forward press, waggle): the panel must be the final crossing on the way back. Test in Task 2.
3. A belt line the hands never reach (very short or flat backswing): the panel must be the hip crossing, not `top - takeaway_before_top_s`. Test in Task 2.
4. The club-start detector reading frames only up to the hip crossing, not the later belt crossing: the published takeaway start is unchanged. Test in Task 2.
5. Takeaway labels written for the old hip-joint panels must not mix with new ones in chain.md, while halfway labels stay. Test in Task 3.

---

### Task 1: Measure the belt fraction by eye

No production code. Produces the one number Task 2 needs.

**Files:**
- Create: `local/belt/address_sheet.py` (gitignored; not committed)

**Interfaces:**
- Produces: `BELT_FRACTION`, a float rounded to 0.05, for Task 2's default.

- [ ] **Step 1: Get the videos.** The owner copies `IMG_5047.MOV` and `IMG_5048.MOV` from Files into `local/` (their originals were deleted on the cluster after publishing). `IMG_4877.MOV` (2026-11-14, 5 swings) is already there and is the older session.

- [ ] **Step 2: Write `local/belt/address_sheet.py`.** For each swing of a published session (`sessions/<id>/swing-NN/pose.csv` from the golf-sessions repo, plus the video): rebuild the `PoseTrack` from pose.csv (heels for ankles), run `pick_positions` to get `address_s`, decode that frame with `golf_etl.media.read_frames`, and draw the hip line, the shoulder line, and ticks at fractions 0.10 to 0.50 in steps of 0.05 between them. Crop to the golfer's waist and write one contact sheet per session to `local/belt/`.

- [ ] **Step 3: Read the belt on each swing.** For every swing, note the tick nearest the top of the belt or waistband. Send the sheets to the owner to confirm the reads.

Expected: 21 reads. Take the median, rounded to 0.05. If the reads spread more than 0.15, stop and report it, since one fraction would not fit every swing.

- [ ] **Step 4: Record the result** (fraction, spread, sessions used) in the PR description for Task 2.

### Task 2: Belt-height takeaway panel

**Files:**
- Modify: `src/golf_etl/pose.py` (new `PoseTrack.hands_below_belt`)
- Modify: `src/golf_etl/frames.py:14-16, 26-41, 82-145` (constant, `Positions.hip_line_s`, `pick_positions`, new `_last_up_crossing`)
- Modify: `src/golf_etl/config.py:32-33` (`takeaway_belt_fraction`)
- Modify: `src/golf_etl/pipeline.py:338-345, 449-467` (pass the setting; `_from_club` reads `hip_line_s`)
- Modify: `src/golf_etl/session.py:21` and `docs/design.md` (`06-sequence.jpg` bullet): the takeaway panel is the hands reaching belt height
- Test: `tests/test_frames.py`, `tests/test_pipeline.py`

**Interfaces:**
- Consumes: `BELT_FRACTION` from Task 1.
- Produces:
  - `PoseTrack.hands_below_belt(self, fraction: float) -> np.ndarray`: hands y minus `hip_y - fraction * (hip_y - shoulder_y)`, NaN where hips or shoulders are missing.
  - `Positions.hip_line_s: float | None = None`: what `takeaway_s` is today (`max(hip crossing or top fallback, takeaway_start_s)`).
  - `pick_positions(..., takeaway_belt_fraction: float = BELT_FRACTION) -> Positions`
  - `_last_up_crossing(times: np.ndarray, below: np.ndarray, after_s: float, before_s: float) -> float | None`: the time of the last sample in the window at or above the line (`below <= 0`) whose previous non-NaN sample in the window was below it.
  - `Settings.takeaway_belt_fraction: float = BELT_FRACTION`, read from the environment like `takeaway_before_top_s`.

In the synthetic `swing_track` (hips 0.55, shoulders 0.30, hands 0.6 at address rising 0.5 a second from impact - 1.2s), the hip line is reached at 8.9s and a 0.25 belt line (y 0.4875) at 9.025s.

- [ ] **Step 1: Write the failing tests in `tests/test_frames.py`.**

```python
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
```

Pass `takeaway_belt_fraction=0.0` in the existing hip-line tests (`test_takeaway_is_when_the_hands_reach_the_hips`, `test_takeaway_for_hands_addressing_at_hip_height_is_where_they_rise_above_the_hip_line`, `test_takeaway_falls_back_when_the_hands_never_reach_the_hip_line`), so they keep pinning the hip-line path.

- [ ] **Step 2: Write the failing test in `tests/test_pipeline.py`.** `test_club_start_reads_only_to_the_hip_line`: monkeypatch `golf_etl.pipeline.read_frames` and `golf_etl.pipeline.club_start` to record their arguments, call `_from_club` with a `Positions` whose `hip_line_s` is 8.9 and `takeaway_s` 9.025, and assert `club_start` got `before_s == 8.9` and `read_frames` an end of `8.9 + 1 / fps`.

- [ ] **Step 3: Run them and see them fail.**

Run: `python -m pytest -q -p no:cacheprovider tests/test_frames.py tests/test_pipeline.py -k "belt or bump or shoulders or never_reached or up_crossing or hip_line"`
Expected: FAIL (`unexpected keyword argument 'takeaway_belt_fraction'`, `cannot import name '_last_up_crossing'`).

- [ ] **Step 4: Implement.** In `pick_positions`, keep the current hip-line code unchanged and set `hip_line_s` to what it computes as `takeaway_s` today. Then:

```python
belt_below = track.hands_below_belt(takeaway_belt_fraction)
belt_line = _takeaway_line(times, belt_below, address_s, TAKEAWAY_RISE_LEGS * track.leg_length())
at_belt = _last_up_crossing(times, belt_below - belt_line, address_s, top_s)
takeaway_s = hip_line_s if at_belt is None else max(at_belt, hip_line_s)
```

`halfway_s` keeps clamping to `takeaway_s`. `_from_club` uses `p.hip_line_s` in place of `p.takeaway_s`, falling back to `takeaway_s` when it is None. `write_swing` passes `cfg.takeaway_belt_fraction`. Update the `pick_positions` docstring, the `takeaway_s` field comment, the `session.py` guide sentence and the `design.md` bullet to say belt height (partway from the hips to the shoulders), last crossing before the top, and the hip crossing when the belt is not seen.

- [ ] **Step 5: Run the touched tests and ruff.**

Run: `ruff format -q src tests; ruff check src tests; python -m pytest -q -p no:cacheprovider tests/test_frames.py tests/test_pipeline.py tests/test_session.py -m 'not real'`
Expected: all pass, ruff clean.

- [ ] **Step 6: Replay the 21 swings.** Rerun the pose.csv replay (scratchpad `dbg/tk.py` pattern) on 2026-12-06-1151-8f60385d, 2026-12-06-1158-2fbb7e62 and the IMG_4877 session with the new default. For every swing, report old panel, new panel, whether the belt crossing was found, and the takeaway start. Expected: every takeaway start identical to the published Timing table, and no new panel earlier than the old one.

- [ ] **Step 7: Process IMG_5048 end to end and compare panels.** `python -m golf_etl.cli process /repo/local/IMG_5048.MOV --out /out` in the test image. Put each swing's old and new takeaway panels side by side and send the sheet to the owner. Expected: hands at the belt on all 3 swings, and the Timing table matching the published one row for row.

- [ ] **Step 8: Commit.**

```bash
git add src/golf_etl/pose.py src/golf_etl/frames.py src/golf_etl/config.py src/golf_etl/pipeline.py src/golf_etl/session.py docs/design.md tests/test_frames.py tests/test_pipeline.py
git commit -m "fix(frames): take the takeaway panel when the hands reach the belt"
```

### Task 3: Retire takeaway labels made on the hip-joint panels

**Files:**
- Modify: `src/golf_etl/chain.py:17-28, 105-130` and its chain.md intro text
- Modify: `docs/design.md` (`sessions/chain.md` bullet)
- Test: `tests/test_chain.py`

**Interfaces:**
- Produces: `BELT_PANEL_SINCE: date` in `chain.py`, set to the day Task 2's PR is opened. `read_labels` puts `takeaway`-position rows dated before it in the unused list as `line N (labeled on the hip-joint panel)`. Rows without a parseable `date` are treated the same way. `halfway` rows are kept whatever their date.

- [ ] **Step 1: Write the failing test.** `test_takeaway_labels_before_the_belt_panel_are_not_used`: a labels file with a takeaway row dated the day before `BELT_PANEL_SINCE`, a takeaway row dated on it, and a halfway row dated the day before. Assert the first is missing from the labels and listed as `line 2 (labeled on the hip-joint panel)`, and the other two are present.

- [ ] **Step 2: Run it and see it fail.** Run: `python -m pytest -q -p no:cacheprovider tests/test_chain.py` Expected: FAIL on the old takeaway row being used.

- [ ] **Step 3: Implement it in `read_labels`.** Then update the chain.md intro sentence about the takeaway label and the design.md bullet: takeaway labels count only from `BELT_PANEL_SINCE`, the day the panel moved to belt height.

- [ ] **Step 4: Run `tests/test_chain.py` and ruff.** Expected: pass, clean.

- [ ] **Step 5: Commit.**

```bash
git add src/golf_etl/chain.py docs/design.md tests/test_chain.py
git commit -m "fix(chain): drop takeaway labels made on the hip-joint panel"
```

### Task 4: Reprocess, re-label, recheck (owner steps after merge)

- [ ] **Step 1:** After CI pushes `:latest`, requeue the four sessions behind the -0.61 (the 7 iron rows from 2026-10-31 on): IMG_4761, IMG_4859 and IMG_4877 from `local/` (kubectl cp to `/data/hold`, sha256, mv to inbox), which changes cluster state, so ask the owner first. IMG_4757 is not in `local/`, so the owner re-uploads it from Files; it is 240fps slow motion, which the paused variable frame rate fault mis-times.
- [ ] **Step 2:** The owner labels the new takeaway panels in `sessions/takeaway-labels.csv`, dated on or after each session's `processed` day. Older labels on those sessions stop counting as soon as they are republished.
- [ ] **Step 3:** Rebuild chain.md (the next publish does it, or run `write_chain` on a clone) and report "Takeaway level or set" against strike (was -0.61 over 16 swings from those 4 sessions) with its swing and session counts.
