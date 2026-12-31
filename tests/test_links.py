from __future__ import annotations

import pytest

from zotero_nb_mcp.links import find_page_links, page_key


@pytest.mark.parametrize(
    ("note", "expected"),
    [
        # At least half of the note is an address.
        ("Code: https://github.com/sfujim/BCQ", ["https://github.com/sfujim/BCQ"]),
        ("www.cs.ucr.edu/~eamonn/data/", ["https://www.cs.ucr.edu/~eamonn/data/"]),
        (
            "Comment: Videos: sites.google.com/view/sac Code: github.com/haarnoja/sac",
            ["https://sites.google.com/view/sac", "https://github.com/haarnoja/sac"],
        ),
        ("##### Other\n\nCode at https://github.com/a/b", ["https://github.com/a/b"]),
        # A label right before the address is enough, however long the note is.
        (
            "Comment: NeurIPS 2021 (spotlight). Project page and code at: https://t.github.io/",
            ["https://t.github.io/"],
        ),
        (
            "31 pages, 4 figures, 2 tables. Code for reproducing our experiments is available "
            "at: https://github.com/pnnl/deps. Under review at a conference this year.",
            ["https://github.com/pnnl/deps"],
        ),
        (
            "9 pages without references, 17 figures, 25 pages in total. "
            r"Project website with code: \url{https://alm.github.io/}",
            ["https://alm.github.io/"],
        ),
        (
            "A long remark about the method and its limits. [Project page](https://x.org/p) here.",
            ["https://x.org/p"],
        ),
        # Repeats, punctuation, and brackets.
        ("https://x.org/a, http://www.x.org/a/ (https://x.org/b).", None),
        ("https://en.wikipedia.org/wiki/Ore_(rock)", ["https://en.wikipedia.org/wiki/Ore_(rock)"]),
        ("(*https://github.com/a/b*)", ["https://github.com/a/b"]),
        ("[Page](https://x.org/Ore_(rock)/details)", ["https://x.org/Ore_(rock)/details"]),
        ("[Page](https://x.org/Ore_(rock))", ["https://x.org/Ore_(rock)"]),
        ("[Page](HTTPS://x.org/Ore_(rock)/details)", ["HTTPS://x.org/Ore_(rock)/details"]),
        (
            "A long remark about the method and its limits. Code: <https://x.org/p> and more text.",
            ["https://x.org/p"],
        ),
        ("https://8.8.8.8/x", ["https://8.8.8.8/x"]),
    ],
)
def test_finds_page_links(note: str, expected: list[str] | None) -> None:
    assert find_page_links(note) == (expected or ["https://x.org/a", "https://x.org/b"])


@pytest.mark.parametrize(
    "note",
    [
        "Accepted at Robotics: Science and Systems 2018 (http://www.roboticsconference.org)",
        "Factors explained in bullet points: 1. Codebase: one codebase per… https://t.co/671RlH7",
        "Author email: paul@nist.gov",
        "IntelliSense.io poster presentation",
        "https://doi.org/10.1007/s10107-004-0559-y",
        "https://arxiv.org/abs/1810.06339",
        "https://doi.org./10.1007/s10107-004-0559-y",
        # Only this computer or its network can open these.
        "Code: http://localhost:8080/x",
        "Code: http://localhost./x",
        "Code: http://sub.localhost/x",
        "Code: http://intranet.local/x",
        "Code: http://wiki.corp.internal/x",
        "Code: http://127.0.0.1:23119/api/users/0/items",
        "Code: http://2130706433/x",
        "Code: http://169.254.169.254/latest/meta-data/",
        "Code: http://192.168.1.1/admin",
        "Code: http://[::1]/x",
        "Code: https://user:secret@example.org/x",
        "Code: https://[bad/x",
        "Code: https://example.org/" + "x" * 400,
        "",
    ],
)
def test_ignores_other_addresses(note: str) -> None:
    assert find_page_links(note) == []


def test_page_key_identifies_the_same_page() -> None:
    same = {
        "https://GitHub.com/a/B",
        "http://www.github.com/a/B/",
        "github.com/a/B — linked from smith2021",
    }
    assert {page_key(value) for value in same} == {"github.com/a/B"}
    assert page_key("https://youtube.com/watch?v=aB") != page_key("https://youtube.com/watch?v=ab")
    for mark in "?#":
        assert page_key(f"https://Example.org{mark}id=AbC") == f"example.org{mark}id=AbC"
    assert page_key("") == ""
