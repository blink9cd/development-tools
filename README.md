# development-tools

Small, local tools for working with a git workspace. Each tool lives in its own folder with
its own guide; the folders beside it that hold no tool are the shared libraries the tools and
their tests use, shipped with their own tests.

| Tool | What it does |
| --- | --- |
| [`git_workspace_backup`](git_workspace_backup/git_workspace_backup.md) | A daily, verified backup of a git checkout's un-pushed work, normally to iCloud Drive |

## Install

Clone this repository anywhere outside the one you want backed up:

```bash
git clone <repository-url> development-tools
```

Every command below runs from the clone's root, so `cd development-tools` first.

Needs Python 3.12 or newer. Install into a virtual
environment, because Homebrew and Debian Python refuse a
system-wide `pip install`:

```bash
python3 -m venv .venv
# shellcheck source=/dev/null # the activate script exists only once the line above has run
source .venv/bin/activate
pip install '.[test]'
```

The commands below assume the venv is active, so `python`
is the venv's interpreter.

The stock `python3` on macOS is older than 3.12, and `pip install` then refuses the project.
Create the venv with a 3.12 or newer interpreter instead, for example `python3.12 -m venv .venv`
with one from python.org or Homebrew. The `test` extra installs Hypothesis, which only the
tests need; the tools themselves use the standard library alone.

## git_workspace_backup

A remote holds only what was pushed to it. Every other branch, every stash entry, and the
gitignored files you could not rebuild live on one disk. Once a day this tool copies that set
into a destination folder, normally in iCloud Drive:

- every ref in the checkout (branches, tags, and the stash), each linked worktree's `HEAD`, and
  every stash entry's commit, as a git bundle;
- the gitignored files you list, and the files you list under your home folder and under
  `~/.claude`, as one zip;
- a `MANIFEST.json` saying what the snapshot holds, and a `RESTORE.md` with the steps that
  restore it.

Each snapshot is verified by restoring it into a scratch folder before it is promoted. Old
snapshots are pruned only through a ledger the tool keeps, so it prunes only snapshots it
recorded. `--mode status` judges the destination, and asks iCloud whether the newest snapshot
has actually been uploaded. Uncommitted changes are listed in the manifest, never captured.

### Requirements

- macOS 11 (Big Sur) or newer: launchd schedules the daily run, and `osascript` posts the
  failure notification and reads iCloud's upload state. The floor is the newer of the two
  system features the tool depends on, taken from Apple's release history rather than
  measured on an old release: install loads and removes the agent with `launchctl bootstrap`
  and `bootout`, which arrived in OS X 10.10, and the archive's reads refuse a symlink
  anywhere in a path with `O_NOFOLLOW_ANY`, which arrived in macOS 11.
- Python 3.12 or newer, in the virtual environment [Install](#install) sets up.
- git 2.36 or newer on `PATH`. A restore also needs `unzip`.
- For the upload check, a destination inside iCloud Drive. A destination elsewhere still
  works, and `status` notes that the check does not apply.

### Setting it up

Run `--mode init` against the repository you want backed up to scaffold a standalone
`.workspace-backup.toml` at its root (or put a `[tool.workspace_backup]` table in its root
`pyproject.toml`). Below, `~/your-repo` stands for its path, which must be absolute or start
with `~/`; a linked worktree's path means its primary checkout. Run each command from the
clone's root, with the venv active.

`--mode init` runs `git status --porcelain --ignored=matching` on your checkout, lets you
classify each ignored path as `extras` (back it up), `regenerable` (deliberately not), or
`skip`, prompts for the destination directory, and previews the resulting
`.workspace-backup.toml` before writing (pass `--apply` to write non-interactively):

```bash
python git_workspace_backup/git_workspace_backup.py --mode init --repo ~/your-repo
python git_workspace_backup/git_workspace_backup.py --mode run --dry-run --repo ~/your-repo
python git_workspace_backup/git_workspace_backup.py --mode install --repo ~/your-repo
python git_workspace_backup/git_workspace_backup.py --mode status --repo ~/your-repo
python git_workspace_backup/git_workspace_backup.py --mode verify --snapshot "$SNAPSHOT" --destination "$(dirname -- "$SNAPSHOT")"
```

The dry run prints the plan and writes nothing. Install writes a per-user launchd agent and
loads it, recording the absolute paths of the interpreter, the script, the repository, and the
destination; if any of them moves, or you change `destination`, run install again. The agent
runs daily at the install's `--time` and again at login, and loading it starts a run unless
today already has a complete snapshot. Until the agent is installed and that run has recorded
its result, status exits 2: it has nothing to judge. Run status once that run has finished:
install prints the status command to use, carrying both of the agent's pins, `--repo` and
`--destination`. Status judges the folder its own options or the configuration name, and
flags it when that folder is not the destination the installed agent has pinned. Before
restoring a snapshot, set `SNAPSHOT` to that snapshot folder's path and run verify (see
[Restoring](#restoring)).

There is one agent per account: its launchd label is fixed, so installing for a second
repository replaces the agent the first install loaded, and backs up only the second. Install
ends by naming the repository the agent now backs up. Every option, the exit codes, and what
status judges are in
[`git_workspace_backup/git_workspace_backup.md`](git_workspace_backup/git_workspace_backup.md).

### If a run fails with "Operation not permitted"

An `EPERM` on the destination means macOS's privacy controls refused the process the agent
runs. Grant it access under Privacy & Security in System Settings (macOS 13 and later), or
under Security & Privacy, on its Privacy tab, in System Preferences (macOS 11 and 12): Full
Disk Access covers every protected folder, and a Files and Folders entry for the destination
is enough where one is offered.

Which process that is depends on how your Python was built. A virtual environment's
`python` is only a link, and on a framework build, such as Homebrew's or python.org's,
the file it resolves to is itself only a launcher stub: the process macOS judges is the
`Python.app` inside the framework, at `<sys.base_prefix>/Resources/Python.app`. On any other
build it is the resolved interpreter. Run this with the venv active, so it uses the interpreter
you installed with, to print the one to grant:

```bash
python -c 'import os, sys; app = os.path.join(sys.base_prefix, "Resources", "Python.app"); print(os.path.realpath(app if os.path.isdir(app) else sys.executable))'
```

A Homebrew upgrade of Python changes that path, so grant the new one again after each
upgrade. Before granting anything, confirm which client macOS actually denied, in its privacy
log, from shortly after a failed run:

```bash
log show --last 1h --predicate 'subsystem == "com.apple.TCC"'
```

Then wait for the next run, or install again to start one, and run status.

### Uninstalling

```bash
python git_workspace_backup/git_workspace_backup.py --mode uninstall --repo ~/your-repo
rm -r ~/.workspace_backup
```

Uninstall stops and removes the agent, prints which repository it was backing up, and keeps
every snapshot and all recorded state. The second command finishes the job by hand:
`~/.workspace_backup` holds the run records, the ledger that pruning trusts, this machine's
identity file, the staging folder runs build in, and the agent's logs, never a finished
snapshot. The tool keeps that folder readable by your account alone, and a run refuses one
that another account owns or can write. Pruning happens in runs, and only through the ledger,
so once it is gone no run prunes the snapshots already in the destination: they are yours to
keep or delete. If you install again later, the new ledger starts empty, and status flags each
old snapshot folder named for this machine's label as a problem, one its ledger does not
track: check each, and keep or delete it by hand.

### Configuration

The tool first looks for a standalone `.workspace-backup.toml` at the root of the repository
`--repo` names (top-level keys, no `[tool.workspace_backup]` header required), and falls back
to a `[tool.workspace_backup]` table in the nearest `pyproject.toml` at or above that root.
Unknown keys are refused. Non-Python repositories can use `.workspace-backup.toml` directly
without creating a `pyproject.toml`. The sample,
[`git_workspace_backup/samples/sample-config.toml`](git_workspace_backup/samples/sample-config.toml):

```toml
[tool.workspace_backup]
destination = "~/backup-sample"
keep = 3
extras = []
regenerable = ["**/__pycache__"]
claude_files = ["settings.json"]
home_files = []
rearm_commands = [
  "python tools/example_hooks.py --install",
  "python <path to git_workspace_backup.py> --mode install --repo <path to your repo>",
]
setup_doc = "docs/EXAMPLE_SETUP.md"
```

| Key | Meaning |
| --- | --- |
| `destination` | Required. The folder snapshots go into: absolute, or starting with `~/`. Its parent must exist. |
| `keep` | Complete snapshots to retain, at least 1. |
| `extras` | Gitignored files in the checkout that cannot be rebuilt, archived under `workspace/`. |
| `regenerable` | Gitignored paths deliberately not backed up. `status` reports any gitignored path in neither list, so each one is a decision. |
| `claude_files` | Files under `~/.claude` to archive, under `claude/`. |
| `home_files` | Files under your home folder to archive, under `home/`. |
| `rearm_commands` | The commands `RESTORE.md` lists for setting the restored checkout up again. Absent, it lists only this tool's install line, naming this clone's script and, with `--repo`, your repository, both where they were when the snapshot was taken. A listed set replaces that line, so include it, with `--repo`. |
| `setup_doc` | Optional: a setup document in the checkout, as a relative path, that `RESTORE.md` points the restorer to. |

List entries are relative paths. The guide's *Configuration* section has the full rules for
each key.

The sample's `destination` is a scratch folder, so trying it out touches nothing you keep.
For the upload check, point it at a folder in iCloud Drive instead, whose parent is iCloud
Drive's own folder:

```toml
destination = "~/Library/Mobile Documents/com~apple~CloudDocs/workspace-backup"
```

The sample lists `settings.json` only to show the key's shape. Claude Code's `settings.json`
can hold API keys in its `env` map; list it only when yours does not. If you do not use
Claude Code or do not have `~/.claude/settings.json`, set `claude_files = []`, because a
missing entry makes the run exit 1 as incomplete.

#### Who chooses what leaves the machine

The table lives in the repository being backed up, so
whoever can change that file, a merged pull request included, chooses which files the next run
copies out. Only the destination is pinned: install bakes it into the agent, and a later edit to
`destination` takes effect only when you install again. Every other key is read afresh on each
run, so review a change to the table as you would a change to a script that runs daily with your
account's access.

### What a snapshot holds, and what never to list

When the home folder holds Claude Code's auto-memory repositories, under
`~/.claude/projects/<project>/memory`, every memory repository with commits is bundled beside
the checkout's, on every run: no key turns it off, and with none there, nothing is.

Never list a credential store, a `.env` file, a private key, or a `settings.json` whose `env`
map holds keys, under any of `extras`, `claude_files`, or `home_files`. A gitignored secret
belongs in `regenerable`, which records the decision not to back it up. The bundles and the
archive are not encrypted: a snapshot is exactly as private as the destination folder, and
whatever protection that folder's storage gives it is the only protection it has.

### Restoring

Each snapshot carries its own `RESTORE.md`, rendered from its manifest: shell blocks that
check the restore folder first, restore each bundle, check the recorded `HEAD`, store the stash
entries back, and unpack the archive. The guide's *Restoring a snapshot* section explains each
step. [`git_workspace_backup/samples/README.md`](git_workspace_backup/samples/README.md) renders
one from the sample manifest without touching your machine. On a second machine, its note names
the Claude files the archive holds, which describe the first machine's setup.

`RESTORE.md` cannot vouch for itself: it is read back from the destination, and anyone who can
write there can rewrite it, together with the bundles beside it. So before a restore, run
`--mode verify` (the last command above, with `SNAPSHOT` set to the snapshot folder) on the
machine that made the snapshot. It prints `verified:` and exits 0 only when the manifest hashes
to what that machine's ledger recorded and every file, `RESTORE.md` included, matches the
manifest, with nothing unlisted beside them. On any other machine there is no ledger entry, so
it can only check the folder against its own manifest and never prints `verified:`. Either way,
read every `sh` block before you paste it into a shell.

### Known limits

- macOS only, and nothing runs while you are logged out: the agent is a per-user one.
- Snapshot names record local time, so across a daylight-saving change an older snapshot can
  outrank a newer one in retention. Every deletion is still proven first.
- Whether the failure notification is displayed depends on notification permissions the tool
  cannot read. `status` is the guarantee, not the notification.

The guide's *Known limits* section lists the rest.

### Use at your own risk

It is provided as-is, with no warranty. Check a restore by hand before you rely on it.

## Running the tests

The `test` extra from [Install](#install) brings Hypothesis, which the suites need. With the
venv active, each suite runs from its own folder's test file, from the clone's root:

```bash
python git_workspace_backup/test_git_workspace_backup.py
python atomic_write/test_atomic_write.py
python bounded_run/test_bounded_run.py
python help_formatter/test_help_formatter.py
python launchd_agent/test_launchd_agent.py
python live_pid_guard/test_live_pid_guard.py
python nested_checkout/test_nested_checkout.py
python pyproject_config/test_pyproject_config.py
python os_schedule_gen/test_os_schedule_gen.py
python run_lock/test_run_lock.py
python stdio_utf8/test_stdio_utf8.py
python suite_select/test_suite_select.py
```

Two tests run the real `osascript` on temporary files; `WORKSPACE_BACKUP_OFFLINE=1` skips them.

Not affiliated with or endorsed by Anthropic or Apple.

## License

AGPL-3.0-or-later.
