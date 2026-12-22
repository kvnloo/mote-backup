"""Non-object and malformed history lines must not break the day series."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks.history import load, main, series

MOTE = "mote-haiku"
HERMES = "hermes-haiku"
FIRST = {"day": "2026-12-14", "rows": {MOTE: {"grade": 3, "usd": 1.5, "sec": 20}}}
SECOND = {"day": "2026-12-15", "rows": {MOTE: {"grade": 4, "usd": 2.0, "sec": 25},
                                        HERMES: {"grade": 2, "usd": 1.0, "sec": 40}}}
JUNK = ["null", '["a", "list"]', "42", '"scalar"', "true", '{"day": ', "not json"]


class HistoryRecordsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = self.dir / "history.jsonl"

    def write(self, lines):
        self.path.write_text("\n".join(lines) + "\n")

    def write_history(self):
        self.write([json.dumps(FIRST), *JUNK, json.dumps(SECOND)])

    def test_load_keeps_only_object_lines_in_order(self):
        self.write_history()
        self.assertEqual(load(self.path), [FIRST, SECOND])

    def test_series_keeps_day_and_arm_order(self):
        self.write_history()
        out = series(load(self.path))
        self.assertEqual(list(out), [MOTE, HERMES])
        self.assertEqual(out[MOTE], {FIRST["day"]: FIRST["rows"][MOTE], SECOND["day"]: SECOND["rows"][MOTE]})
        self.assertEqual(list(out[MOTE]), [FIRST["day"], SECOND["day"]])
        self.assertEqual(out[HERMES], {SECOND["day"]: SECOND["rows"][HERMES]})

    def test_main_renders_despite_junk_lines(self):
        self.write_history()
        out = self.dir / "history.svg"
        argv = ["history.py", "--file", str(self.path), "--out", str(out)]
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(), 0)
        svg = out.read_text()
        self.assertIn(f">{FIRST['day'][5:]}</text>", svg)
        self.assertIn(f">{SECOND['day'][5:]}</text>", svg)

    def test_only_junk_gives_no_days(self):
        self.write(JUNK)
        self.assertEqual(load(self.path), [])
        self.assertEqual(series(load(self.path)), {})


if __name__ == "__main__":
    unittest.main()
