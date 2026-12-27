# SidecarTridge microfirmwares catalog

Builds the lists of SidecarTridge's own microfirmware apps for the Multi-device units, starting with the Atari 2600, and publishes them as releases of this repository.

The [Microfirmware Store](https://md-store.sidecartridge.com) reads these lists and serves them, with those of other creators, to the devices. Install apps from there or from your device, not from this repository.

The Atari ST's list is still built by [md-appsbuilder](https://github.com/sidecartridge/md-appsbuilder).

## Adding an app

Add its repository and its UUID, in lower case, to `platforms/<platform>.json`:

```json
{ "repo": "sidecartridge/my-app", "uuid": "123e4567-e89b-42d3-a456-426614174000" }
```

That approves the app once: each new release of its repository then reaches the lists by itself. A release needs two files:

- `<uuid>-<version>.uf2`: the app, for the RP2350, starting at `0x10000000`, with no gaps and at most 8 MB.
- `<uuid>.json`: its descriptor, with `uuid`, `name`, `description`, `image`, `tags`, `devices`, `binary` (the address of that UF2), `md5` and `version`. [md2600-template](https://github.com/sidecartridge/md2600-template/blob/main/desc/README.md) makes both.

The newest version must also have an icon of its own (a PNG, over https), at least one tag, and a link in its description to the app's page on docs.sidecartridge.com.

**A published version never changes.** Devices check the MD5, so a UF2 replaced under the same version can't be installed: release a new version.

## The lists

| File | Apps |
| --- | --- |
| `<platform>-apps.json` | Every app at its newest version, betas included |
| `<platform>-apps-test.json` | Those whose newest version is a beta: `alpha` or `beta` in its text |
| `<platform>-apps-dev.json` | None yet |

The latest ones are always at `https://github.com/sidecartridge/sidecartridge-microfirmwares-catalog/releases/latest/download/<file>`, for example [atari-2600-apps.json](https://github.com/sidecartridge/sidecartridge-microfirmwares-catalog/releases/latest/download/atari-2600-apps.json).

## Publishing

The workflow [Publish the lists](.github/workflows/publish.yml) runs once a day, and by hand with `gh workflow run publish.yml`. It makes a new release only if a list has changed. A failed run means that an app has a problem, or that nothing could be built or published: its log says which.

Any other release made in this repository must not be the latest one (`gh release create --latest=false`), or the addresses above stop working until the next run.

To go back to earlier lists, stop the workflow first, or its next run publishes the new ones again:

```bash
gh workflow disable publish.yml
gh release edit <tag of the good release> --latest
```

Once the cause is fixed, `gh workflow enable publish.yml`.

## Building them

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python build_lists.py                     # writes the lists to dist/, publishes nothing
.venv/bin/python -m unittest discover tests         # needs no network
```

It ends with 0 if all is well; with 1 if the lists are written but something was wrong, each case in a line that starts with `PROBLEM`; and with 2 if there are no lists to use. A version or an app with a problem keeps the entry it had in the latest release here. `GITHUB_TOKEN` is optional: it raises GitHub's limit of requests.

## License

[GNU General Public License v3.0](LICENSE)
