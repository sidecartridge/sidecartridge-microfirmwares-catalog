#!/usr/bin/env python3
"""Build the app lists of each platform from the apps' GitHub releases.

For every platforms/<platform>.json it reads the releases of the apps named
there, checks each version and writes three lists to the output folder:

    <platform>-apps.json       stable: every app at its newest version, betas too
    <platform>-apps-test.json  test: the apps whose newest version is a beta
    <platform>-apps-dev.json   development: empty

A version that fails a check, or an app that can't be read, keeps the entry of
this repository's latest release and is reported.

Exit code: 0, all good; 1, the lists are written but there are problems; 2,
nothing is written, or the lists are not to be used.

In a GitHub workflow it also sets two outputs: `publish`, true if a list changed,
and `files`, the lists to publish. A platform's first lists are left out while it
has problems, as there is no earlier entry to keep.

From md-appsbuilder (github.com/sidecartridge/md-appsbuilder) updateapps.py at
commit cfba494: the order of the versions, what is a beta and the
normalization of the tags and the devices.
"""
import argparse
import hashlib
import json
import os
import re
import struct
import sys
import traceback
import urllib.request
from pathlib import Path
from urllib.parse import unquote, urlsplit

import jsonschema
from packaging.version import Version

ROOT = Path(__file__).resolve().parent
CATALOG_REPO = "sidecartridge/sidecartridge-microfirmwares-catalog"
API = "https://api.github.com/repos"
SCHEMA_URL = "https://md-store.sidecartridge.com/schema/apps.schema.json"
TIMEOUT = 60
CHANNELS = ("", "-test", "-dev")

UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
REPO = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+")
DOCS_LINK = re.compile(r"""href\s*=\s*["']https://docs\.sidecartridge\.com/[^"']+["']""",
                       re.IGNORECASE)
PLACEHOLDER = re.compile(r"placehold\.co", re.IGNORECASE)
PNG_START = b"\x89PNG\r\n\x1a\n"
DEV_APP_UUID = "44444444-4444-4444-8444-444444444444"
APP_FIELDS = ("uuid", "name", "description", "image", "tags", "devices",
              "binary", "md5", "version")
OLDER_FIELDS = ("version", "binary", "md5")

UF2_BLOCK = 512
UF2_PAYLOAD_MAX = 476
UF2_MAGIC = (0x0A324655, 0x9E5D5157)
UF2_MAGIC_END = 0x0AB16F30
UF2_NOT_MAIN_FLASH = 0x00000001
UF2_FAMILY_PRESENT = 0x00002000
RP2350_ARM_S = 0xE48BFF59
FLASH_START = 0x10000000
APP_MAX_BYTES = 8 * 1024 * 1024
# A UF2 block carries 256 bytes of the app, and there is room for a few more
# blocks. Nothing larger is read into memory.
FILE_MAX_BYTES = 2 * APP_MAX_BYTES + 64 * 1024


class Problem(Exception):
    """Something wrong with one app or version: the others go on. What a release
    holds is not ours, so any other exception it causes is taken the same way."""


class Stop(Exception):
    """Nothing can be written."""


def load_aliases(path: Path) -> dict:
    """{field: {spelling in lower case: canonical name}} for the tags and devices"""
    return {field: {name.lower(): canonical for canonical, others in names.items()
                    for name in (canonical, *others)}
            for field, names in json.loads(path.read_text(encoding="utf-8")).items()}


ALIASES = load_aliases(ROOT / "taxonomies.json")


def fetch(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "sidecartridge-catalog"})
    token = os.environ.get("GITHUB_TOKEN")
    if token and urlsplit(url).netloc == "api.github.com":
        # Unredirected: the token never follows a redirect to another server.
        request.add_unredirected_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        body = response.read(FILE_MAX_BYTES + 1)
    if len(body) > FILE_MAX_BYTES:
        raise Problem(f"{url} is larger than {FILE_MAX_BYTES} bytes")
    return body


def fetch_json(url: str):
    return json.loads(fetch(url).decode("utf-8"))


def published_releases(repo: str) -> list:
    """The published releases of a repository, the oldest first."""
    releases, page = [], 1
    while True:
        batch = fetch_json(f"{API}/{repo}/releases?per_page=100&page={page}")
        releases += [r for r in batch if not r["draft"]]
        if len(batch) < 100:
            return sorted(releases, key=lambda r: r["published_at"])
        page += 1


def asset_urls(release: dict) -> dict:
    return {a["name"]: a["browser_download_url"] for a in release["assets"]
            if a["state"] == "uploaded"}


def read_platform(path: Path) -> dict:
    try:
        platform = json.loads(path.read_text(encoding="utf-8"))
        devices, apps = platform["devices"], platform["apps"]
        entries = [(app["repo"], app["uuid"]) for app in apps]
    except Exception as error:
        raise Stop(f"{path}: {error!r}")
    if not isinstance(apps, list):
        raise Stop(f"{path}: the apps are not a list")
    if not isinstance(devices, list) or not devices or not all(isinstance(d, str) for d in devices):
        raise Stop(f"{path}: the devices are not a list of names")
    seen = set()
    for repo, uuid in entries:
        if not isinstance(repo, str) or not REPO.fullmatch(repo):
            raise Stop(f"{path}: {repo!r} is not owner/repository")
        if not isinstance(uuid, str) or not UUID.fullmatch(uuid):
            raise Stop(f"{path}: {uuid!r} is not a UUID in lower case")
        if uuid == DEV_APP_UUID:
            raise Stop(f"{path}: {uuid} is the development UUID")
        if uuid in seen:
            raise Stop(f"{path}: {uuid} is there twice")
        seen.add(uuid)
    return platform


def read_last_lists(platform_id: str) -> tuple:
    """({channel: list}, whether they are the latest) of this repository's
    releases, or ({}, False) if the platform was never published. It stops if they
    can't be read: taken as empty, every last good entry would be lost."""
    try:
        names = {channel: f"{platform_id}-apps{channel}.json" for channel in CHANNELS}
        with_lists = [release for release in published_releases(CATALOG_REPO)
                      if {a["name"] for a in release["assets"]} & set(names.values())]
        if not with_lists:
            return {}, False
        latest = fetch_json(f"{API}/{CATALOG_REPO}/releases/latest")["tag_name"]
        # If a release without lists became the latest, the newest with them counts.
        release = next((r for r in with_lists if r["tag_name"] == latest), with_lists[-1])
        assets = asset_urls(release)
        lists = {channel: fetch_json(assets[name]) for channel, name in names.items()}
        last_good_versions(lists)
        return lists, release["tag_name"] == latest
    except Exception as error:
        raise Stop(f"the lists of the latest release can't be read: {error!r}")


def last_good_versions(last_lists: dict) -> dict:
    """{uuid: {Version: entry}} of the lists already published. An older version
    has only its version, address and MD5: its name and icon are not known."""
    good = {}
    for app in (app for published in last_lists.values() for app in published["apps"]):
        versions = good.setdefault(app["uuid"], {})
        for previous in app["previous_versions"]:
            versions.setdefault(Version(previous["version"]),
                                {f: previous[f] for f in OLDER_FIELDS})
        versions[Version(app["version"])] = {f: app[f] for f in APP_FIELDS}
    return good


def check_uf2(data: bytes) -> None:
    """The rules Booster applies when it installs an app, and two more: every
    block is whole, and says which chip it is for."""
    if not data or len(data) % UF2_BLOCK:
        raise Problem("the UF2 is empty or cut")
    total, start, following, others = 0, None, None, set()
    for at in range(0, len(data), UF2_BLOCK):
        magic0, magic1, flags, address, size, _, _, family = struct.unpack_from("<8I", data, at)
        magic_end, = struct.unpack_from("<I", data, at + UF2_BLOCK - 4)
        if (magic0, magic1) != UF2_MAGIC or magic_end != UF2_MAGIC_END:
            raise Problem(f"the UF2 has a bad block at byte {at}")
        if flags & UF2_NOT_MAIN_FLASH:
            continue
        if not flags & UF2_FAMILY_PRESENT:
            raise Problem("the UF2 does not say which chip it is for")
        if family != RP2350_ARM_S:
            others.add(f"0x{family:08X}")
            continue
        if not 0 < size <= UF2_PAYLOAD_MAX:
            raise Problem(f"the UF2 has a bad block at byte {at}")
        if start is None:
            start = address
        elif address != following:
            raise Problem(f"the UF2 has a gap at 0x{following:08X}")
        following = address + size
        total += size
    if start is None:
        raise Problem(f"the UF2 is for another chip: {', '.join(sorted(others)) or 'none'}")
    if start != FLASH_START:
        raise Problem(f"the UF2 starts at 0x{start:08X}, not at 0x{FLASH_START:08X}")
    if total > APP_MAX_BYTES:
        raise Problem(f"the app has {total} bytes, over {APP_MAX_BYTES}")


def read_descriptor(url: str, uuid: str) -> dict:
    descriptor = fetch_json(url)
    if not isinstance(descriptor, dict):
        raise Problem("the descriptor is not an object")
    missing = [f for f in APP_FIELDS if f not in descriptor]
    if missing:
        raise Problem(f"the descriptor has no {', '.join(missing)}")
    if descriptor["uuid"] != uuid:
        raise Problem(f"the descriptor's UUID is {descriptor['uuid']}")
    entry = {f: descriptor[f] for f in APP_FIELDS}
    json.dumps(entry, ensure_ascii=False).encode("utf-8")  # raises if it can't be written
    return entry


def check_entry(entry: dict, assets: dict, devices: list, schema) -> None:
    try:
        schema.validate({"apps": [{**entry, "previous_versions": []}]})
    except jsonschema.ValidationError as error:
        raise Problem(f"the descriptor is not valid: {error.message}")
    for field, names in ALIASES.items():
        entry[field] = list(dict.fromkeys(names.get(name.strip().lower(), name)
                                          for name in entry[field]))
    if not entry["devices"] or not set(entry["devices"]) <= set(devices):
        raise Problem(f"the devices are {entry['devices']}, not of {devices}")
    name = f"{entry['uuid']}-{entry['version']}.uf2"
    if name not in assets:
        raise Problem(f"the release has no {name}")
    if entry["binary"] != assets[name]:
        raise Problem(f"the descriptor's binary is not this release's: {entry['binary']}")
    data = fetch(entry["binary"])
    md5 = hashlib.md5(data).hexdigest()
    if entry["md5"] != md5:
        raise Problem(f"the UF2's MD5 is {md5}, the descriptor says {entry['md5']}")
    check_uf2(data)


def check_presentation(entry: dict) -> None:
    """What the store and Booster show of an app: complete, as the Atari ST's are."""
    if not any(tag.strip() for tag in entry["tags"]):
        raise Problem("the app has no tags")
    if not DOCS_LINK.search(entry["description"]):
        raise Problem("the description has no link to the app's page on docs.sidecartridge.com")
    if not entry["image"].startswith("https://") or PLACEHOLDER.search(entry["image"]):
        raise Problem(f"the app has no icon of its own: {entry['image'] or 'none'}")
    if not fetch(entry["image"]).startswith(PNG_START):
        raise Problem(f"the icon is not a PNG: {entry['image']}")


def drop_incomplete(repo: str, versions: dict, good: dict, report) -> dict:
    """The versions without the newest ones that can't be shown. The older ones
    give only their version, address and MD5: they are not checked."""
    versions = dict(versions)
    while versions:
        newest = max(versions)
        entry, last = versions[newest], good.get(newest, {})
        if entry is last and "name" in last:
            break
        try:
            if "name" not in entry:
                raise Problem("it is now the newest version, and its name and icon can't be read")
            check_presentation(entry)
            break
        except Exception as error:
            del versions[newest]
            if "name" in last:
                versions[newest] = last
            result = "its last good entry stays" if "name" in last else "left out"
            report(f"{repo}: {entry['version']}: {error} ({result})")
    return versions


def read_app(app: dict, devices: list, schema, good: dict, report) -> dict:
    """{Version: entry} of an app's good versions. `good` is what the last lists
    have of it; report(text) takes each problem."""
    repo, uuid = app["repo"], app["uuid"]
    try:
        releases = published_releases(repo)
    except Exception as error:
        result = "its last good entry stays" if good else "left out"
        report(f"{repo}: its releases can't be read: {error!r} ({result})")
        return dict(good)

    found, kept = {}, {}
    for release in releases:
        tag, version = str(release.get("tag_name")), None
        address = f"https://github.com/{repo}/releases/download/{tag}/".lower()
        listed = {v: e for v, e in good.items()
                  if unquote(e["binary"]).lower().startswith(address)}
        try:
            assets = asset_urls(release)
            if not listed and not any(name.startswith(uuid) for name in assets):
                print(printable(f"  {repo} {tag}: nothing of this app, skipped"))
                continue
            if f"{uuid}.json" not in assets:
                raise Problem("the release has no descriptor")
            entry = read_descriptor(assets[f"{uuid}.json"], uuid)
            version = Version(str(entry["version"]))
            if version in found:
                raise Problem(f"version {entry['version']} is already in another release")
            check_entry(entry, assets, devices, schema)
            if version in good and good[version]["md5"] != entry["md5"]:
                raise Problem(f"the UF2 of {entry['version']} was replaced: a change needs a new "
                              "version. Booster refuses the published entry until then")
            found[version] = entry
            print(printable(f"  {repo} {tag}: {entry['version']} is good"))
        except Exception as error:
            # What was published from this release stays.
            stays = {**listed, **{v: e for v, e in good.items() if v == version}}
            kept.update(stays)
            result = "its last good entry stays" if stays else "left out"
            report(f"{repo} {tag}: {error} ({result})")
    versions = drop_incomplete(repo, {**kept, **found}, good, report)
    for version in sorted(set(good) - set(versions)):
        print(f"  {repo}: {good[version]['version']} is no longer released, it leaves the lists")
    if not versions:
        report(f"{repo}: no version to list")
    return versions


def is_beta(version: str) -> bool:
    return "alpha" in version.lower() or "beta" in version.lower()


def make_lists(apps_versions: list) -> dict:
    """{channel: list} from the {Version: entry} of each app."""
    apps = []
    for versions in apps_versions:
        if versions:
            newest, *older = sorted(versions, reverse=True)
            apps.append({**versions[newest], "previous_versions": [
                {f: versions[v][f] for f in OLDER_FIELDS} for v in older]})
    betas = [app for app in apps if is_beta(app["version"])]
    return {"": {"apps": apps}, "-test": {"apps": betas}, "-dev": {"apps": []}}


def printable(text: str) -> str:
    """One line that any terminal can show, whatever a release holds."""
    text = " ".join(text.split()).encode("ascii", "backslashreplace").decode()
    text = text.replace("##[", "## [")  # a command, in a GitHub workflow's log
    return text if len(text) <= 400 else text[:400] + "..."


def read_schema():
    try:
        schema = fetch_json(SCHEMA_URL)
        jsonschema.Draft202012Validator.check_schema(schema)
        if "apps" not in schema["properties"]:
            raise Problem("it is not the schema of the lists")
        return jsonschema.Draft202012Validator(schema)
    except Exception as error:
        raise Stop(f"the store's schema can't be read: {error!r}")


def build(platforms: Path, out: Path) -> int:
    paths = sorted(platforms.glob("*.json"))
    if not paths:
        raise Stop(f"no platform in {platforms}")
    schema = read_schema()
    problems, files, to_publish, changed = [], {}, [], False

    for path in paths:
        platform = read_platform(path)
        print(f"{path.stem}:")
        last_lists, latest = read_last_lists(path.stem)
        before = len(problems)
        good = last_good_versions(last_lists)
        lists = make_lists([read_app(app, platform["devices"], schema,
                                     good.get(app["uuid"], {}), problems.append)
                            for app in platform["apps"]])
        held = not last_lists and len(problems) > before
        for channel, content in lists.items():
            name = f"{path.stem}-apps{channel}.json"
            try:
                schema.validate(content)
            except jsonschema.ValidationError as error:
                raise Stop(f"{name} is not valid: {error.message}")
            text = json.dumps(content, ensure_ascii=False, indent=2) + "\n"
            files[name] = text.encode("utf-8")
            same = content == last_lists.get(channel)
            if not held:
                to_publish.append(name)
                changed = changed or not same or not latest
            print(f"  {name}: {len(content['apps'])} app(s), {'unchanged' if same else 'changed'}")

    out.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (out / name).write_bytes(data)
    for problem in problems:
        print(printable(f"PROBLEM: {problem}"))
    if "GITHUB_OUTPUT" in os.environ:
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write(f"publish={'true' if changed else 'false'}\n"
                         f"files={' '.join(to_publish)}\n")
    return 1 if problems else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--platforms", type=Path, default=ROOT / "platforms",
                        help="folder with a file for each platform")
    parser.add_argument("--out", type=Path, default=ROOT / "dist",
                        help="folder the lists are written to")
    args = parser.parse_args()
    try:
        return build(args.platforms, args.out)
    except Stop as error:
        print(printable(f"STOPPED, nothing written: {error}"))
    except Exception:
        # Python's own exit code for this is 1, which here means written.
        traceback.print_exc()
    return 2


if __name__ == "__main__":
    sys.exit(main())
