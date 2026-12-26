# Changelog

Notable changes to this project, newest first.

## 0.6.1 - 2026-12-26

### Fixed

- `git_workspace_backup`: rendered non-BMP Unicode and `DEL` characters as valid TOML 1.0 in
  `--mode init`, replaced the config-creation check-then-write with atomic `create_bytes`
  and escaped paths in refusal messages, rejected NTFS reparse points and `fstat` mismatches
  when opening regular files on Windows, caught `RecursionError` on deeply nested standalone
  configs, and guarded linked-worktree `commondir` resolution against `OSError`.
- Removed references to unshipped internal tools from `git_workspace_backup` docs, comments,
  and tests, and added standalone coverage for launcher-mode `install`.

## 0.6.0 - 2026-12-26

### Added

- `run_lock`: private lock folders on Windows with inherited ACLs.

### Changed

- `git_workspace_backup`: escaped external paths and globs, streamed `extras.zip` with
  ZIP64 support, and hardened Windows path and spool handling.

## 0.5.0 - 2026-12-17

### Added

- Bundled `os_schedule_gen`: exposes `--env KEY=VAL`, `--stdout`, automatic creation of
  missing `--output-dir` directories, and hourly, interval, and multi-day schedules.
- Bundled `bounded_run`: `cpu_observer` reports the child's CPU seconds from its reap.

### Changed

- Bundled `os_schedule_gen`: raised the default run-time ceiling from 3 hours to 4 hours.

### Fixed

- `git_workspace_backup`: treats a source file deleted mid-run beneath the unchanged root
  (judged as the read opens) as vanished rather than a failure, and documents the vanished
  class's three known limits.
- Bundled `bounded_run`: the reap hook holds no reference back to its `Popen` instance,
  and non-finite or non-positive timeouts are rejected before spawning.

## 0.4.0 - 2026-12-07

### Added

- `git_workspace_backup --mode status` now flags a loaded LaunchAgent whose launch
  constraint (LWCR) is keyed on the interpreter's code hash (`cdhash`), since an
  interpreter upgrade stops the agent's next launch.
- The bundled `bounded_run` library gains a process-tree memory bound (`memory_limit=` on
  `run_bounded`, failing closed with `MemoryWatchFailed` when the tree cannot be observed)
  and a streaming entry point (`stream_bounded`) that keeps the same tree-kill and
  memory-bound guarantees while streaming child output.
- The bundled `launchd_agent` library gains `disable_agent`, `enable_agent`, `is_disabled`,
  `parse_disabled`, `installed_plist`, `parse_daily_at`, `print_fields`, and the LWCR
  classifier (`lwcr_key`, `lwcr_needs_attention`, `LWCR_CDHASH_REASON`), plus `apps=`
  (`AssociatedBundleIdentifiers`) and `environment=` on `build_keepalive_plist`.
- The bundled `os_schedule_gen` library's `build_launchd_plist` gains `environment=` for
  extra `EnvironmentVariables` entries beside `PATH` and `apps=` (`associated_entry`,
  `ASSOCIATED_KEY`, `NO_APPS`) for `AssociatedBundleIdentifiers`.

### Changed

- `launchd_agent.install_agent` now runs `launchctl enable` before `bootstrap`, so
  reinstalling a previously disabled agent switches it back on. An empty `path_value` in
  `build_keepalive_plist` or `build_launchd_plist` writes no `PATH` key instead of a blank
  one.
- `README.md` clarifies `SNAPSHOT` in the setup section's `--mode verify` command, and
  `git_workspace_backup.md` drops time-relative phrasing.

### Fixed

- `git_workspace_backup --mode status`, post-promote confirmation in `--mode run`, and
  pruning now read `MANIFEST.json` beneath the destination with `O_NOFOLLOW_ANY`,
  `O_NONBLOCK`, `O_NOCTTY`, and a 64 MiB size cap, refusing symlinked, non-regular, or
  oversized manifests before hashing.
- `git_workspace_backup` now refuses binary LaunchAgent plists whose `ProgramArguments`
  entries contain embedded NUL bytes with `AgentArgsError` instead of an unhandled
  `ValueError`, and bounds reads of the machine identity file to `IDENTITY_READ_LIMIT`
  (4 KiB) before decoding.
- `launchd_agent.installed_plist` wraps all plistlib parse errors (including unknown XML
  encodings and deeply nested plists) as `LaunchdError` rather than letting tracebacks
  escape, and `lwcr_key` recognizes a `cdhash` nested under `$and` when no `$or` or `$not`
  is present.
- `bounded_run` bounds each memory-watchdog tree walk, fixes stream teardown and
  interrupt-lock races, and resolves cross-platform test failures on Linux and Windows.

## 0.3.0 - 2026-11-17

### Added

- `git_workspace_backup --mode verify --snapshot DIR` checks one snapshot folder in the
  destination. The manifest must hash to the sha256 this machine's ledger recorded for
  that snapshot, and every file the manifest lists, `RESTORE.md` included, must match its
  sha256 and size; an unlisted file fails it, except a `.DS_Store`, which is noted, and an
  unlisted folder is reported once, not looked inside. A file whose size is not its
  entry's is reported changed without being read, and an `.icloud` placeholder is left
  unjudged only while its file is missing. Every output line escapes the characters a
  terminal would act on in a name, and a manifest name that cannot be encoded is refused
  with exit 2, never a traceback. Success prints `verified: <name> (<n> files)` and exits 0. A folder the ledger has no
  entry for is checked against its own manifest but never verifies, since nothing then
  vouches for the manifest. A file iCloud has offloaded, or one whose read stalls, is
  reported and left unjudged rather than waited on. It takes `--destination` too, and
  then reads neither the checkout nor its configuration. The restore steps now start
  with it, and the verify command in each snapshot's `RESTORE.md` names `--destination`,
  so it works from another clone. See "Verifying a snapshot" in `git_workspace_backup.md`.
- The bundled `atomic_write` library gains `create_bytes`, which makes a file that must
  never be written over: it hard-links a finished staging file into place, so of two
  writers racing to create the file exactly one wins and the other gets
  `FileExistsError`. It needs a file system with hard links. Its default mode is `0o644`,
  so a secret must pass `mode=0o600`.
- The bundled `atomic_write` library gains `read_bytes_nofollow`, which reads only the
  regular file a path itself names: it refuses a symlink (or, on Windows, a reparse
  point), a non-file, a file swapped in between its check and its open, and a file over
  `max_bytes`, each as a `ReadRefused`. `atomic_write.md` states what it does not
  guard against.
- Newly bundled: `run_lock` and `launchd_agent`, which the backup now uses, and
  `suite_select`, which its test runner uses. `launchd_agent` refuses a label that could
  name another service target, a `/` or a leading `-` in it, before `launchctl` runs and
  before any plist is written.

### Changed

- The backup's run lock is the bundled `run_lock` library's, taken and probed with
  `private=True`: a symlink at its path, or a lock file that is not a regular file of
  this user's with a single link, is refused, and a run creates it `0600`, in a `0700`
  folder when it has to make one, refusing anything else planted where that folder goes.
- `install` and `uninstall` load, unload, and read the backup's LaunchAgent through the
  bundled `launchd_agent` library. The plist is written before anything is unloaded, and
  every failure, a `launchctl` that cannot be run included, is one `ERROR:` line naming
  what launchd answered, with exit 2, never a traceback.
- `atomic_write` creates its staging file `0600` when the file it publishes has a mode to
  carry, so the bytes are never readable more widely on disk than the published file.
- `bounded_run.md` records that the Windows job-object path, its three live tests
  included, now passes on a Windows runner at 100% branch coverage, where it said before
  that the path had not yet run on Windows.
- Tests and comments only otherwise: the property tests load a Hypothesis profile
  renamed `deterministic`, invisible characters in tests are written as escapes, unused
  `noqa` comments are removed, and comments and docstrings gain serial commas.

### Fixed

- The bundled `pyproject_config` reports a hostile `pyproject.toml` as a `ConfigError`
  rather than a traceback: a document nested too deeply for the TOML parser, and a
  configured entry holding a NUL, among them. An entry that cannot be resolved is named
  by its 1-based position, never by its value.

## 0.2.2 - 2026-11-10

### Changed

- The license is now two files. `LICENSE` holds the GNU AGPL v3 text exactly as the Free
  Software Foundation publishes it, so GitHub and other tools recognize it. `NOTICE` holds
  the copyright line and the "or any later version" grant. The terms are unchanged:
  AGPL-3.0-or-later.

## 0.2.1 - 2026-11-09

### Added

- `bounded_run`'s `run_bounded` takes `inherit_stderr=True`, which gives the child the
  caller's own stderr instead of a pipe, so a long run's progress lines appear as they
  are written rather than when it ends. The result's `stderr` is then `""`.

### Fixed

- Two of `bounded_run`'s tests failed on Windows and now run only where their subject
  does. The check that an unkillable `ps` is abandoned runs on POSIX alone, as its only
  caller does, and the late-tracking live test waits for a grandchild process on POSIX
  alone, since on Windows the child is still suspended at that point.

## 0.2.0 - 2026-11-02

### Added

- `os_schedule_gen` replaces the `schedule_artifacts` library, under the new name. It now
  has a small command line that renders one daily or weekly schedule into the files for
  Task Scheduler, a systemd user timer, a launchd agent, and a crontab line, with a
  `samples/` folder showing each. Its `--help` prints no default beside the on/off
  `--force`. Its default job names are now `\Maintenance\WeeklySweep`, `weekly-sweep`, and
  `local.weekly-sweep`. The backup passes its own label, so its agent is unchanged.
- `os_schedule_gen.build_task_xml`, `build_systemd_units`, and `build_cron_line` now take a
  daily schedule as well as a weekly one, and keyword arguments for the job's arguments and
  working directory. `build_task_xml` also takes a `task_name`, a description, an
  execution limit, and a logon type, and raises `ValueError` for a `task_name` that is not a
  task path: a leading `\`, then `\`-separated segments, each held to the set a systemd unit
  name is held to (letters, digits, `.`, `_`, and `-`, starting with a letter or digit).
  `build_systemd_units` also takes a unit name, a description, and a time limit, and
  raises `ValueError` for a unit name outside that set.
  `build_launchd_plist` also takes a working directory and log paths.
- `stdio_utf8.spell_unsafe` spells each character a terminal would act on (control
  characters, direction marks, embeddings, overrides, isolates, and the line and paragraph
  separators) as its escape.
- `help_formatter` gains `UnsetHidingFormatter` and `RawNoneHidingFormatter`, which leave
  an unset option's default out of `--help`.

### Fixed

- `os_schedule_gen.build_launchd_plist` and `launchd_plist_path` now raise `ValueError` for
  a label outside the set a systemd unit name is held to. A label such as `../../etc/x`
  used to produce a plist path outside `~/Library/LaunchAgents`. The backup was not
  affected: its label is fixed.
- `bounded_run` no longer waits without a bound for an overdue `ps` snapshot to be reaped.
  On a loaded macOS machine `ps` could sit for minutes after being killed, which held up
  the tree kill that asked for the snapshot. It now gives the reap one second and then
  abandons it.
- `pip install '.[test]'` now works: the project declares a build system, and installs its
  metadata and the test extra without trying to package the tool folders.

### Changed

- `git_workspace_backup --help` no longer prints `(default: False)` beside `--if-due` and
  `--dry-run`, nor `(None)` in the help for `--keep`, `--destination`, and `--repo`. When
  either flag is omitted, the parsed value is now `None` rather than `False`, and each mode
  reads it as false.

### Documentation

- The README has an install section that creates a virtual environment and installs the
  test extra, and the test instructions use it.
- The README shows an iCloud Drive `destination`, a command that lists the checkout's
  gitignored paths before the first install so each can go into `extras` or `regenerable`,
  and that `status` exits 2 until the agent is installed and its first run has recorded a
  result.
- Comments, docstrings, the guides, and the vendored libraries' documents were reworded for
  readers new to the project, and the test fixtures use neutral folder names.
- `pyproject.toml` no longer carries configuration for checks that do not ship with this
  repository.

## 0.1.0 - 2026-10-22

- Initial release.
