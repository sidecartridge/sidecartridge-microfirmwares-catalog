"""Tests of build_lists.py against a stand-in for GitHub, with no network.

    python -m unittest discover tests

tests/data/apps.schema.json is a copy of the store's schema/apps.schema.json.
"""
import contextlib
import hashlib
import http.client
import io
import json
import struct
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import build_lists as bl  # noqa: E402

SCHEMA = (Path(__file__).parent / "data" / "apps.schema.json").read_bytes()
ICON = "https://raw.githubusercontent.com/me/a/main/icon.png"
DOCS = "<a target='_blank' href='https://docs.sidecartridge.com/multi-device/a/'>Learn more</a>"
UUID_A = "aaaaaaaa-0000-4000-8000-000000000001"
UUID_B = "bbbbbbbb-0000-4000-8000-000000000002"


def uf2(blocks=4, family=bl.RP2350_ARM_S, flags=bl.UF2_FAMILY_PRESENT, start=bl.FLASH_START,
        gap_at=None, size=256, fill=0):
    data = []
    for n in range(blocks):
        address = start + n * size + (4096 if gap_at is not None and n >= gap_at else 0)
        data += (struct.pack("<8I", *bl.UF2_MAGIC, flags, address, size, n, blocks, family),
                 bytes([fill]) * 476, struct.pack("<I", bl.UF2_MAGIC_END))
    return b"".join(data)


class FakeGitHub:
    """The answers of GitHub and the store, by URL. An exception is raised."""

    def __init__(self):
        self.answers = {bl.SCHEMA_URL: SCHEMA, ICON: bl.PNG_START}
        self.releases = {bl.CATALOG_REPO: []}

    def fetch(self, url):
        for repo, releases in self.releases.items():
            base = f"{bl.API}/{repo}/releases"
            if url.startswith(f"{base}?"):
                if isinstance(releases, Exception):
                    raise releases
                page = int(url.rsplit("=", 1)[1])
                return json.dumps(releases[(page - 1) * 100:page * 100]).encode()
            if url == f"{base}/latest" and url not in self.answers:
                return json.dumps(releases[-1]).encode()
        answer = self.answers.get(url, urllib.error.URLError(f"404 {url}"))
        if isinstance(answer, Exception):
            raise answer
        return answer

    def publish(self, repo, tag, files, draft=False):
        base = f"https://github.com/{repo}/releases/download/{urllib.parse.quote(tag, safe='')}"
        releases = self.releases.setdefault(repo, [])
        releases[:] = [r for r in releases if r["tag_name"] != tag]
        releases.append({
            "tag_name": tag, "draft": draft,
            "published_at": None if draft else f"2026-01-01T00:00:{len(releases):02}Z",
            "assets": [{"name": name, "state": "uploaded", "browser_download_url": f"{base}/{name}"}
                       for name in files]})
        self.answers.update({f"{base}/{name}": data for name, data in files.items()})

    def publish_app(self, repo, uuid, version, data=None, /, draft=False, **changes):
        data = uf2(fill=len(version)) if data is None else data
        name = f"{uuid}-{version}.uf2"
        descriptor = {
            "uuid": uuid, "name": f"App {version}", "description": f"An app. {DOCS}", "image": ICON,
            "tags": ["Sample"], "devices": ["2600"],
            "binary": f"https://github.com/{repo}/releases/download/{version}/{name}",
            "md5": hashlib.md5(data).hexdigest(), "version": version, **changes}
        self.publish(repo, version, {f"{uuid}.json": json.dumps(descriptor).encode(), name: data},
                     draft)


class Case(unittest.TestCase):
    def setUp(self):
        self.github = FakeGitHub()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.name_apps(("me/a", UUID_A))
        patch = mock.patch.object(bl, "fetch", self.github.fetch)
        patch.start()
        self.addCleanup(patch.stop)

    def name_apps(self, *apps):
        (self.folder / "platforms").mkdir(exist_ok=True)
        (self.folder / "platforms" / "atari-2600.json").write_text(json.dumps(
            {"devices": ["2600"], "apps": [{"repo": r, "uuid": u} for r, u in apps]}))

    def build(self, expected):
        self.output = io.StringIO()
        with contextlib.redirect_stdout(self.output):
            code = bl.build(self.folder / "platforms", self.folder / "out")
        self.assertEqual(code, expected, self.output.getvalue())
        return [json.loads((self.folder / "out" / f"atari-2600-apps{c}.json").read_text())["apps"]
                for c in bl.CHANNELS]

    def publish_lists(self, tag="1"):
        self.github.publish(bl.CATALOG_REPO, tag, {
            path.name: path.read_bytes() for path in (self.folder / "out").iterdir()})

    def assert_refused(self, reason):
        self.assertEqual(self.build(1), [[], [], []])
        self.assertIn(reason, self.output.getvalue())


class Lists(Case):
    def test_versions_go_to_their_lists(self):
        for version in ("v1.0.0", "v1.10.0", "v1.2.0", "v1.10.0beta"):
            self.github.publish_app("me/a", UUID_A, version)
        stable, test, dev = self.build(0)
        self.assertEqual((stable[0]["version"], stable[0]["name"]), ("v1.10.0", "App v1.10.0"))
        self.assertEqual([p["version"] for p in stable[0]["previous_versions"]],
                         ["v1.10.0beta", "v1.2.0", "v1.0.0"])
        self.assertEqual((test, dev), ([], []))

    def test_an_app_whose_newest_version_is_a_beta_is_in_both_lists(self):
        for version in ("v1.0.0", "v1.1.0BETA"):
            self.github.publish_app("me/a", UUID_A, version)
        stable, test, _ = self.build(0)
        self.assertEqual(stable, test)
        self.assertEqual(test[0]["version"], "v1.1.0BETA")

    def test_what_is_a_beta(self):
        for version, beta in (("v1.0.0alpha", True), ("v1.0.0-beta.8", True), ("v1.0.0", False)):
            with self.subTest(version):
                self.github.releases["me/a"] = []
                self.github.publish_app("me/a", UUID_A, version)
                stable, test, _ = self.build(0)
                self.assertEqual((stable[0]["version"], len(test)), (version, int(beta)))

    def test_an_app_with_no_release_is_reported(self):
        self.github.releases["me/a"] = []
        self.assertEqual(self.build(1), [[], [], []])
        self.assertIn("no version to list", self.output.getvalue())

    def test_no_apps_gives_three_empty_lists(self):
        self.name_apps()
        self.assertEqual(self.build(0), [[], [], []])

    def test_drafts_and_other_releases_are_left_out(self):
        self.github.publish_app("me/a", UUID_A, "v1.0.0")
        self.github.publish_app("me/a", UUID_A, "v2.0.0", draft=True)
        self.github.publish("me/a", "tools", {"tool.zip": b"x"})
        self.assertEqual(self.build(0)[0][0]["version"], "v1.0.0")

    def test_more_than_one_page_of_releases(self):
        self.github.publish_app("me/a", UUID_A, "v1.0.0")
        for n in range(120):
            self.github.publish("me/a", f"other-{n}", {})
        self.github.publish_app("me/a", UUID_A, "v1.1.0")
        self.assertEqual(self.build(0)[0][0]["version"], "v1.1.0")

    def test_tags_and_devices_are_normalized(self):
        self.github.publish_app("me/a", UUID_A, "v1.0.0", tags=["roms", "ROM", "Mine"],
                                devices=["atari 2600", "VCS"])
        app = self.build(0)[0][0]
        self.assertEqual((app["tags"], app["devices"]), (["ROM", "Mine"], ["2600"]))

    def test_the_same_input_gives_the_same_lists(self):
        self.github.publish_app("me/a", UUID_A, "v1.0.0")
        first = self.build(0)
        self.publish_lists()
        self.assertEqual(self.build(0), first)
        self.assertEqual(self.output.getvalue().count("unchanged"), 3)


class Checks(Case):
    def test_bad_uf2(self):
        for reason, data in {
            "another chip: 0xE48BFF56": uf2(family=0xE48BFF56),
            "does not say which chip": uf2(flags=0),
            "a gap at 0x10000200": uf2(gap_at=2),
            "starts at 0x10100000": uf2(start=0x10100000),
            "empty or cut": uf2()[:-1],
            "a bad block at byte 512": uf2(1) + bytes(512),
            "a bad block at byte 0": uf2(size=477),
            "bad block at byte 0": uf2(1)[:-4] + bytes(4),
            "another chip: none": uf2(flags=bl.UF2_FAMILY_PRESENT | bl.UF2_NOT_MAIN_FLASH),
        }.items():
            with self.subTest(reason):
                self.github.releases["me/a"] = []
                self.github.publish_app("me/a", UUID_A, "v1.0.0", data)
                self.assert_refused(reason)

    def test_size_limit(self):
        with mock.patch.object(bl, "APP_MAX_BYTES", 1024):
            self.github.publish_app("me/a", UUID_A, "v1.0.0", uf2(4))
            self.build(0)
            self.github.publish_app("me/a", UUID_A, "v1.0.0", uf2(5))
            self.assert_refused("over 1024")

    def test_the_limit_is_boosters_8_mb(self):
        block = 256
        bl.check_uf2(uf2(8 * 1024 * 1024 // block))
        with self.assertRaisesRegex(bl.Problem, "over 8388608"):
            bl.check_uf2(uf2(8 * 1024 * 1024 // block + 1))

    def test_a_block_for_another_family_is_passed_over(self):
        # The SDK can add one, as a way round a fault of the RP2350.
        extra = uf2(1, family=0xE48BFF57, start=0x10FFFF00)
        self.github.publish_app("me/a", UUID_A, "v1.0.0", extra + uf2())
        self.build(0)

    def test_bad_descriptor(self):
        for reason, changes in {
            "MD5 is": {"md5": "0" * 32},
            "UUID is": {"uuid": UUID_B},
            "devices are": {"devices": ["ST"]},
            "devices are []": {"devices": []},
            "no icon of its own: http:": {"image": "http://example.com/a.png"},
            "no icon of its own: none": {"image": ""},
            "no icon of its own: https://placehold.co": {"image": "https://placehold.co/256x256/png"},
            "404": {"image": "https://example.com/missing.png"},
            "no tags": {"tags": []},
            "has no tags": {"tags": [" "]},
            "own: https://www.placehold.co": {"image": "https://www.placehold.co/256x256/png"},
            "no link": {"description": "An app"},
            "not this release's": {"binary": "https://example.com/a.uf2"},
            "has no": {"version": "v9.0.0"},
            "Invalid version": {"version": "latest"},
            "not valid": {"tags": "Sample"},
        }.items():
            with self.subTest(reason):
                self.github.releases["me/a"] = []
                self.github.publish_app("me/a", UUID_A, "v1.0.0", **changes)
                self.assert_refused(reason)

    def test_a_field_missing_or_no_json(self):
        for descriptor in (b"{}", b"[]", b"not json", b"\xff", b"[" * 100_000):
            with self.subTest(descriptor):
                self.github.publish("me/a", "v1.0.0", {
                    f"{UUID_A}.json": descriptor, f"{UUID_A}-v1.0.0.uf2": uf2()})
                self.assertEqual(self.build(1), [[], [], []])

    def test_a_bad_version_does_not_stop_the_others(self):
        self.github.publish_app("me/a", UUID_A, "v1.0.0")
        self.github.publish_app("me/a", UUID_A, "v1.1.0", uf2(family=0xE48BFF56))
        self.github.publish_app("me/a", UUID_A, "v1.2.0")
        stable = self.build(1)[0]
        self.assertEqual(stable[0]["version"], "v1.2.0")
        self.assertEqual([p["version"] for p in stable[0]["previous_versions"]], ["v1.0.0"])

    def test_text_that_can_not_be_written(self):
        for field in ("name", "uuid", "version", "description"):
            with self.subTest(field):
                self.github.releases["me/a"] = []
                self.github.publish_app("me/a", UUID_A, "v1.0.0", **{field: "x\ud800"})
                self.assertEqual(self.build(1), [[], [], []])
                self.assertTrue(self.output.getvalue().isascii())

    def test_any_network_error_is_a_problem_of_that_version(self):
        self.github.publish_app("me/a", UUID_A, "v1.0.0")
        self.github.publish_app("me/a", UUID_A, "v1.1.0")
        name = f"https://github.com/me/a/releases/download/v1.1.0/{UUID_A}"
        for url in (f"{name}.json", f"{name}-v1.1.0.uf2"):
            good = self.github.answers[url]
            for error in (urllib.error.URLError("x"), TimeoutError("x"), http.client.IncompleteRead(b"")):
                with self.subTest((url, error)):
                    self.github.answers[url] = error
                    self.assertEqual(self.build(1)[0][0]["version"], "v1.0.0")
            self.github.answers[url] = good

    def test_the_icon_is_a_png(self):
        self.github.answers[ICON] = b"<html>"
        self.github.publish_app("me/a", UUID_A, "v1.0.0")
        self.assert_refused("not a PNG")

    def test_only_the_version_shown_must_be_complete(self):
        self.github.publish_app("me/a", UUID_A, "v1.0.0", description="An app")
        self.github.publish_app("me/a", UUID_A, "v1.1.0")
        stable = self.build(0)[0]
        self.assertEqual([p["version"] for p in stable[0]["previous_versions"]], ["v1.0.0"])
        self.github.publish_app("me/a", UUID_A, "v1.2.0", description="An app")
        self.github.publish_app("me/a", UUID_A, "v2.0.0beta", description="An app")
        stable, test, _ = self.build(1)
        self.assertEqual((stable[0]["version"], test), ("v1.1.0", []))
        self.assertEqual(self.output.getvalue().count("no link"), 2)

    def test_bad_platform_file(self):
        for apps in ([("me/a", "no")], [("me/a", UUID_A.upper())], [("me/a", bl.DEV_APP_UUID)],
                     [("me/a", UUID_A), ("me/b", UUID_A)], [("me", UUID_A)]):
            with self.subTest(apps):
                self.name_apps(*apps)
                with self.assertRaises(bl.Stop):
                    self.build(0)
        for text in ("", "[]", '{"devices": ["2600"]}', '{"devices": ["2600"], "apps": {}}',
                     '{"devices": [["2600"]], "apps": []}', '{"devices": [], "apps": []}'):
            with self.subTest(text):
                (self.folder / "platforms" / "atari-2600.json").write_text(text)
                with self.assertRaises(bl.Stop):
                    self.build(0)

    def test_a_bad_schema_stops_everything(self):
        for schema in (urllib.error.URLError("x"), b"null", b"[]", b"{}", b"<html>",
                       b'{"type": "foo", "properties": {"apps": {}}}'):
            with self.subTest(schema):
                self.github.answers[bl.SCHEMA_URL] = schema
                with self.assertRaises(bl.Stop):
                    self.build(0)


class LastGood(Case):
    def setUp(self):
        super().setUp()
        self.name_apps(("me/a", UUID_A), ("me/b", UUID_B))
        self.github.publish_app("me/a", UUID_A, "v1.0.0")
        self.github.publish_app("me/a", UUID_A, "v1.1.0")
        self.github.publish_app("me/a", UUID_A, "v2.0.0beta")
        self.github.publish_app("me/b", UUID_B, "v1.0.0")
        self.before = self.build(0)
        self.publish_lists()

    def test_an_app_that_can_not_be_read_stays_and_the_others_go_on(self):
        self.github.releases["me/a"] = urllib.error.URLError("no answer")
        self.github.publish_app("me/b", UUID_B, "v1.1.0")
        stable, test, _ = self.build(1)
        self.assertEqual(stable[0], self.before[0][0])
        self.assertEqual(test, self.before[1])
        self.assertEqual(stable[1]["version"], "v1.1.0")

    def test_a_uf2_replaced_under_the_same_version_keeps_the_old_entry(self):
        self.github.publish_app("me/a", UUID_A, "v1.1.0", uf2(8))
        self.assertEqual(self.build(1), self.before)
        self.assertIn("was replaced", self.output.getvalue())

    def test_an_icon_that_does_not_answer_keeps_the_old_entry(self):
        self.github.answers[ICON] = urllib.error.URLError("no answer")
        self.assertEqual(self.build(1), self.before)

    def test_a_release_half_uploaded_keeps_the_old_entry(self):
        self.github.publish("me/a", "v1.1.0", {f"{UUID_A}.json": b"{}"})
        self.assertEqual(self.build(1), self.before)
        self.github.publish("me/a", "v1.1.0", {f"{UUID_A}-v1.1.0.uf2": uf2()})
        self.assertEqual(self.build(1), self.before)

    def test_a_release_emptied_or_uploading_keeps_the_old_entry(self):
        release = self.github.releases["me/a"][1]
        assets = release["assets"]
        for changed in ([], [{**a, "state": "starter"} for a in assets], assets[:1], assets[1:]):
            with self.subTest(changed):
                release["assets"] = changed
                self.assertEqual(self.build(1), self.before)

    def test_a_repository_named_in_other_capitals_keeps_the_old_entry(self):
        self.name_apps(("Me/A", UUID_A), ("me/b", UUID_B))
        self.github.releases["Me/A"] = self.github.releases["me/a"]
        self.github.answers[f"https://github.com/me/a/releases/download/v1.1.0/{UUID_A}.json"] = b""
        self.assertEqual(self.build(1), self.before)

    def test_a_replaced_version_under_another_tag_keeps_the_old_entry(self):
        self.github.releases["me/a"].pop(1)
        name = f"{UUID_A}-v1.1.0.uf2"
        address = f"https://github.com/me/a/releases/download/new/{name}"
        self.github.publish_app("me/a", UUID_A, "v1.1.0", uf2(8), binary=address)
        release = self.github.releases["me/a"].pop()
        files = {a["name"]: self.github.answers[a["browser_download_url"]] for a in release["assets"]}
        self.github.publish("me/a", "new", files)
        self.assertEqual(self.build(1), self.before)
        self.assertIn("was replaced", self.output.getvalue())

    def test_a_tag_that_github_encodes_keeps_the_old_entry(self):
        address = f"https://github.com/me/b/releases/download/v1.1.0%2Bx/{UUID_B}-v1.1.0+x.uf2"
        self.github.publish_app("me/b", UUID_B, "v1.1.0+x", binary=address)
        before = self.build(0)
        self.publish_lists("2")
        self.github.releases["me/b"][1]["assets"] = []
        self.assertEqual(self.build(1), before)

    def test_malformed_releases_never_touch_the_other_apps(self):
        good = self.github.releases["me/a"]
        release = good[1]
        without = {key: {k: v for k, v in release.items() if k != key} for key in release}
        for code, changed in (
                (1, {**release, "assets": None}), (1, {**release, "assets": [{}]}),
                (1, without["assets"]), (1, {**release, "published_at": None}), (1, None), (1, 7),
                (0, without["tag_name"]), (0, {**release, "tag_name": None})):
            with self.subTest(changed):
                self.github.releases["me/a"] = [good[0], changed, good[2]]
                self.assertEqual(self.build(code), self.before)

    def test_a_platform_never_published_starts_empty(self):
        self.github.releases[bl.CATALOG_REPO] = []
        self.github.publish(bl.CATALOG_REPO, "1", {"atari-st-apps.json": b"{}"})
        # GitHub may have no latest release: one can be published without being it.
        self.github.answers[f"{bl.API}/{bl.CATALOG_REPO}/releases/latest"] = urllib.error.URLError("404")
        self.assertEqual(self.build(0), self.before)

    def test_a_published_entry_no_longer_valid_stops_everything(self):
        url = f"https://github.com/{bl.CATALOG_REPO}/releases/download/1/atari-2600-apps.json"
        lists = json.loads(self.github.answers[url])
        lists["apps"][0]["name"] = None
        self.github.answers[url] = json.dumps(lists).encode()
        self.github.releases["me/a"] = urllib.error.URLError("no answer")
        self.github.answers[f"https://github.com/{bl.CATALOG_REPO}/releases/download/1/"
                            "atari-2600-apps-test.json"] = b'{"apps": []}'
        with self.assertRaises(bl.Stop):
            self.build(0)

    def test_a_release_taken_away_leaves_the_lists(self):
        self.github.releases["me/a"] = self.github.releases["me/a"][:1]
        stable, test, _ = self.build(0)
        self.assertEqual((stable[0]["version"], stable[0]["previous_versions"]), ("v1.0.0", []))
        self.assertEqual((stable[0]["name"], test), ("App v1.0.0", []))
        self.assertIn("v1.1.0 is no longer released", self.output.getvalue())

    def test_an_old_version_is_never_shown_with_the_name_of_another(self):
        self.github.publish_app("me/a", UUID_A, "v1.0.0", tags=[])
        for assets in (self.github.releases["me/a"][-1]["assets"], []):  # incomplete, then unreadable
            with self.subTest(assets):
                release = {**self.github.releases["me/a"][-1], "assets": assets}
                self.github.releases["me/a"] = [release]
                stable = self.build(1)[0]
                self.assertEqual([app["uuid"] for app in stable], [UUID_B])

    def test_an_app_taken_from_the_file_leaves_the_lists(self):
        self.name_apps(("me/b", UUID_B))
        self.assertEqual([a["uuid"] for a in self.build(0)[0]], [UUID_B])

    def test_a_second_release_of_a_version_is_refused(self):
        self.github.publish_app("me/a", UUID_A, "v1.1.0")
        files = {f"{UUID_A}.json": self.github.answers[
            f"https://github.com/me/a/releases/download/v1.1.0/{UUID_A}.json"]}
        self.github.publish("me/a", "again", files)
        self.assertEqual(self.build(1), self.before)
        self.assertIn("already in another release", self.output.getvalue())

    def test_last_lists_that_can_not_be_read_stop_everything(self):
        url = f"https://github.com/{bl.CATALOG_REPO}/releases/download/1/atari-2600-apps.json"
        for answer in (urllib.error.URLError("no answer"), b"not json", b"{}", b'{"apps": [{}]}'):
            with self.subTest(answer):
                self.github.answers[url] = answer
                with self.assertRaises(bl.Stop):
                    self.build(0)

    def test_a_missing_list_stops_everything(self):
        self.github.releases[bl.CATALOG_REPO][0]["assets"].pop()
        with self.assertRaises(bl.Stop):
            self.build(0)

    def test_a_catalogue_that_does_not_answer_stops_everything(self):
        self.github.releases[bl.CATALOG_REPO] = urllib.error.URLError("no answer")
        with self.assertRaises(bl.Stop):
            self.build(0)


class Publish(Case):
    def assert_publish(self, code, expected):
        path = self.folder / "github_output"
        path.write_text("")
        with mock.patch.dict("os.environ", GITHUB_OUTPUT=str(path)):
            self.build(code)
        publish, files = path.read_text().splitlines()
        self.assertEqual(publish, f"publish={expected}")
        return files.removeprefix("files=").split()

    def test_only_a_change_is_published(self):
        self.github.publish_app("me/a", UUID_A, "v1.0.0")
        self.assert_publish(0, "true")
        self.publish_lists()
        self.assert_publish(0, "false")
        self.github.publish_app("me/a", UUID_A, "v1.0.0", description=f"New text. {DOCS}")
        self.assert_publish(0, "true")

    def test_a_new_platform_with_problems_holds_only_its_own_lists(self):
        lists = [f"atari-2600-apps{c}.json" for c in bl.CHANNELS]
        self.github.publish_app("me/a", UUID_A, "v1.0.0")
        self.assertEqual(self.assert_publish(0, "true"), lists)
        self.publish_lists()
        other = self.folder / "platforms" / "atari-7800.json"
        other.write_text(json.dumps({"devices": ["2600"], "apps": [{"repo": "me/b", "uuid": UUID_B}]}))
        self.github.publish_app("me/b", UUID_B, "v1.0.0", tags=[])
        self.assertEqual(self.assert_publish(1, "false"), lists)
        self.github.publish_app("me/a", UUID_A, "v1.1.0")
        self.assertEqual(self.assert_publish(1, "true"), lists)
        # And a problem in the old platform does not hold the new one.
        self.github.publish_app("me/a", UUID_A, "v1.2.0", tags=[])
        self.github.publish_app("me/b", UUID_B, "v1.0.0")
        self.assertEqual(len(self.assert_publish(1, "true")), 6)

    def test_lists_that_are_not_in_the_latest_release_are_published_again(self):
        self.github.publish_app("me/a", UUID_A, "v1.0.0")
        before = self.build(0)
        self.publish_lists()
        self.github.publish(bl.CATALOG_REPO, "firmware", {"app.uf2": b""})
        self.github.releases["me/a"] = urllib.error.URLError("no answer")
        self.assert_publish(1, "true")
        self.assertEqual(self.build(1), before)

    def test_a_newer_release_that_is_not_the_latest_changes_nothing(self):
        self.github.publish_app("me/a", UUID_A, "v1.0.0")
        self.build(0)
        self.publish_lists()
        latest = json.dumps(self.github.releases[bl.CATALOG_REPO][0]).encode()
        self.github.publish(bl.CATALOG_REPO, "firmware", {"app.uf2": b""})
        self.github.answers[f"{bl.API}/{bl.CATALOG_REPO}/releases/latest"] = latest
        self.assert_publish(0, "false")

    def test_going_back_to_an_older_release_counts_from_it(self):
        self.github.publish_app("me/a", UUID_A, "v1.0.0")
        self.build(0)
        self.publish_lists("1")
        older = json.dumps(self.github.releases[bl.CATALOG_REPO][0]).encode()
        self.github.publish_app("me/a", UUID_A, "v1.1.0")
        self.build(0)
        self.publish_lists("2")
        self.github.answers[f"{bl.API}/{bl.CATALOG_REPO}/releases/latest"] = older
        self.assert_publish(0, "true")

    def test_text_from_a_release_is_never_a_workflow_command(self):
        self.github.publish("me/a", "##[error]x", {f"{UUID_A}.json": b"::error::##[add-mask]a"})
        self.build(1)
        self.assertNotIn("##[", self.output.getvalue())
        self.assertFalse(any(line.startswith("::") for line in self.output.getvalue().splitlines()))

    def test_the_first_lists_are_not_published_with_problems(self):
        self.github.publish_app("me/a", UUID_A, "v1.0.0", tags=[])
        self.assert_publish(1, "false")
        self.name_apps()
        self.assert_publish(0, "true")

    def test_later_lists_are_published_with_problems_if_they_changed(self):
        self.github.publish_app("me/a", UUID_A, "v1.0.0")
        self.build(0)
        self.publish_lists()
        self.github.publish_app("me/a", UUID_A, "v1.2.0", tags=[])
        self.assert_publish(1, "false")
        self.github.publish_app("me/a", UUID_A, "v1.1.0")
        self.assert_publish(1, "true")


class ExitCode(unittest.TestCase):
    def run_main(self, result):
        with mock.patch.object(bl, "build", side_effect=[result]), \
                mock.patch.object(sys, "argv", ["build_lists.py"]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return bl.main()

    def test_only_written_lists_give_0_or_1(self):
        self.assertEqual([self.run_main(r) for r in (0, 1, bl.Stop("x"), KeyError("x"))], [0, 1, 2, 2])


class Fetch(unittest.TestCase):
    def test_a_file_too_large_is_not_read(self):
        with mock.patch.object(bl, "FILE_MAX_BYTES", 4), mock.patch("urllib.request.urlopen") as urlopen:
            read = urlopen.return_value.__enter__.return_value.read
            read.side_effect = lambda size: b"12345678"[:size]
            with self.assertRaisesRegex(bl.Problem, "larger than 4"):
                bl.fetch("https://example.com/a")
            read.assert_called_once_with(5)
            self.assertEqual(urlopen.call_args[1]["timeout"], bl.TIMEOUT)

    def test_the_token_goes_only_to_the_api(self):
        for url, sent in ((f"{bl.API}/me/a/releases", True),
                          ("https://github.com/me/a/releases/download/1/a.uf2", False),
                          ("https://api.github.com.example.com/", False)):
            with self.subTest(url), mock.patch.dict("os.environ", GITHUB_TOKEN="secret"), \
                    mock.patch("urllib.request.urlopen") as urlopen:
                urlopen.return_value.__enter__.return_value.read.return_value = b""
                bl.fetch(url)
                request = urlopen.call_args[0][0]
                self.assertEqual("Authorization" in request.unredirected_hdrs, sent)
                self.assertNotIn("Authorization", request.headers)


if __name__ == "__main__":
    unittest.main()
