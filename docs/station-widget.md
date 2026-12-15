# Tracker station packaging

The AC+ Front Panel Manager owns display firmware and art. This source
tree retains the optional station protocol and stock-display startup.
Use the released 0.2.2 ZIP with AC+ 0.51.10. Its exact settings archive
is preserved with the release inputs. Public builds use a separate
development version and omit the illustration from the elevation editor.
They require separate qualification before use on a receiver.

Build the Home provider from the seven unchanged files listed in
`tools/build_desktop_view.py`. The pinned Home build checks the full
archive digest, including its historical source metadata. For offline
review with the verified runtime, geoid grid and dependency wheels, run
`python3 tools/build_optional_station.py INPUTS OUTPUT.zip HEAD` from a clean checkout.

## Historical release notes

# Tracker station widget review

The private 0.2.0 candidate pairs the Tracker Home desktop provider with the Ascent VRX Max WF runtime and station settings. It is for offline integration tests. No public release, AC+ admission or fresh receiver installation is implied.

Use a full Tracker checkout with the provider commit and the verified outputs of the private station recovery build. The input directory must contain `tracker-max-payload.tgz` and `settings.tgz`. The builder checks both against their independent SHA-256 pins and recreates the provider from its committed source. Use an existing output directory.

```sh
python3 -B tools/build_station_widget.py INPUTS OUTPUT
```

The expected output is `ascent-tracker-0.2.0.zip` with SHA-256 `5a4cc566c4379af22b9abc0abc492a49d6f7a05c20bcbcde6074499f22f89922`. The package contains exactly three members.

- `widget-package.json` identifies the unified release.
- `ascent-tracker-home-view-46c5e91.zip` preserves the reviewed Home provider byte for byte.
- `ascent-tracker-0.2.0-bundle.zip` records the hardware definition, station source and two input digests alongside the station archives.

This candidate includes no panel firmware, AAT firmware image, private position file or retained device archive. Loading it requires separate host verification of the selected hardware, startup ownership, available storage, preserved user settings, paired release receipts and recovery. Existing legacy stations retain their original recovery path.

## Optional Ascent VRX Max WF and Ascent VRX Max HF review build

Pass `--dual-max` to assemble version 0.2.1. The two explicit hardware profiles share one station payload and identical settings. The Home provider and runtime stay byte-identical to 0.2.0. Rebuild the settings from the pinned commit to capture the new source receipt. The builder rejects mixed inputs in either direction.

Use Python 3.12.3, a full Tracker checkout and the same verified dependency wheels as the original recovery build. Set `WHEELS` to their directory and `INPUTS` to the original 0.2.0 build inputs. From the repository root run the following in a fresh scratch directory.

```sh
scratch=$(mktemp -d)
rev=45709e7a2468e2e1f45cd2b8ab860f4d693bdbd4
mkdir "$scratch/tools" "$scratch/inputs"
cp "$INPUTS/tracker-max-payload.tgz" "$scratch/inputs/"
git show "$rev:tools/build_station_settings.py" > "$scratch/tools/build_station_settings.py"
GIT_DIR="$(git rev-parse --absolute-git-dir)" python3 -IB "$scratch/tools/build_station_settings.py" \
  "$scratch/inputs/settings.tgz" --revision "$rev" --wheels "$WHEELS"
python3 -B tools/build_station_widget.py "$scratch/inputs" "$scratch" --dual-max
```

The settings builder verifies both wheels. Expected SHA-256 digests follow.

| Artifact | SHA-256 |
| --- | --- |
| `settings.tgz` | `8528ca3d792bd08828022435e343731bcbdc5ff2c60477c615e402dbcbfbb231` |
| `ascent-tracker-0.2.1-bundle.zip` | `05ec8d2282ae6d79263d6bb8df195c2843a288430cac0932fd560b3bc70b8447` |
| `ascent-tracker-0.2.1.zip` | `c2a01603c1a14df931096ac0ff6f92dde1fedd00a02fdd2c06199b489b3f7798` |

The profile declarations describe the package contents. Physical qualification remains separate for each model.
