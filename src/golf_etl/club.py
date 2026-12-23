"""The club a session was hit with. The golfer picks it on the upload page, and it rides into
the inbox as a tag in the video's file name (`IMG_4881.mixed.MOV`), so it follows the video
through every move the poller makes. A name without a tag is a 7 iron."""

from pathlib import PurePosixPath

DEFAULT = "7 iron"
# the upload page's value, which is also the tag in the inbox file name, to the club, in page order
CLUBS = {
    "driver": "driver",
    "3wood": "3 wood",
    "5wood": "5 wood",
    "7wood": "7 wood",
    "2hybrid": "2 hybrid",
    "3hybrid": "3 hybrid",
    "4hybrid": "4 hybrid",
    "5hybrid": "5 hybrid",
    "6hybrid": "6 hybrid",
    "2iron": "2 iron",
    "3iron": "3 iron",
    "4iron": "4 iron",
    "5iron": "5 iron",
    "6iron": "6 iron",
    "7iron": DEFAULT,
    "8iron": "8 iron",
    "9iron": "9 iron",
    "pw": "pitching wedge",
    "gw": "gap wedge",
    "sw": "sand wedge",
    "lw": "lob wedge",
    "mixed": "mixed",
}


def from_name(name: str) -> tuple[str, str]:
    """The source name without its club tag, and the club."""
    path = PurePosixPath(name)
    stem = PurePosixPath(path.stem)
    tag = stem.suffix.removeprefix(".")
    if tag in CLUBS and tag != "7iron":
        return stem.stem + path.suffix, CLUBS[tag]
    return name, DEFAULT
