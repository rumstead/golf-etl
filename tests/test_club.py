import re
from importlib.resources import files

import pytest

from golf_etl.club import CLUBS, from_name


@pytest.mark.parametrize(
    ("name", "source", "club"),
    [
        ("IMG_4881.MOV", "IMG_4881.MOV", "7 iron"),
        ("IMG_4881.mixed.MOV", "IMG_4881.MOV", "mixed"),
        ("IMG_4881-2.driver.mov", "IMG_4881-2.mov", "driver"),
        ("IMG_4881.putter.MOV", "IMG_4881.putter.MOV", "7 iron"),
        ("IMG_4881.7iron.MOV", "IMG_4881.7iron.MOV", "7 iron"),
        ("IMG_4881.3hybrid.MOV", "IMG_4881.MOV", "3 hybrid"),
        ("IMG_4881-2.pw.mov", "IMG_4881-2.mov", "pitching wedge"),
        ("range.day.MOV", "range.day.MOV", "7 iron"),
    ],
)
def test_club_comes_off_the_inbox_name(name, source, club):
    assert from_name(name) == (source, club)


def test_the_upload_page_offers_every_club():
    page = files("golf_etl").joinpath("upload_page/index.html").read_text()
    options = re.findall(r'<option value="(\w+)"( selected)?>([^<]+)</option>', page)
    assert [(tag, name.lower()) for tag, _, name in options] == list(CLUBS.items())
    assert [tag for tag, selected, _ in options if selected] == ["7iron"]
    assert len(CLUBS) == 22
