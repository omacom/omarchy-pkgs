#!/usr/bin/env python3
"""Offline tests for steam-proton-native-games: a made-up appinfo cache and config.vdf in a temporary Steam root."""

import contextlib
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import io
from pathlib import Path
import struct
import tempfile
import unittest

SCRIPT = Path(__file__).with_name("steam-proton-native-games")
loader = SourceFileLoader("proton_native_games", str(SCRIPT))
seed = module_from_spec(spec_from_loader(loader.name, loader))
loader.exec_module(seed)

CONFIG = """"InstallConfigStore"
{
\t"Software"
\t{
\t\t"Valve"
\t\t{
\t\t\t"Steam"
\t\t\t{
\t\t\t\t"CompatToolMapping"
\t\t\t\t{
%s\t\t\t\t}
\t\t\t\t"AutoUpdateWindowEnabled"\t\t"0"
\t\t\t}
\t\t}
\t}
}
"""
DEFAULT = '\t\t\t\t\t"0"\n\t\t\t\t\t{\n\t\t\t\t\t\t"name"\t\t"proton-experimental-arm64"\n\t\t\t\t\t\t"config"\t\t""\n\t\t\t\t\t\t"priority"\t\t"75"\n\t\t\t\t\t}\n'
FORCED = '\t\t\t\t\t"30"\n\t\t\t\t\t{\n\t\t\t\t\t\t"name"\t\t"proton_9"\n\t\t\t\t\t\t"config"\t\t""\n\t\t\t\t\t\t"priority"\t\t"250"\n\t\t\t\t\t}\n'


def appinfo(apps):
    """Steam's appinfo.vdf, format 29: entries, then the table of key names they index."""
    names = []

    def key(name):
        if name not in names:
            names.append(name)
        return struct.pack("<i", names.index(name))

    def block(values):
        out = b""
        for name, value in values.items():
            if isinstance(value, dict):
                out += b"\x00" + key(name) + block(value)
            elif isinstance(value, int):
                out += b"\x02" + key(name) + struct.pack("<i", value)
            elif isinstance(value, bytes):
                out += value
            else:
                out += b"\x01" + key(name) + value.encode() + b"\0"
        return out + b"\x08"

    entries = b""
    for appid, info in apps.items():
        body = bytes(60) + block({"appinfo": info})
        entries += struct.pack("<II", appid, len(body)) + body
    entries += struct.pack("<I", 0)
    table = struct.pack("<I", len(names)) + b"".join(name.encode() + b"\0" for name in names)
    return struct.pack("<IIq", 0x07564429, 1, 16 + len(entries)) + entries + table


def app(kind, systems, launch=None):
    info = {"common": {"type": kind, "oslist": systems, "metacritic_score": 87}}
    if launch:
        info["config"] = {"launch": {"0": {"config": launch}}}
    return info


class SeedTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "config").mkdir()
        (self.root / "appcache").mkdir()
        self.config = self.root / "config" / "config.vdf"
        (self.root / "appcache" / "appinfo.vdf").write_bytes(appinfo({
            10: app("Game", "windows,macos,linux"),
            20: app("game", "windows"),
            30: app("Game", "windows,linux"),
            40: app("Tool", "windows,linux"),
            50: app("Game", "linux"),
            60: app("Game", "windows,linux", {"oslist": "linux", "osarch": "x86,arm64"}),
            # A value type this doesn't know: skipped, and the games after it still read.
            70: {"common": {"type": "Game", "oslist": "windows,linux"}, "broken": b"\x63"},
            80: app("Game", "windows,linux"),
        }))

    def mapping(self):
        _end, _indent, apps, _tool = seed.find_mapping(self.config.read_text())
        return apps

    def test_sets_the_default_tool_on_games_with_both_builds_only(self):
        self.config.write_text(CONFIG % (DEFAULT + FORCED))
        seed.main(str(self.root))

        # Only the game with both builds and no tool of its own gains an entry;
        # the tool chosen in Steam and everything around the block stay as they were.
        added = '\t\t\t\t\t"10"\n\t\t\t\t\t{\n\t\t\t\t\t\t"name"\t\t"proton-experimental-arm64"\n\t\t\t\t\t\t"config"\t\t""\n\t\t\t\t\t\t"priority"\t\t"250"\n\t\t\t\t\t}\n'
        self.assertEqual(self.config.read_text(), CONFIG % (DEFAULT + FORCED + added + added.replace('"10"', '"80"')))

    def test_an_override_removed_in_steam_stays_removed(self):
        self.config.write_text(CONFIG % DEFAULT)
        seed.main(str(self.root))
        self.assertEqual(self.mapping(), {"0", "10", "30", "80"})

        self.config.write_text(CONFIG % DEFAULT)
        seed.main(str(self.root))
        self.assertEqual(self.mapping(), {"0"})

    def test_keeps_config_as_it_was_before_the_first_change(self):
        backup = self.root / "config" / "config.vdf.before-proton-native-games"
        self.config.write_text(CONFIG % DEFAULT)
        seed.main(str(self.root))
        self.assertEqual(backup.read_text(), CONFIG % DEFAULT)

        # A later change must not replace it with an already changed file.
        (self.root / "config" / "proton-native-games").unlink()
        self.config.write_text(CONFIG % (DEFAULT + FORCED))
        seed.main(str(self.root))
        self.assertEqual(backup.read_text(), CONFIG % DEFAULT)

    def test_says_so_and_changes_nothing_when_a_format_is_unknown(self):
        appinfo_file = self.root / "appcache" / "appinfo.vdf"
        known = appinfo_file.read_bytes()
        one_line = (CONFIG % DEFAULT).replace('\t\t\t\t}\n\t\t\t\t"Auto', '\t\t\t\t\t"1" { } }\n\t\t\t\t"Auto')
        self.assertNotEqual(one_line, CONFIG % DEFAULT)
        for cache, config in ((b"\x2a" + known[1:], CONFIG % DEFAULT), (known, one_line)):
            appinfo_file.write_bytes(cache)
            self.config.write_text(config)
            output = io.StringIO()
            with contextlib.redirect_stderr(output):
                seed.main(str(self.root))
            self.assertEqual(self.config.read_text(), config)
            self.assertIn("no game was set", output.getvalue())

    def test_leaves_steam_play_off_when_it_has_no_default_tool(self):
        for mapping in ("", DEFAULT.replace("proton-experimental-arm64", "")):
            self.config.write_text(CONFIG % mapping)
            seed.main(str(self.root))
            self.assertEqual(self.config.read_text(), CONFIG % mapping)
            self.assertFalse((self.root / "config" / "proton-native-games").exists())


if __name__ == "__main__":
    unittest.main()
