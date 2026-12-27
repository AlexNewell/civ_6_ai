import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))

import launch_civ  # noqa: E402

VDF = r""""libraryfolders"
{
    "0"
    {
        "path"		"C:\\Program Files (x86)\\Steam"
        "apps" { "289070" "123" }
    }
    "1"
    {
        "path"		"D:\\SteamLibrary"
    }
}
"""


def test_library_paths_reads_every_path_entry():
    assert launch_civ.library_paths(VDF) == [
        Path(r"C:\Program Files (x86)\Steam"),
        Path(r"D:\SteamLibrary"),
    ]


def test_find_game_searches_the_listed_libraries(tmp_path):
    steam = tmp_path / "Steam"
    other = tmp_path / "Library"
    (steam / "steamapps").mkdir(parents=True)
    (steam / "steamapps" / "libraryfolders.vdf").write_text(
        f'"path" "{steam}"\n"path" "{other}"\n'.replace("\\", "\\\\")
    )
    game = other / "steamapps" / "common" / launch_civ.GAME_FOLDER
    (game / launch_civ.BINARIES).mkdir(parents=True)
    assert launch_civ.find_game(steam) == game


def test_find_game_is_none_without_steam_or_the_game(tmp_path):
    assert launch_civ.find_game(None) is None
    assert launch_civ.find_game(tmp_path) is None


def test_the_menu_is_not_ready_while_the_tuner_port_is_closed(monkeypatch):
    # Live: the port opens before the menu; a closed port is never ready, and nothing connects.
    monkeypatch.setattr(launch_civ, "tuner_open", lambda timeout=1.0: False)
    assert launch_civ.menu_ready() is False
