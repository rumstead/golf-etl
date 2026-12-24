"""Real footage in local/ (gitignored). A test is skipped when its labels are missing, as in CI."""

import hashlib
import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from golf_etl.config import Settings
from golf_etl.eval import detected_impacts, run
from golf_etl.frames import pick_positions
from golf_etl.media import probe
from golf_etl.pipeline import detect_video, process_video
from golf_etl.sim import PANEL_REFERENCE, Glyphs
from golf_etl.sim_eval import held_out, score

LOCAL = Path(os.environ.get("GOLF_LOCAL_DIR", Path(__file__).parent.parent / "local"))
LABELS = LOCAL / "labels.yaml"
SIM_LABELS = LOCAL / "sim_labels.yaml"
GLYPHS = PANEL_REFERENCE.with_name("sim_glyphs.npz")

pytestmark = pytest.mark.real
needs_labels = pytest.mark.skipif(not LABELS.exists(), reason="no local/labels.yaml")
needs_sim_labels = pytest.mark.skipif(not SIM_LABELS.exists(), reason="no local/sim_labels.yaml")


@needs_labels
def test_detection_matches_the_labels():
    total, lines = run(LABELS, Settings(), detected_impacts)
    print("\n".join(lines))
    assert total.precision == 1.0
    assert total.recall == 1.0


@needs_labels
def test_every_labeled_video_processes_into_claude_sized_frames(tmp_path):
    import yaml

    videos = yaml.safe_load(LABELS.read_text())["videos"]
    sessions = set()
    for entry in videos:
        video = LOCAL / entry["path"]
        with video.open("rb") as fh:
            checksum = hashlib.file_digest(fh, "sha256").hexdigest()
        result = process_video(
            video,
            tmp_path,
            Settings(),
            source_name=video.name,
            checksum=checksum,
            uploaded_at=datetime.now(UTC),
        )
        # no_ball motions may or may not be found; test_detection_matches_the_labels scores them
        found = len(entry["impacts"])
        assert found <= result.swings <= found + len(entry.get("no_ball", [])), entry["path"]
        sessions.add(result.session_id)
        for jpg in result.session_dir.glob("swing-*/*.jpg"):
            with Image.open(jpg) as img:
                assert max(img.size) <= 2576, jpg.name
                assert img.size[0] * img.size[1] <= 3_750_000, jpg.name
    assert len(sessions) == len(videos)  # same capture minute, different content


@needs_sim_labels
def test_sim_reads_held_out_videos_without_a_wrong_number():
    right, wrong, blank, lines = score(SIM_LABELS, held_out(SIM_LABELS))
    print("\n".join(lines))
    assert wrong == 0
    assert right >= 0.95 * (right + wrong + blank)


@needs_sim_labels
def test_committed_sim_glyphs_read_labeled_fields_with_no_wrong_number():
    glyphs = Glyphs.load(GLYPHS)
    right, wrong, blank, lines = score(SIM_LABELS, lambda video: glyphs)
    print("\n".join(lines))
    # IMG_4762's spin 2284 at 101.3s reads in only a frame or two
    assert wrong == 0 and blank <= 1


@pytest.fixture(scope="module")
def session_4859(tmp_path_factory):
    """The 2026-11-08 sim session (IMG_4859.mov) processed once for the tests that read it."""
    video = LOCAL / "IMG_4859.mov"
    if not video.exists():
        pytest.skip("no local/IMG_4859.mov")
    return process_video(
        video,
        tmp_path_factory.mktemp("4859"),
        Settings(),
        source_name=video.name,
        checksum="86c76b86",
        uploaded_at=datetime.now(UTC),
    )


def _grades_by_impact(text: str) -> dict[float, str]:
    """Each swing's Grade cell from the session.md swing table, keyed by its impact time."""
    rows = [r for r in text.split("## Sim")[0].splitlines() if r.startswith("| swing-")]
    cells = [[c.strip() for c in r.strip().strip("|").split("|")] for r in rows]
    return {_video_seconds(c[1]): c[6] for c in cells}


def _grade_at(grades: dict[float, str], impact: float) -> str:
    return next(g for t, g in grades.items() if abs(t - impact) <= 1.0)


@needs_sim_labels
def test_the_sim_session_grades_by_smash(session_4859):
    text = (session_4859.session_dir / "session.md").read_text()
    assert "graded by sim smash factor" in text
    grades = _grades_by_impact(text)
    print(grades)
    # the two strikes the owner called poor, then the seven after the hinge change
    assert _grade_at(grades, 8.47) == "poor" and _grade_at(grades, 230.51) == "poor"
    good = (260.29, 305.69, 344.31, 382.06, 409.9, 449.11, 484.88)
    assert all(_grade_at(grades, t) == "good" for t in good)
    assert _grade_at(grades, 137.02) == ""  # hit a ball the sim did not register


def _video_seconds(text: str) -> float:
    """Seconds from a video time as session.md shows it: 24.45s or 1:05.8."""
    minutes, _, seconds = text.removesuffix("s").rpartition(":")
    return int(minutes or 0) * 60 + float(seconds)


@needs_sim_labels
def test_sim_session_matches_the_labels(tmp_path):
    import yaml

    videos = yaml.safe_load(SIM_LABELS.read_text())["videos"]
    entry = next(v for v in videos if v["path"] == "IMG_4761.MOV")
    video = LOCAL / entry["path"]
    result = process_video(
        video,
        tmp_path,
        Settings(),
        source_name=video.name,
        checksum="4761",
        uploaded_at=datetime.now(UTC),
    )
    text = (result.session_dir / "session.md").read_text()
    assert "## Sim" in text, "no readout panel found"
    print(text.split("## Sim")[1].split("## Timing")[0])
    swing_rows = text.split("## Sim")[0].splitlines()
    impacts = {
        row.split(" | ")[0].removeprefix("| "): _video_seconds(row.split(" | ")[1])
        for row in swing_rows
        if row.startswith("| swing-")
    }
    wrong = blank = 0
    for shot in entry["shots"]:
        impact = float(shot.pop("impact"))
        swing = next((s for s, t in impacts.items() if abs(t - impact) <= 1.0), None)
        assert swing, f"no swing within 1s of the shot at {impact}s"
        fields = json.loads((result.session_dir / swing / "sim.json").read_text())["fields"]
        print(f"{impact}s is {swing} at {impacts[swing]}s")
        for field, label in shot.items():
            read = fields[field]["text"]
            if read != str(label):
                print(f"  {field}: read {read}, label {label}")
                wrong += read is not None
                blank += read is None
    assert wrong == 0 and blank <= 1


@needs_sim_labels
def test_takeaway_hands_are_at_the_belt_on_the_labeled_sim_shots():
    import yaml

    video = LOCAL / "IMG_4859.mov"
    if not video.exists():
        pytest.skip("no local/IMG_4859.mov")
    videos = yaml.safe_load(SIM_LABELS.read_text())["videos"]
    shots = [float(s["impact"]) for v in videos if v["path"] == video.name for s in v["shots"]]
    cfg = Settings()
    detection = detect_video(video, probe(video), cfg)
    heights = {}
    for shot in shots:
        swing = next((s for s in detection.swings if abs(s.impact_s - shot) <= 1.0), None)
        assert swing is not None, f"no swing within 1s of the shot at {shot}s"
        p = pick_positions(
            swing.track,
            swing.impact_s,
            cfg.still_speed,
            cfg.transition_s,
            cfg.follow_through_s,
            cfg.takeaway_before_top_s,
            cfg.takeaway_belt_fraction,
        )
        i = int(np.argmin(np.abs(swing.track.times - p.takeaway_s)))
        below = swing.track.hands_below_belt(cfg.takeaway_belt_fraction)[i]
        heights[shot] = round(float(below / swing.track.leg_length()), 3)
    print(heights)
    assert len(heights) == len(shots) == 12
    # The takeaway is the last sample to rise through the belt line, so this checks that the
    # rule fired on every registered shot and that no sample jumped far past the line.
    assert all(-0.15 <= h <= 0.05 for h in heights.values())


@needs_sim_labels
def test_the_sim_session_keeps_the_shots_that_changed_the_screen():
    import yaml

    video = LOCAL / "IMG_4859.mov"
    if not video.exists():
        pytest.skip("no local/IMG_4859.mov")
    videos = yaml.safe_load(SIM_LABELS.read_text())["videos"]
    shots = [float(s["impact"]) for v in videos if v["path"] == video.name for s in v["shots"]]
    detection = detect_video(video, probe(video), Settings())
    impacts = [s.impact_s for s in detection.swings]
    print(sorted(round(t, 2) for t in impacts))
    print({round(r.time_s, 1): r.reason for r in detection.rejected})

    def found(t: float) -> bool:
        return any(abs(impact - t) <= 0.5 for impact in impacts)

    assert all(found(shot) for shot in shots)  # the 12 registered shots stay
    # registered on the sim, with a faster-handed practice swing within 8s after each
    assert found(36.07) and found(160.9)
    # launched no ball right after a real shot; the screen did not change for them
    assert not found(39.36) and not found(168.5)


@pytest.mark.skipif(not (LOCAL / "dtl-IMG_4628.MOV").exists(), reason="no local video")
@pytest.mark.parametrize("rotation", [0, 90, 180])
def test_a_video_saved_with_the_wrong_rotation_finds_the_same_swings(tmp_path, rotation):
    def cut(name: str, rotation: int) -> list[float]:
        path = tmp_path / name
        cmd = ["ffmpeg", "-v", "error", "-display_rotation", str(rotation), "-t", "60", "-i"]
        cmd += [str(LOCAL / "dtl-IMG_4628.MOV"), "-map", "0:v:0", "-map", "0:a:0", "-c", "copy"]
        subprocess.run([*cmd, str(path)], check=True)
        return detected_impacts(path, Settings())

    right = cut("right.mov", -90)
    assert len(right) == 2
    assert cut("wrong.mov", rotation) == pytest.approx(right, abs=0.05)
