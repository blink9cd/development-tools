# launchd_agent.py

Install, uninstall and read a user LaunchAgent, each step confirmed by launchd's own answer
rather than by a launchctl exit code. An import-only library: no CLI and no output.

## Why it exists

Every job that runs under launchd repeats one sequence: write the plist, boot out any loaded
copy, wait until launchd says it is gone, bootstrap the new one, and wait until launchd says it
is loaded. This module is that sequence written once, so the tools that install an agent cannot
drift apart on how. In this repository the workspace backup installs, uninstalls and reads its
daily agent through it (`git_workspace_backup/src/backup_launchd.py`).

It decides nothing about what an agent runs. The caller hands it a label, the plist's path and
the plist's bytes, and builds those bytes however it likes; `build_keepalive_plist` is there
for the common always-running case.

## Public surface

| Name | What it is |
| --- | --- |
| `LAUNCHCTL` | `/bin/launchctl`, by absolute path so a minimal PATH cannot shadow it |
| `PRINT_ABSENT_RC` | 113, `launchctl print`'s exit for a service its domain does not hold |
| `LAUNCHCTL_TIMEOUT_S` | the bound on any one launchctl call |
| `DEFAULT_DEADLINE_S`, `POLL_S` | how long one wait may take, and the pause between its reads |
| `SESSION_CALL_TIMEOUT_S` | a shorter bound on one call, for a check that runs while a session is opening |
| `EXIT_TIMED_OUT` | 75, the exit of a status or session check whose own timeout is the only thing wrong; any other problem beside it keeps its own code |
| `capped(ctl, limit_s)` | the same host with every call bounded at `limit_s` when its own bound is longer |
| `AgentState` | `LOADED`, `ABSENT` or `UNKNOWN` |
| `LaunchdError` | launchd did not settle in the wanted state, or answered unknown |
| `LaunchdTimeout` | the `LaunchdError` of a call that ran past its bound: launchd was slow, and refused nothing |
| `Launchctl` | the seam: `run(argv, timeout)`, the `uid`, `clock` and `sleep` |
| `service_target(uid, label)` | `gui/<uid>/<label>`; `ValueError` for a label `build_keepalive_plist` would refuse |
| `agent_state(ctl, label)` | one `launchctl print`, read as an `AgentState` |
| `ServicePrint` | one `launchctl print`: its state, its stdout when loaded, why when unknown, and `timed_out` when it was only late |
| `print_service(ctl, label)` | one `launchctl print`, kept whole |
| `print_fields(stdout)` · `PrintFields` | a loaded print's `state`, `last exit code`, `last terminating signal`, `pid`, and `runs`, each None when absent: the one reader of that text |
| `lwcr_key(stdout)` · `LwcrKey` | what a loaded print's LWCR block keys on: `NONE`, `CDHASH`, `SIGNING_IDENTITY` or `OTHER` |
| `lwcr_needs_attention(reading)` · `LWCR_CDHASH_REASON` | true only for a loaded agent keyed on its program's cdhash, and the one reason line a status adds for it |
| `wait_for(ctl, label, wanted, deadline_s)` | poll until launchd reports `wanted` |
| `install_agent(ctl, label=, plist_path=, plist=, deadline_s=)` | write, replace, and confirm loaded |
| `uninstall_agent(ctl, label=, plist_path=, deadline_s=)` | unload, confirm absent, then remove the plist |
| `stop_agent(ctl, label=, deadline_s=)` | unload and confirm absent, keeping the plist |
| `parse_disabled(text)` | each label `launchctl print-disabled` lists, mapped to whether it is disabled |
| `is_disabled(ctl, label)` | one `print-disabled` read: whether launchd's override record has the agent switched off |
| `disable_agent(ctl, label=, deadline_s=, unload=True)` | switch off, unload and confirm absent unless `unload=False`, then confirm disabled; the plist stays |
| `enable_agent(ctl, label=, plist_path=, deadline_s=)` | switch on, load the installed plist when absent, and confirm loaded and enabled |
| `installed_plist(path)` | the installed plist as a dict, or None when none is installed |
| `parse_daily_at(text)` | a config's `"HH:MM"` as a `StartCalendarInterval` dict; `ValueError` otherwise |
| `stable_path(path)` | a path inside a Homebrew keg, named through its formula's `opt` link; any other path unchanged |
| `kickstart_argv(uid, label)` | the command that starts the agent now; never run here |
| `build_keepalive_plist(...)` | the plist of an agent launchd keeps running, under a restart policy |
| `KeepAlivePolicy` · `KEEP_ALIVE_ALWAYS` · `RESTART_AFTER_FAILURE` | the restart policy type and its two policies: after every exit, or only after a failed one |
| `ASSOCIATED_KEY` · `NO_APPS` · `associated_entry(apps)` | re-exported `os_schedule_gen` helpers for `AssociatedBundleIdentifiers` |
| `PROCESS_TYPES` · `PROCESS_TYPE_BACKGROUND` · `PROCESS_TYPE_STANDARD` · `PROCESS_TYPE_INTERACTIVE` | the `ProcessType` values launchd documents, the default, the one for a server others wait on, and the one for an app a person clicks |
| `real_launchctl()` | the real host seam: `run_bounded`, `os.getuid()` and real time |

## The sequence, and why each wait exists

`launchctl print` has three answers, not two. Exit 0 is loaded, 113 is absent, and anything
else (a timeout and a launchctl that cannot run included) is unknown. An unknown answer ends a
wait at once with `LaunchdError` naming the exit code and stderr's first line. It is never
taken for either settled answer, and polling it would only hide that exit code behind the
deadline. A wait that reaches its deadline says which state it still read:
`<label>: still loaded after 90 s`.

**A late answer is not a failed one.** On a machine loaded with builds, launchctl can take tens
of seconds over a good answer, so one call may take `LAUNCHCTL_TIMEOUT_S`, and a wait lasts
longer than that (`DEFAULT_DEADLINE_S`): one slow read cannot spend the whole wait. When a call
does run past its bound, the caller can tell. `print_service` sets `timed_out`, and
`wait_for`, `is_disabled`, `disable_agent` and `enable_agent` raise `LaunchdTimeout`, a
`LaunchdError`, so a caller that does not care catches what it always did. Both come only from
the runner's own `subprocess.TimeoutExpired`: a runner that turns a timeout into an exit code
hides it, and the answer reads as an ordinary unknown. A bootstrap that itself exited non-zero
is a real failure, so an install whose read-back then times out raises plain `LaunchdError`,
naming both.

**A caller with a short budget caps the call.** A check that holds a session's first prompt
wraps its host with `capped(ctl, SESSION_CALL_TIMEOUT_S)`, so a hung launchd is reported as
unknown inside that budget rather than the whole check being stopped with nothing said.

`install_agent`:

1. Writes the plist atomically with mode 0644 (`atomic_write.replace_bytes`), creating its
   folder if absent. It is written before anything is unloaded, so no failure leaves the old
   agent gone with no plist to retry from.
2. Runs `bootout` on the target, ignoring its exit: a first install has nothing to boot out.
3. Waits for absent. `bootout` is not instantaneous, and a bootstrap of the same label while
   the old instance is still tearing down fails or races it.
4. Runs `enable` on the target and fails if `launchctl enable` fails or times out: installing
   means on. A label switched off in launchd's override record is never loaded however often it
   is bootstrapped, so install clears that override; on an enabled label it is a no-op.
5. Runs `bootstrap gui/<uid> <plist_path>`, ignoring its exit too: one racing the old
   instance's teardown can exit non-zero (an I/O error) while launchd goes on to load the
   agent.
6. Waits for loaded. This read-back is the confirmation; the exit codes above are not.
   When the agent never loads and bootstrap had exited non-zero, the error adds
   `launchctl bootstrap failed (exit N): <first line of stderr, else stdout>`, so a
   malformed plist or a bad program path says why rather than only `still absent`.

`uninstall_agent` runs `bootout`, waits for absent, and only then removes the plist. While
the agent is still loaded, or its state unknown, the plist is what a retry needs, so a failed
wait keeps it. An absent plist is not an error.

`stop_agent` is `uninstall_agent` without the last step: it runs `bootout` and waits for
absent, and leaves the plist alone. It is for a caller that replaces what the agent runs and
then loads it again with `install_agent`: if anything fails in between, the plist is still
there, so the agent still reads as installed rather than as never installed.

A timeout of `bootout` or `bootstrap` is ignored for the same reason as their exits: the wait
after each reads the real state.

**A launchctl that cannot be run at all** is a `LaunchdError` too. The `print` read-back turns
it into an unknown answer, and `bootout` and `bootstrap` raise `LaunchdError` naming the label
and the verb (`<label>: could not run launchctl <verb>: <cause>`, so a caller installing
several agents can tell which failed), chained (`from`) to the `OSError`, since no read-back
can follow them. So `install_agent` raises it from its `bootout`, after the new plist is
written, and `uninstall_agent` and `stop_agent` raise it before anything is removed. Either
way, re-running recovers once launchctl runs.

Two failures escape as `OSError` rather than `LaunchdError`, and both concern the plist file,
not launchd:

- **A plist that cannot be written.** `install_agent` writes it before unloading anything, so
  the old agent is left as it was.
- **A plist that cannot be removed.** `uninstall_agent` unlinks the plist only after launchd
  confirmed the agent absent, so an unlink failure surfaces as `OSError` with the agent
  already unloaded; only the stale plist remains.

`build_keepalive_plist` sets `RunAtLoad` and `KeepAlive`, a `ThrottleInterval` of 10 seconds
so a crashing agent is not restarted in a tight loop, a `ProcessType` (`Background` unless
`process_type` says otherwise), the two log paths, and the agent's whole `PATH`, since
launchd's own is minimal. launchd opens the log paths at spawn and does not create their
folder, so the caller creates it. It refuses a label that `os_schedule_gen.launchd_plist_path`
would refuse, by calling it, so a label cannot name a file outside `~/Library/LaunchAgents`.
`service_target` applies the same rule, and every verb builds its target through it, so a
label with a `/`, which would name another service target, or a leading `-`, which
`launchctl` would read as an option, is refused with `ValueError` before `launchctl` runs,
and before `install_agent` writes the plist.

Its `keep_alive` argument is the restart policy, `KEEP_ALIVE_ALWAYS` (`KeepAlive` `true`) by
default: launchd restarts the agent after every exit, a clean one included, which suits a
server that should never stop. `RESTART_AFTER_FAILURE` writes the dictionary
`{SuccessfulExit: false}`: launchd restarts the agent only after a nonzero exit or a crash,
and leaves it loaded but stopped after exit 0, until its next load. Under plain `true`, an
agent that cannot recover from a failure (a folder it may not use, say) is restarted every
throttle interval forever, each start appending to its error log, which launchd never
rotates; under `RESTART_AFTER_FAILURE` it ends that loop by exiting 0.

Its `environment` argument holds further variables for the agent, written into
`EnvironmentVariables` beside `PATH`: a Python agent run by an interpreter outside its
virtual environment, say, passes `PYTHONPATH`. It is empty by default, so every caller
written before the option keeps its plist. It may not name `PATH`, which `path_value` alone
sets; one that does is a `ValueError`. An empty `path_value` writes no `PATH` at all, so
launchd's own stands rather than a blanked one. The merge is
`os_schedule_gen.launchd_environment`, the one that tool's own launchd plists use, so the two
cannot disagree.

Its `apps` argument names the app the agent belongs to, written as
`AssociatedBundleIdentifiers` so Login Items lists the agent under that app's row. It is
empty by default, which writes no key, so every caller written before the option keeps its
plist. `ASSOCIATED_KEY`, `NO_APPS` and `associated_entry` are re-exported from
`os_schedule_gen`, whose own plist builder takes the same `apps`.

Its `process_type` argument is the plist's `ProcessType`, `PROCESS_TYPE_BACKGROUND` by
default, so every caller written before the option keeps its plist. launchd may throttle a
`Background` job's CPU and I/O, which suits work nobody waits on, such as a nightly job.
A server other programs wait on passes `PROCESS_TYPE_STANDARD`: on a busy machine a
`Background` server can be starved for seconds at a time, long enough for its clients'
checks to call it down. An app a person clicks passes `PROCESS_TYPE_INTERACTIVE`, which
gets the limits an app gets. A value outside `PROCESS_TYPES` (`Background`, `Standard`,
`Adaptive`, `Interactive`, the four launchd.plist(5) documents, spelled exactly) is a
`ValueError`, so a misspelled value never reaches a plist.

`print_fields` reads what a loaded agent's `launchctl print` says of its process: the
top-level `state`, `last exit code`, `last terminating signal`, `pid`, and `runs`, each None
when absent. A number field reads the number its value starts with, so `78: EX_CONFIG` is
78, and one that starts with none (`(never exited)`) is None. Only fields one tab deep
count, the first of a repeated key winning; a nested block's are deeper and never the
agent's own. It is meant as the one reader of that text, so a caller builds on it rather
than parsing the print again. The print's text is not a documented format, so a caller treats a None as
no signal, never as a fault; the print's exit code, read by `print_service`, remains the
documented answer to whether the agent is loaded.

## Storing a path an upgrade keeps

A plist outlives the version that wrote it. Homebrew keeps each version of a formula in its
own Cellar folder and removes the old one after an upgrade, so an agent holding a versioned
path stops working then. A script's own resolved path is versioned, and so is
`sys.executable` in a virtual environment built from Homebrew's Python. An installer passes
both through `stable_path` before it renders its plist, which names them through the
formula's `opt` link instead.

The link is used only when it names the very version the path is in. An install run from
another version keeps its versioned path, since the link would start different code.

This covers an upgrade of the formula, not of the interpreter it depends on: an agent whose
launch constraint is keyed on the interpreter's cdhash still needs a reinstall after a Python
upgrade, which the classifier below reads and a status can report.

## The LWCR classifier

launchd records a launch constraint, the LWCR block of `launchctl print`, for each agent's
program. Keyed on the program's cdhash (the shape an agent running a Homebrew interpreter
gets), the agent dies at its next launch once that binary changes, which an interpreter
upgrade does; keyed on a signing identifier and a team identifier, it survives a rebuild by
the same identity. `lwcr_key` reads which, and `lwcr_needs_attention` turns it into the flag a
status reports with `LWCR_CDHASH_REASON`. The remedy is a program that keeps one signing
identity across upgrades, such as a signed launcher that starts the interpreter.

The block opens at the top-level line `\tLWCR = {` and runs to the next line equal to `\t}`.
Its keys are the `"<key>" =>` lines three tabs deep under `\t\t"reqs" => {`. A `cdhash` key
wins over anything beside it. A `cdhash` nested deeper, under an operator, wins too when an
`$and` holds it and no `$or` or `$not` appears anywhere in `reqs`: an `$and`'s branches all
hold, while another branch of an `$or` may hold without the cdhash, and a `$not` inverts it,
so either could let the agent survive an upgrade and is read as `OTHER`, never a false
`CDHASH`. A cdhash under an `$and` beside an unrelated `$or` is therefore missed, the safe
side of the line. Top-level `signing-identifier` with `team-identifier` is
`SIGNING_IDENTITY`; any other keys, none, or a block the print never closes are `OTHER`; no
block at all is `NONE`. Only the first block counts. An unknown or absent reading never needs
attention, since its stdout describes no program. Like `print_fields`, this reads an
undocumented format, so a print that changes shape reads as `NONE` or `OTHER`, never as a
false `CDHASH`.

## Switching an agent off and on

`launchctl disable` and `enable` write launchd's own override record for a label, which
outlives a login and a reboot: a disabled agent stays unloaded however often its plist is
bootstrapped, and nothing is deleted, so switching it back on needs no reinstall. An install
clears the override (its `enable` step), so `install_agent` also switches the agent back on. Neither
verb's exit code is trusted alone; each switch is read back from `print-disabled`, through
`is_disabled`, and polled every `POLL_S` until it reads as wanted or `deadline_s` passes,
which is a `LaunchdError`, as a `wait_for` that never settles is.

- **`disable_agent`** runs `disable`, then, by default, `stop_agent`'s bootout and wait for
  absent, then confirms the override reads disabled. **An agent disabling itself passes
  `unload=False`:** a bootout would kill the very process waiting to confirm it, so it is
  only marked, and stays loaded until its current run ends.
- **`enable_agent`** refuses, before launchctl runs, a label with no regular installed plist at
  `plist_path` (missing or symlinked): enabling is not installing. It runs `enable`, reads the
  agent's state (raising `LaunchdError` on `UNKNOWN`), bootstraps the plist only when `ABSENT`,
  waits for `LOADED` (attaching bootstrap's exit and first output line on failure, as in
  `install_agent`), and confirms the override reads enabled.
- **`parse_disabled`** reads both spellings launchd has printed across macOS releases,
  `=> disabled` / `=> enabled` and `=> true` / `=> false`, and skips any other word rather
  than guessing it. A label the listing does not name is enabled, launchd's default.
- **`parse_daily_at`** turns a config's daily time, two-digit `HH:MM` on a 24-hour clock,
  into the plist's `{"Hour": h, "Minute": m}`; anything else, a trailing space or newline
  included, is a `ValueError`. **`installed_plist`** reads what is installed now, so a
  caller can compare it with what its config would write; a file plistlib cannot parse is
  a `LaunchdError` naming it, since a corrupt plist is not an absent one. That covers the
  errors plistlib lets through unwrapped as well as its own (`_PLIST_PARSE_ERRORS`: a value
  or date no number or calendar holds, a close with nothing open, an XML declaration
  naming an encoding Python does not know, an older plistlib's raw
  binary-parser errors, and a nesting too deep to recurse), so no corrupt file reaches a
  caller as a traceback.

The text readers (`print_fields`, `lwcr_key`, `parse_disabled`, `parse_daily_at`) live in the
private `src/launchd_text.py`, `build_keepalive_plist` with its restart and
`ProcessType` policies in `src/launchd_plist.py`, and `Launchctl`, `capped` and the two errors
in `src/launchd_seam.py`. This module puts `src/` on `sys.path` and
re-exports every public name, so callers import each from `launchd_agent`. A caller
type-checked from another folder therefore needs this folder's `src/` in its `mypy_path`
beside the folder itself.

## Using it

```python
from pathlib import Path

import launchd_agent

ctl = launchd_agent.real_launchctl()
plist = launchd_agent.build_keepalive_plist(
    label="local.example.serve",
    program_arguments=["<python>", "<script>", "--mode", "serve"],
    working_directory="<working-folder>",
    log_paths=("<logs>/out.log", "<logs>/err.log"),
    path_value="/usr/bin:/bin",
)
plist_path = Path.home() / "Library" / "LaunchAgents" / "local.example.serve.plist"
launchd_agent.install_agent(
    ctl, label="local.example.serve", plist_path=plist_path, plist=plist
)
```

A caller puts this folder on `sys.path` from one fixed place derived from its own file, as
`git_workspace_backup/src/backup_launchd.py` does, appending it so it can shadow neither the
caller's own modules nor the standard library (`stdio_utf8/stdio_utf8.md`, "How this
project's tools import it").

## How it finds its own libraries

It imports the libraries `_LIBRARIES` names, and finds each by a bounded upward search from
its own file (`_nearest_library`): it looks for each library in its own folder and its
parent, trying each as `<ancestor>/<name>`, and appends the nearest folder holding
`<name>.py` to `sys.path`.

- **The parent holds every library.** Here each library is a folder directly under the
  repository root, beside this module's own folder, so the parent is where each one is found.
- **Two ancestors, and no more** (`_ANCESTORS_SEARCHED`): the module's own folder and its
  parent. Searching every ancestor would also reach the folders above the repository's
  root, where a same-named folder beside a clone would be imported in place of the real
  library.
- **Appended, not prepended,** so the standard library and the caller's own modules stay
  ahead of anything the search adds.

## Tests

The suites in `tests/` (`test_launchd_reading.py`, `test_launchd_lifecycle.py`,
`test_launchd_lwcr.py`, `test_launchd_paths.py`, `test_launchd_slow.py`,
`test_launchd_switch.py`, run through the `test_launchd_agent.py` aggregator) script launchd with a fake whose `run` answers each expected
argv from a queue and fails the test on any other, so each test pins the order of the calls
and that nothing else ran. A fake clock advances only when the library sleeps. Temporary
folders stand in for `~/Library/LaunchAgents`, so the suite never touches the real launchd.
The LWCR suite reads `tests/lwcr_prints/`, one print per class built to the real format, with
a fake uid, `$HOME` tokens and a fake team id.

One live test installs `local.launchd-agent.selftest` running `/usr/bin/true` from a temporary
folder, reads it loaded, disables it and reads it disabled and absent, enables it and reads
it loaded and enabled, then resets the override to enabled, uninstalls it and reads it absent.
It mutates the real launchd, so it
is skipped unless you opt in with `LAUNCHD_AGENT_LIVE=1`, on macOS:

```bash
cd tests && LAUNCHD_AGENT_LIVE=1 python -m unittest test_launchd_lifecycle.LiveLaunchdTest -v
```
