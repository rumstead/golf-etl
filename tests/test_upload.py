import json
import os
import threading
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from golf_etl.club import CLUBS, from_name
from golf_etl.config import Settings
from golf_etl.upload import (
    finish_upload,
    hook_response,
    make_server,
    status,
    sweep_uploads,
)

NOW = datetime(2026, 10, 17, 12, 0, tzinfo=UTC)
TTL = timedelta(hours=24)


def add_upload(
    upload_dir, uid, data, size, filename="IMG_4601.MOV", age=timedelta(hours=1), club=None
):
    """A tusd filestore upload: the data file <id> and its <id>.info."""
    upload_dir.mkdir(parents=True, exist_ok=True)
    path = upload_dir / uid
    path.write_bytes(data)
    info = {
        "ID": uid,
        "Size": size,
        "Offset": len(data),
        "MetaData": {"filename": filename, "filetype": "video/quicktime"}
        | ({"club": club} if club else {}),
        "Storage": {
            "Type": "filestore",
            "Path": str(path),
            "InfoPath": str(upload_dir / f"{uid}.info"),
        },
    }
    (upload_dir / f"{uid}.info").write_text(json.dumps(info))
    mtime = (NOW - age).timestamp()
    os.utime(path, (mtime, mtime))
    return path


@pytest.fixture
def dirs(tmp_path):
    return tmp_path / "uploads", tmp_path / "inbox"


def test_finished_upload_moves_into_the_inbox_under_its_name(dirs):
    uploads, inbox = dirs
    upload = add_upload(uploads, "abc", b"video", 5)
    assert finish_upload(upload, "IMG_4601.MOV", inbox) == inbox / "IMG_4601.MOV"
    assert (inbox / "IMG_4601.MOV").read_bytes() == b"video"
    assert not upload.exists()
    assert not (uploads / "abc.info").exists()


def test_finished_upload_with_a_taken_name_gets_a_suffix(dirs):
    uploads, inbox = dirs
    inbox.mkdir()
    (inbox / "IMG_4601.MOV").write_bytes(b"first")
    second = add_upload(uploads, "b", b"second", 6)
    assert finish_upload(second, "IMG_4601.MOV", inbox) == inbox / "IMG_4601-2.MOV"
    third = add_upload(uploads, "c", b"third", 5)
    assert finish_upload(third, "IMG_4601.MOV", inbox) == inbox / "IMG_4601-3.MOV"
    assert (inbox / "IMG_4601.MOV").read_bytes() == b"first"
    assert (inbox / "IMG_4601-2.MOV").read_bytes() == b"second"


def test_finished_upload_carries_its_club_in_the_name(dirs):
    uploads, inbox = dirs
    first = add_upload(uploads, "a", b"one", 3)
    assert finish_upload(first, "IMG_4881.MOV", inbox, "mixed") == inbox / "IMG_4881.mixed.MOV"
    second = add_upload(uploads, "b", b"two", 3)
    taken = inbox / "IMG_4881-2.mixed.MOV"
    assert finish_upload(second, "IMG_4881.MOV", inbox, "mixed") == taken


def test_finished_upload_of_a_7_iron_has_no_tag(dirs):
    uploads, inbox = dirs
    upload = add_upload(uploads, "a", b"one", 3)
    assert finish_upload(upload, "IMG_4881.MOV", inbox, "7iron") == inbox / "IMG_4881.MOV"


def test_finished_upload_name_cannot_leave_the_inbox(dirs):
    uploads, inbox = dirs
    for uid, name, expected in [
        ("a", "../../etc/x.mov", "x.mov"),
        ("b", "", "upload.mov"),
        ("c", ".hidden.mov", "hidden.mov"),
        ("d", "..\\x\x00\x1f.mov", "x-2.mov"),
    ]:
        upload = add_upload(uploads, uid, b"v", 1)
        assert finish_upload(upload, name, inbox) == inbox / expected
    names = sorted(p.name for p in inbox.iterdir())
    assert names == ["hidden.mov", "upload.mov", "x-2.mov", "x.mov"]


def test_finished_upload_name_is_capped_and_keeps_its_suffix(dirs):
    uploads, inbox = dirs
    for uid, name, suffix in [
        ("a", "a" * 300 + ".MOV", ".MOV"),
        ("b", "\u00e9" * 200 + ".mov", ".mov"),
    ]:
        dest = finish_upload(add_upload(uploads, uid, b"v", 1), name, inbox)
        assert len(dest.name.encode()) <= 200
        assert dest.name.endswith(suffix)
        assert dest.read_bytes() == b"v"


def test_finished_upload_always_has_a_video_suffix(dirs):
    uploads, inbox = dirs
    assert finish_upload(add_upload(uploads, "a", b"v", 1), "..mov", inbox) == inbox / "mov.mov"


def test_finished_upload_name_is_taken_while_processing_or_failed(tmp_path):
    uploads, inbox = tmp_path / "uploads", tmp_path / "inbox"
    for folder, name in [("processing", "IMG_4601.MOV"), ("failed", "IMG_4602.MOV")]:
        (tmp_path / folder).mkdir()
        (tmp_path / folder / name).write_bytes(b"older")
    first = finish_upload(add_upload(uploads, "a", b"v", 1), "IMG_4601.MOV", inbox)
    second = finish_upload(add_upload(uploads, "b", b"v", 1), "IMG_4602.MOV", inbox)
    assert (first, second) == (inbox / "IMG_4601-2.MOV", inbox / "IMG_4602-2.MOV")


def test_finishing_an_upload_twice_is_quiet(dirs):
    uploads, inbox = dirs
    upload = add_upload(uploads, "abc", b"video", 5)
    finish_upload(upload, "IMG_4601.MOV", inbox)
    assert finish_upload(upload, "IMG_4601.MOV", inbox) is None
    assert [p.name for p in inbox.iterdir()] == ["IMG_4601.MOV"]


def test_sweep_moves_a_complete_upload_whose_hook_was_missed(dirs):
    uploads, inbox = dirs
    add_upload(uploads, "abc", b"video", 5)
    assert sweep_uploads(uploads, inbox, NOW, TTL) == ["IMG_4601.MOV"]
    assert (inbox / "IMG_4601.MOV").read_bytes() == b"video"
    assert list(uploads.iterdir()) == []


def test_sweep_keeps_the_club_of_an_upload_whose_hook_was_missed(dirs):
    uploads, inbox = dirs
    add_upload(uploads, "abc", b"video", 5, filename="IMG_4881.MOV", club="driver")
    sweep_uploads(uploads, inbox, NOW, TTL)
    assert (inbox / "IMG_4881.driver.MOV").read_bytes() == b"video"


def test_sweep_moves_the_other_uploads_when_one_fails(dirs, monkeypatch):
    uploads, inbox = dirs
    add_upload(uploads, "a", b"video", 5, filename="IMG_1.MOV")
    add_upload(uploads, "b", b"video", 5, filename="IMG_2.MOV")
    replace = os.replace

    def failing_replace(src, dst):
        if Path(src).name == "a":
            raise OSError(36, "File name too long")
        replace(src, dst)

    monkeypatch.setattr("golf_etl.upload.os.replace", failing_replace)
    assert sweep_uploads(uploads, inbox, NOW, TTL) == ["IMG_2.MOV"]
    assert (uploads / "a").exists()
    assert (inbox / "IMG_2.MOV").exists()


def test_sweep_deletes_an_unfinished_upload_after_the_ttl(dirs):
    uploads, inbox = dirs
    add_upload(uploads, "abc", b"vid", 5, age=timedelta(hours=25))
    assert sweep_uploads(uploads, inbox, NOW, TTL) == ["IMG_4601.MOV"]
    assert list(uploads.iterdir()) == []
    assert not inbox.exists()


def test_sweep_keeps_a_young_unfinished_upload(dirs):
    uploads, inbox = dirs
    add_upload(uploads, "abc", b"vid", 5, age=timedelta(hours=1))
    assert sweep_uploads(uploads, inbox, NOW, TTL) == []
    assert sorted(p.name for p in uploads.iterdir()) == ["abc", "abc.info"]


def test_sweep_keeps_an_old_upload_that_is_still_locked(dirs):
    uploads, inbox = dirs
    add_upload(uploads, "abc", b"vid", 5, age=timedelta(hours=25))
    (uploads / "abc.lock").write_text("")
    assert sweep_uploads(uploads, inbox, NOW, TTL) == []
    assert sorted(p.name for p in uploads.iterdir()) == ["abc", "abc.info", "abc.lock"]


def test_status_lists_uploading_waiting_and_recent(tmp_path):
    uploads = tmp_path / "uploads"
    add_upload(uploads, "abc", b"vid", 10, filename="IMG_2.MOV")
    (tmp_path / "inbox").mkdir()
    (tmp_path / "inbox" / "IMG_1.MOV").write_bytes(b"video")
    (tmp_path / "inbox" / "strike.jpg").write_bytes(b"jpg")
    (tmp_path / "processing").mkdir()
    (tmp_path / "processing" / "IMG_0.MOV").write_bytes(b"claimed")
    recent = {
        "name": "IMG_0.MOV",
        "sha256": "f" * 64,
        "status": "processing",
        "updated": NOW.isoformat(),
    }
    (tmp_path / ".golf-etl").mkdir()
    (tmp_path / ".golf-etl" / "state.json").write_text(
        json.dumps({"attempts": {}, "recent": [recent]})
    )
    assert status(tmp_path, uploads) == {
        "uploading": [{"name": "IMG_2.MOV", "offset": 3, "size": 10}],
        "waiting": [{"name": "IMG_1.MOV", "size": 5}],
        "recent": [recent],
    }


def test_status_of_an_empty_volume(tmp_path):
    assert status(tmp_path, tmp_path / "uploads") == {"uploading": [], "waiting": [], "recent": []}


def test_pre_create_hook_rejects_non_videos():
    payload = {"Type": "pre-create", "Event": {"Upload": {"MetaData": {"filename": "a.zip"}}}}
    assert hook_response(payload, Settings()) == {
        "RejectUpload": True,
        "HTTPResponse": {"StatusCode": 400, "Body": "only videos"},
    }


@pytest.mark.parametrize("filename", ["..mov", "a\\.mov", ""])
def test_pre_create_hook_rejects_names_that_would_land_without_a_video_suffix(filename):
    payload = {"Type": "pre-create", "Event": {"Upload": {"MetaData": {"filename": filename}}}}
    assert hook_response(payload, Settings())["RejectUpload"] is True


def test_pre_create_hook_rejects_an_unknown_club():
    meta = {"filename": "IMG_1.MOV", "club": "putter"}
    payload = {"Type": "pre-create", "Event": {"Upload": {"MetaData": meta}}}
    assert hook_response(payload, Settings())["HTTPResponse"]["Body"] == "unknown club"


def test_pre_create_hook_accepts_videos():
    payload = {"Type": "pre-create", "Event": {"Upload": {"MetaData": {"filename": "IMG_1.MOV"}}}}
    assert hook_response(payload, Settings()) == {}


def post_finish(path, filename="IMG_4601.MOV", club=None):
    return {
        "Type": "post-finish",
        "Event": {
            "Upload": {
                "ID": path.name,
                "Size": 5,
                "Offset": 5,
                "MetaData": {"filename": filename, "filetype": "video/quicktime"}
                | ({"club": club} if club else {}),
                "Storage": {"Type": "filestore", "Path": str(path), "InfoPath": f"{path}.info"},
            },
            "HTTPRequest": {"Method": "PATCH", "URI": f"/files/{path.name}"},
        },
    }


def test_post_finish_hook_moves_the_upload(tmp_path):
    cfg = Settings(inbox_root=str(tmp_path), upload_dir=str(tmp_path / "uploads"))
    upload = add_upload(tmp_path / "uploads", "abc", b"video", 5)
    assert hook_response(post_finish(upload), cfg) == {}
    assert (tmp_path / "inbox" / "IMG_4601.MOV").read_bytes() == b"video"
    assert not upload.exists()


def test_post_finish_hook_tags_the_club(tmp_path):
    cfg = Settings(inbox_root=str(tmp_path), upload_dir=str(tmp_path / "uploads"))
    upload = add_upload(tmp_path / "uploads", "abc", b"video", 5)
    hook_response(post_finish(upload, club="mixed"), cfg)
    assert (tmp_path / "inbox" / "IMG_4601.mixed.MOV").read_bytes() == b"video"


def test_post_finish_hook_ignores_files_outside_the_upload_dir(tmp_path):
    cfg = Settings(inbox_root=str(tmp_path), upload_dir=str(tmp_path / "uploads"))
    other = add_upload(tmp_path / "elsewhere", "abc", b"video", 5)
    assert hook_response(post_finish(other), cfg) == {}
    assert other.exists()
    assert not (tmp_path / "inbox").exists()


def test_server_serves_the_page_status_and_hooks(tmp_path):
    cfg = Settings(inbox_root=str(tmp_path), upload_dir=str(tmp_path / "uploads"), upload_port=0)
    server = make_server(cfg)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with urllib.request.urlopen(f"{base}/") as resp:
            assert resp.headers["Content-Type"].startswith("text/html")
            assert "tus.Upload" in resp.read().decode()
        with urllib.request.urlopen(f"{base}/status") as resp:
            assert set(json.load(resp)) == {"uploading", "waiting", "recent"}
        hook = urllib.request.Request(
            f"{base}/hooks",
            data=json.dumps({"Type": "post-create", "Event": {"Upload": {}}}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(hook) as resp:
            assert json.load(resp) == {}
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(f"{base}/nope")
        assert exc.value.code == 404
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("tag", list(CLUBS))
def test_the_picked_club_survives_the_inbox_name(dirs, tag):
    uploads, inbox = dirs
    upload = add_upload(uploads, "abc", b"video", 5)
    assert from_name(finish_upload(upload, "IMG_4881.MOV", inbox, tag).name) == (
        "IMG_4881.MOV",
        CLUBS[tag],
    )
