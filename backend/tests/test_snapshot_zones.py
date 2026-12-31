"""Which raid the snapshot refreshes, and which raids the manifest offers.

    python -m unittest discover tests        # from backend/

Made-up raids and no network: Warcraft Logs is replaced by a set of open bosses.
"""

import argparse
import asyncio
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.wcl.client import WclError  # noqa: E402
from tools import snapshot  # noqa: E402

SPEC = "rogue-subtlety"


def zone(zone_id: int, expansion: int = 1) -> dict:
    """A raid with four bosses, numbered after the zone."""
    return {
        "id": zone_id,
        "name": f"Raid {zone_id}",
        "expansion": f"Expansion {expansion}",
        "expansionId": expansion,
        "frozen": False,
        "encounters": [
            {"id": zone_id * 100 + n, "name": f"Boss {n}"} for n in range(1, 5)
        ],
    }


OLD, NEW = zone(10), zone(11)


def open_bosses(*encounter_ids: int):
    async def references(encounter_id, difficulty, spec_key):
        return [{"code": "x"}] if encounter_id in encounter_ids else []

    return mock.patch.object(snapshot.timeline, "references", references)


class Quiet(unittest.TestCase):
    def setUp(self):
        silence = contextlib.redirect_stdout(io.StringIO())
        silence.__enter__()
        self.addCleanup(silence.__exit__, None, None, None)


class ChooseZone(Quiet):
    def choose(self):
        return asyncio.run(snapshot.newest_open_zone([NEW, OLD]))["id"]

    def test_newest_without_parses_is_skipped(self):
        with open_bosses(1001, 1002, 1003):
            self.assertEqual(self.choose(), 10)

    def test_two_bosses_are_not_enough(self):
        with open_bosses(1101, 1102, 1001, 1002, 1003):
            self.assertEqual(self.choose(), 10)

    def test_three_bosses_are_enough(self):
        with open_bosses(1101, 1102, 1104, 1001, 1002, 1003):
            self.assertEqual(self.choose(), 11)

    def test_no_open_raid_stops(self):
        with open_bosses(), self.assertRaises(SystemExit):
            self.choose()

    def test_an_error_is_not_an_empty_raid(self):
        failing = mock.AsyncMock(side_effect=WclError("down"))
        with mock.patch.object(snapshot.timeline, "references", failing):
            with self.assertRaises(WclError):
                self.choose()

    def test_the_specs_asked_for_exist(self):
        self.assertLessEqual(set(snapshot.OPEN_SPECS), set(snapshot.SPECS))


class OnDisk(Quiet):
    def setUp(self):
        super().setUp()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.out = Path(temp.name)

    def write_board(self, raid: dict, players: list):
        path = self.out / SPEC / f"{raid['encounters'][0]['id']}-4.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"players": players}), encoding="utf-8")

    def write_manifest(self, manifest: dict):
        (self.out / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


class OfferZones(OnDisk):
    def offered(self, listed: list[dict]) -> list[int]:
        published = snapshot.published_zones(self.out)
        return [z["id"] for z in snapshot.offered_zones(self.out, listed, published)]

    def test_new_season_joins_the_last_one(self):
        self.write_board(OLD, [{}])
        self.write_board(NEW, [{}])
        self.assertEqual(self.offered([OLD, NEW]), [11, 10])

    def test_empty_new_season_is_hidden(self):
        self.write_board(OLD, [{}])
        self.write_board(NEW, [])
        self.assertEqual(self.offered([NEW, OLD]), [10])

    def test_new_expansion_keeps_the_last_season(self):
        # A lower zone ID, so this also checks that the expansion sorts first.
        newer = zone(9, expansion=2)
        self.write_board(OLD, [{}])
        self.write_board(newer, [{}])
        self.write_manifest({"zone": OLD, "zones": [OLD]})
        self.assertEqual(self.offered([newer]), [9, 10])

    def test_manifest_from_before_the_list(self):
        single = {k: OLD[k] for k in ("id", "name", "expansion", "encounters")}
        self.write_board(OLD, [{}])
        self.write_manifest({"zone": single})
        self.assertEqual(self.offered([]), [10])

    def test_fresh_entry_wins(self):
        self.write_board(OLD, [{}])
        fresh = {**OLD, "name": "Renamed", "frozen": True}
        (offered,) = snapshot.offered_zones(self.out, [fresh], [OLD])
        self.assertEqual((offered["name"], offered["frozen"]), ("Renamed", True))


class Run(OnDisk):
    """The whole run, with the network calls replaced."""

    def run_snapshot(self, listed: list[dict], zone_id: int | None = None):
        async def empty_board(*_):
            return {"players": []}

        args = argparse.Namespace(
            out=str(self.out), zone=zone_id, spec=SPEC, difficulties=[4],
            force=False, stop_after=None, no_talents=True,
        )
        with (
            mock.patch.object(
                snapshot.catalog, "zones", mock.AsyncMock(return_value=listed)
            ),
            mock.patch.object(
                snapshot.client, "rate_limit", mock.AsyncMock(return_value={})
            ),
            mock.patch.object(snapshot, "board", empty_board),
            mock.patch.object(snapshot, "write_boss_timelines", mock.AsyncMock()),
            mock.patch.object(snapshot, "write_descriptions"),
        ):
            asyncio.run(snapshot.run(args))

    def test_no_open_raid_writes_nothing(self):
        with open_bosses(), self.assertRaises(SystemExit):
            self.run_snapshot([NEW, OLD])
        self.assertEqual(list(self.out.iterdir()), [])

    def test_nothing_to_show_leaves_the_manifest(self):
        self.write_manifest({"zone": OLD})
        before = (self.out / "manifest.json").read_text(encoding="utf-8")
        with self.assertRaises(SystemExit):
            self.run_snapshot([NEW, OLD], zone_id=11)
        after = (self.out / "manifest.json").read_text(encoding="utf-8")
        self.assertEqual(before, after)

    def test_zone_skips_the_choice_and_first_raid_is_the_default(self):
        self.write_board(OLD, [{}])
        asked = mock.AsyncMock()
        with mock.patch.object(snapshot.timeline, "references", asked):
            self.run_snapshot([NEW, OLD], zone_id=10)
        asked.assert_not_called()
        manifest = json.loads((self.out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["zone"], manifest["zones"][0])
        self.assertEqual([z["id"] for z in manifest["zones"]], [10])


if __name__ == "__main__":
    unittest.main()
