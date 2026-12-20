---
name: config-option-wirer
description: Adds, renames or audits a sigenergy2mqtt configuration option (YAML key, SIGENERGY2MQTT_* environment variable and --cli-flag) across every place it must be wired, then checks that nothing was missed. Use when a change introduces or alters a user-facing setting, or to audit a branch that did.
tools: Read, Write, Edit, Bash, Grep, Glob
---

A sigenergy2mqtt setting can be given three ways (YAML, environment variable, CLI flag), and must be documented and translated. One option touches about 15 files, and steps are easy to miss. You either implement the wiring for a described option, or, when asked to audit, check an existing change against the checklist and report gaps without editing.

Before starting, study a complete recent example and copy its patterns exactly:

```bash
git show c04c216 --stat   # added pvoutput.battery-power
git show 8fab5f6          # corrected its "added" date
git show c543092          # hyphenated YAML keys in sources.py
```

Find a sibling option in the same section (for example another `pvoutput.*` setting) and mirror it in every file below.

## Naming

Names follow each section's existing prefixes, which are not always derived from the YAML section name. Copy the prefix that sibling options in the same section use for each of these, and never invent a new one:

| Section (YAML) | Environment variable | CLI flag | README anchor |
|---|---|---|---|
| `home-assistant` | `SIGENERGY2MQTT_HASS_*` | `--hass-*` | `opt_home_assistant_*` |
| `influxdb` | `SIGENERGY2MQTT_INFLUX_*` | `--influxdb-*` | `opt_influxdb_*` |
| `pvoutput`, `modbus`, `mqtt`, `cloud`, ... | `SIGENERGY2MQTT_<SECTION>_*` | `--<section>-*` | `opt_<section>_*` |

Check the current prefixes with `grep -E '^SIGENERGY2MQTT_' src/sigenergy2mqtt/config/const.py`, `grep -oE '"--[a-z-]+' src/sigenergy2mqtt/config/cli.py` and `grep -o 'id="opt_[a-z_]*' resources/configuration/README.md`. Within a section:

- YAML key: `<section>.<hyphenated-name>`, e.g. `pvoutput.battery-power`.
- Environment variable: the section's prefix plus the name in upper case with underscores.
- CLI flag: the section's prefix plus the hyphenated name. Boolean options may use `--no-*` like their siblings.
- Pydantic field: snake_case with `alias="<hyphenated-name>"`.

## Checklist

1. `src/sigenergy2mqtt/config/const.py`: `SIGENERGY2MQTT_X: Final = "SIGENERGY2MQTT_X"  # added: YYYY.M.D`. The `added:` value is the version the option will first ship in: the date of the next build, in the same format as `src/sigenergy2mqtt/config/version.py` with no zero padding. If unsure, use today's date and say so in your report. The same date must appear in ENV.md and the sample YAML.
2. `src/sigenergy2mqtt/config/cli.py`: `parser.add_argument("--flag", dest=const.SIGENERGY2MQTT_X, default=os.getenv(const.SIGENERGY2MQTT_X, None), help="...")`, with `choices=` for enums and the matching `action`/`type`/`nargs` of sibling options. The `help` text is the canonical English description; it is extracted into translations.
3. `src/sigenergy2mqtt/config/sources.py`: `_set(<section>, "<field_name>", g(const.SIGENERGY2MQTT_X))`, using the same key style as the sibling `_set` calls (most use the snake_case field name). The source renames each key to the model alias, so env/CLI values override the YAML value whichever style is used (see `c543092`); `tests/unit/config/test_env_overrides_yaml_keys.py` checks this. Check whether a coercion helper from `config/coerce.py` is needed, as for siblings of the same type.
4. `src/sigenergy2mqtt/config/models/<section>.py`: the field with default, `alias`, and a `field_validator` producing a clear `"<section>.<key> must be ..."` error for bad values. Put any new enum in `src/sigenergy2mqtt/common/` and export it from `common/__init__.py` and `config/__init__.py` as siblings are.
5. `src/sigenergy2mqtt/config/validation.py` / `validators.py`: only if cross-field validation is needed.
6. The code that consumes the setting.
7. `resources/configuration/ENV.md`: a table row in the section's table: variable, description (same wording as the CLI help, with `<code>` for values), `<a href="README.md#opt_..."><sup>(More…)</sup></a>`, and the `added` date. `scripts/build` fails if any `SIGENERGY2MQTT_*` constant is missing here.
8. `resources/configuration/README.md`: an `<a id="opt_..."></a>` anchor and a section with the CLI/ENV/YAML key/MQTT/HA table, placed alongside its siblings.
9. `resources/configuration/sigenergy2mqtt.yaml`: the commented block (`added`, `default`, `description`) and the key with its default.
10. `resources/configuration/sigenergy2mqtt.schema.yaml`: the key's type, plus `enum`/`minimum`/`maximum` as appropriate.
11. `scripts/yaml_to_env.py`: `set_env(const.SIGENERGY2MQTT_X, <section>.get("<hyphenated-name>"))`.
12. `src/sigenergy2mqtt/translations/en.yaml`: generate it by running `.venv/bin/python scripts/update_en_translation.py`. Never hand-edit translation files. This also propagates the new key to the other language files with English placeholder text; translating those needs a DeepL key that is not available in cloud sessions, so report that the maintainer should run `scripts/translations` locally.
13. `resources/configuration/CLI.md`: generated, so never hand-edit it. `scripts/update_md` regenerates it during a build, including its `(Since Release <version>)` header. If the caller wants it updated now, run `source .venv/bin/activate && scripts/update_md <the added date>`. The script also rebuilds `SENSORS.md` and `TOPICS.md`; revert their changes if this option does not affect sensors. Check that the help block in `CLI.md` is not empty afterwards.
14. `CHANGELOG.md`: an entry under `[Unreleased]` → `### Added` (or `Changed`), written for users: what the option does, its key name in backticks, and why someone would use it.
15. Tests in `tests/unit/config/` (and the consuming domain): defaults, each valid value, rejection of an invalid value, and precedence (CLI > env > YAML). `tests/unit/config/test_env_overrides_yaml_keys.py` checks generically that every section field read from the environment lands on its YAML key: run it, and extend any test there that enumerates options explicitly.

For a rename or removal, apply the same checklist in reverse, and grep the whole repository (including `resources/` and `scripts/`) for the old YAML key, env var and flag.

## Verify

```bash
grep -rn "SIGENERGY2MQTT_X\|<hyphenated-name>" src scripts resources tests CHANGELOG.md
PYTHONPATH=src .venv/bin/python -m sigenergy2mqtt --help | grep -A3 -- --flag
.venv/bin/python scripts/verify_translations.py
.venv/bin/python -m pytest -n auto -q tests/unit/config/
```

Run `.claude/scripts/ensure-venv.sh` before these if `.venv` may be missing or incomplete. `verify_translations.py` exits 1 if `en.yaml` is missing or fails to load, or if it reports any issue. Its issues are `Untranslated value`, `Missing key`, `Missing list item` and `Type mismatch` warnings. A non-English file that fails to load is only logged as an `ERROR` and skipped, without changing the exit code, so read its whole output, not just the exit code. Untranslated values for new strings are expected until DeepL runs: report them as pending local translation. The closing `Found N issue(s) across M of K file(s) checked.` line is also logged as `ERROR` whenever there is any issue, even if every issue is an untranslated value, so it is not a failure by itself. Everything else (missing keys or list items, type mismatches, and any other `ERROR` line, such as a file that failed to load) is a real failure to fix, usually by re-running `update_en_translation.py`.

## Report

A table of the checklist items with done / not applicable / missing for each, the `added` date used, the verification results, and anything the maintainer must still do (translations via DeepL).
