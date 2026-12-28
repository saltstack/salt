import pytest

import salt.utils.find

pytestmark = [
    pytest.mark.skip_on_windows(reason="Creating symlinks requires extra privileges"),
]


@pytest.fixture
def tree(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("outside contents")
    root = tmp_path / "root"
    root.mkdir()
    (root / "file").write_text("hello")
    (root / "dir").mkdir()
    (root / "link_to_file").symlink_to(outside)
    (root / "link_to_dir").symlink_to("dir")
    (root / "broken_link").symlink_to("missing")
    return root


def _find(path, **options):
    return list(salt.utils.find.find(str(path), {"mindepth": 1, **options}))


def _names(path, **options):
    return sorted(_find(path, print="name", **options))


def test_print_type_reports_symlinks(tree):
    """
    A symlink is reported as a symlink whether or not its target exists
    """
    assert dict(_find(tree, print="name,type")) == {
        "file": "f",
        "dir": "d",
        "link_to_file": "l",
        "link_to_dir": "l",
        "broken_link": "l",
    }


@pytest.mark.parametrize(
    "ftype, expected",
    [
        ("f", ["file"]),
        ("d", ["dir"]),
        ("l", ["broken_link", "link_to_dir", "link_to_file"]),
        ("fl", ["broken_link", "file", "link_to_dir", "link_to_file"]),
    ],
)
def test_type_criterion_does_not_follow_symlinks(tree, ftype, expected):
    assert _names(tree, type=ftype) == expected


def test_type_of_symlink_given_as_path(tree):
    link = tree / "link_to_file"
    assert list(salt.utils.find.find(str(link), {"print": "type"})) == ["l"]
    assert not list(salt.utils.find.find(str(link), {"type": "f"}))


@pytest.mark.parametrize(
    "ftype, remaining",
    [
        ("f", ["broken_link", "dir", "link_to_dir", "link_to_file"]),
        ("l", ["dir", "file"]),
    ],
)
def test_delete_does_not_follow_symlinks(tree, ftype, remaining):
    _find(tree, delete=ftype)
    assert sorted(path.name for path in tree.iterdir()) == remaining
    assert (tree.parent / "outside.txt").exists()


def test_other_options_follow_symlinks(tree):
    """
    Everything except the file type still describes the target of a symlink
    """
    size = len("outside contents")
    assert _names(tree, grep="outside") == ["link_to_file"]
    assert _find(tree, name="link_to_file", size=str(size), print="size,type") == [
        [size, "l"]
    ]
