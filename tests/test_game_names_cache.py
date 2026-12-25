"""Cached game text must give the same names as reading the game, or not be used at all."""

from __future__ import annotations

import errno
import os
import subprocess
import sys
from pathlib import Path

import pytest

from stellaris_companion import game_names, stored_names
from stellaris_companion.game_install import GameInstall
from stellaris_companion.game_names import GameNames
from stellaris_companion.stored_names import stored_name

ROOT = Path(__file__).resolve().parents[1]


def write_text(content_dir: Path, entries: dict[str, str], name: str = "names") -> Path:
    path = content_dir / "localisation" / f"{name}_l_english.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = "".join(f' {key}:0 "{text}"\n' for key, text in entries.items())
    path.write_text(f"l_english:\n{lines}", encoding="utf-8-sig")
    return path


@pytest.fixture
def cache_dir(tmp_path, monkeypatch) -> Path:
    folder = tmp_path / "cache"
    monkeypatch.setenv("STELLARIS_GAME_NAMES_CACHE_DIR", str(folder))
    return folder


@pytest.fixture
def install(tmp_path, cache_dir) -> GameInstall:
    """A game and two mods that both rename ``shared``."""
    write_text(tmp_path / "game", {f"key_{i}": f"Name {i}" for i in range(200)})
    write_text(tmp_path / "game", {"wörld": "Weltraum 宇宙", "shared": "Game"}, "more")
    mods = (tmp_path / "mod_a", tmp_path / "mod_b")
    for mod in mods:
        write_text(mod, {"shared": mod.name, mod.name: "Only here", "both": "$shared$ Fleet"})
    return GameInstall(game_dir=tmp_path / "game", version="v1", mod_dirs=mods)


def uncached(install: GameInstall) -> dict[str, str]:
    entries: dict[str, str] = {}
    for folder in install.content_dirs:
        game_names._read_localisation_into(folder, install.language, entries, max_length=160)
    return entries


def read(install: GameInstall) -> tuple[GameNames, bool]:
    """The names of ``install`` and whether they came from the cache, checked against its text."""
    names = GameNames.from_install(install)
    fresh = GameNames(uncached(install))
    assert len(names) == len(fresh)
    for key in [*fresh._entries, "key_200", "mod_a", "mod_b", ""]:
        assert names._entries.get(key) == fresh._entries.get(key)
        assert names.name(key) == fresh.name(key)
    return names, not isinstance(names._entries, dict)


def test_the_second_read_comes_from_the_cache_with_every_name_the_same(install) -> None:
    assert read(install)[1] is False
    names, from_cache = read(install)

    assert from_cache is True
    assert names.name("both") == "mod_b Fleet"
    assert names.name("wörld") == "Weltraum 宇宙"
    # A damaged save can hold anything where a key belongs.
    assert names._entries.get(None) is None
    assert names._entries.get("\ud800") is None


def edit(install: GameInstall) -> GameInstall:
    write_text(install.mod_dirs[1], {"shared": "Edited"})
    return install


def edit_game(install: GameInstall) -> GameInstall:
    write_text(install.game_dir, {"key_1": "Patched"})
    return install


def edit_keeping_the_size(install: GameInstall) -> GameInstall:
    path = install.game_dir / "localisation" / "more_l_english.yml"
    before = path.stat()
    path.write_bytes(path.read_bytes().replace(b"Game", b"Gane"))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000))
    return install


def add(install: GameInstall) -> GameInstall:
    write_text(install.mod_dirs[0], {"key_2": "Added"}, "added")
    return install


def remove(install: GameInstall) -> GameInstall:
    (install.game_dir / "localisation" / "more_l_english.yml").unlink()
    return install


def with_mods(install: GameInstall, *mods: Path) -> GameInstall:
    return GameInstall(game_dir=install.game_dir, version=install.version, mod_dirs=mods)


@pytest.mark.parametrize(
    "change",
    [
        edit,
        edit_game,
        edit_keeping_the_size,
        add,
        remove,
        lambda install: with_mods(install, *reversed(install.mod_dirs)),
        lambda install: with_mods(install, install.mod_dirs[0]),
        lambda install: with_mods(install),
    ],
    ids=["edit", "edit-game", "same-size", "add", "remove", "reorder", "disable", "no-mods"],
)
def test_a_changed_game_or_mod_is_read_again(install, change) -> None:
    read(install)
    changed = change(install)

    assert read(changed)[1] is False
    assert read(changed)[1] is True


def test_another_mod_order_is_never_taken_from_the_same_file(install, monkeypatch, tmp_path):
    monkeypatch.setattr(game_names, "_install_cache_path", lambda install: tmp_path / "one.json")
    read(install)

    assert read(with_mods(install, *reversed(install.mod_dirs)))[1] is False


def test_another_app_build_reads_the_game_again(install, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "stellaris-backend"))
    # Without the stamp the build is unknown, so nothing is cached.
    assert [read(install)[1] for _ in range(2)] == [False, False]

    stamp = tmp_path / "build-info.json"
    stamp.write_text('{"app_version": "1.0.0"}')
    assert [read(install)[1] for _ in range(2)] == [False, True]
    stamp.write_text('{"app_version": "1.0.1"}')
    assert [read(install)[1] for _ in range(2)] == [False, True]


def test_a_damaged_cache_file_is_replaced(install, cache_dir) -> None:
    read(install)
    (path,) = cache_dir.iterdir()
    good = path.read_bytes()
    size = len(good)
    header = good.index(b"\n") + 1
    cuts = {0, 1, header - 1, header, header + 1, size // 2, size - 9, size - 8, size - 1}
    damaged = [good[:cut] for cut in cuts]
    damaged += [good[:cut].ljust(size, b"\0") for cut in cuts]
    damaged += [
        good[:at] + bytes([good[at] ^ 1]) + good[at + 1 :] for at in range(0, size, size // 97)
    ]
    damaged += [good + b"\n", good + good, b"{}", b'{"entries": {"key_1": "Wrong"}}']

    for content in damaged:
        path.write_bytes(content)
        assert read(install)[1] is False
        assert path.read_bytes() == good


def test_a_disk_that_cannot_be_written_only_means_no_cache(install, cache_dir, monkeypatch) -> None:
    cache_dir.write_text("not a folder")
    assert read(install)[1] is False
    cache_dir.unlink()

    def refuse(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(game_names.os, "replace", refuse)
        assert read(install)[1] is False
        assert list(cache_dir.iterdir()) == []
    with monkeypatch.context() as patch:
        patch.setattr(game_names.tempfile, "mkstemp", refuse)
        assert read(install)[1] is False
    assert [read(install)[1] for _ in range(2)] == [False, True]


def test_processes_sharing_a_cache_all_get_every_name(install, cache_dir) -> None:
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from stellaris_companion.game_install import GameInstall\n"
        "from stellaris_companion.game_names import GameNames\n"
        "game, *mods = map(Path, sys.argv[1:])\n"
        "for _ in range(40):\n"
        "    install = GameInstall(game_dir=game, version='v1', mod_dirs=tuple(mods))\n"
        "    names = GameNames.from_install(install)\n"
        "    assert [names.name(f'key_{i}') for i in range(200)]"
        " == [f'Name {i}' for i in range(200)]\n"
        "    assert names.name('both') == 'mod_b Fleet'\n"
        "    for path in Path(sys.argv[1]).parent.glob('cache/*.json'):\n"
        "        try:\n"
        "            path.unlink()\n"
        "        except OSError:\n"
        "            pass\n"
    )
    command = [sys.executable, "-c", script, *map(str, install.content_dirs)]
    running = [
        subprocess.Popen(command, cwd=ROOT, stderr=subprocess.PIPE, text=True) for _ in range(3)
    ]
    for process in running:
        _, errors = process.communicate(timeout=120)
        assert process.returncode == 0, errors
    read(install)
    assert read(install)[1] is True
    assert [path.suffix for path in cache_dir.iterdir()] == [".json"]


def test_files_load_in_the_order_the_game_uses(tmp_path) -> None:
    root = tmp_path / "localisation"
    for name in (
        "b_l_english.yml",
        "sub/A_l_english.yml",
        "sub/a_l_english.yml.bak",
        "a_l_german.yml",
        "replace/deep/0_l_english.yml",
        "replaced/c_l_english.yml",
        "sub/replace/00_L_ENGLISH.yml",
    ):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("l_english:\n")
    (root / "folder_l_english.yml").mkdir()

    found = game_names._iter_localisation_files(tmp_path, "english")

    assert [path.relative_to(root).as_posix() for path in found] == [
        "sub/A_l_english.yml",
        "b_l_english.yml",
        "replaced/c_l_english.yml",
        "sub/replace/00_L_ENGLISH.yml",
        "replace/deep/0_l_english.yml",
    ]


@pytest.mark.parametrize(
    ("written", "text"),
    [
        (r"plain", r"plain"),
        (r"a \" # b", r"a \" # b"),
        (r"a \\" + '" # "b', r"a \\"),
        (r"a \\\" # b", r"a \\\" # b"),
        ('a "b" c', 'a "b" c'),
        ("ends in \\", "ends in \\"),
    ],
)
def test_the_quote_that_ends_a_text_is_found(written, text) -> None:
    assert list(game_names._iter_localisation_entries(f' key:0 "{written}"')) == [("key", text)]


def test_a_repeated_stored_name_is_built_once_for_each_set_of_names(monkeypatch) -> None:
    builds = []
    build = stored_names._build_name
    monkeypatch.setattr(
        stored_names, "_build_name", lambda *args: builds.append(args) or build(*args)
    )

    def ship(number: object) -> dict:
        return {"key": "FMT", "variables": [{"key": "N", "value": {"key": number}}]}

    english, german = GameNames({"FMT": "Ship $N$"}), GameNames({"FMT": "Schiff $N$"})

    assert [stored_name(ship("1"), english) for _ in range(3)] == ["Ship 1"] * 3
    assert [stored_name("MISSING", english) for _ in range(3)] == [None] * 3
    assert len(builds) == 2
    assert stored_name(ship("2"), english) == "Ship 2"
    # A number is not a key, so it must not get the name of the text "1".
    assert stored_name(ship(1), english) is None
    assert stored_name(ship("1"), german) == "Schiff 1"
