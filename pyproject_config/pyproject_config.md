# pyproject_config.py

Shared library (not a CLI) owning the one way a tool reads its own
`[tool.<name>]` table out of the nearest `pyproject.toml`, and what the paths it
finds there mean.

## Why it exists

A tool that checks a tree, a gate, usually carries standing config in a
`[tool.<name>]` table: exclude lists, allow lists, exempt lists. Reading that correctly is four separate
decisions, and each one has a silent failure mode:

| Decision | Get it wrong and… |
| --- | --- |
| Look in the nearest pyproject above the target, not above the cwd | the same files pass from one directory and fail from another |
| Absence (no file, no table, no key) means empty | a tool that raised on a missing table could not run outside a configured repo |
| Malformed means stop | treating unparseable config as empty silently shrinks what is checked, and still prints PASS |
| Entries resolve against the pyproject's own directory | an entry means a different folder depending on who asked |

That is a policy, not a snippet, and the third row is the one that matters: every
other kind of bug here makes a gate noisy, but that one makes it quietly stop
checking things.

## Who should not use it

Each of these is a reason for a tool to keep its own reader, not a gap to close here.
A library that quietly changed one caller's behavior would be worse than a second
reader.

| The caller… | Why it cannot use `read_path_lists` |
| --- | --- |
| reads a key whose entries are not paths (linter check IDs, package names, glob patterns, `table.key` identifiers) | every entry would be resolved into a bogus absolute path, so the exemption silently stops matching |
| reads a scalar (`corpus_dir`, `offline`, a word budget) or a table | outside `read_path_lists`' contract: such a caller takes `read_tool_table` and validates the raw value itself; see *What it owns* below |
| degrades malformed config to empty instead of raising | this module stops the gate by design; a readiness *report* that must survive a config typo cannot use it |
| yields a non-empty default when config is absent | absence here means `[]`, never a computed fallback |
| raises its own error class (`GateError`, `TargetError`) that its callers catch | conversion turns a clean exit 2 into an uncaught traceback unless the call is wrapped |
| needs to know which pyproject won, or keeps climbing past one that lacks its table | this module returns values, not provenance, and stops at the first file it finds |
| parses pyproject files as the subject of its check | that is a different concern that happens to share a parser |

## What it owns, and what it deliberately does not

It owns path-list keys. Given a table name and some key names, it returns each
key's value as resolved `Path` objects. Both the table name and the key names are
parameters: there is nothing about any one consumer baked in. Its suite pins that
by reading two different tables out of one document and requiring different answers,
because an implementation that ignored `table=` and always read the first consumer's
table would satisfy a single-table test forever.

It also owns what a resolved entry means, which is the half that drifts quietly
because each tool re-decides it in passing:

- `is_under`: an entry names a subtree, not one path. A tool comparing for
  equality would walk into everything below a directory its config excluded and still
  report PASS.
- `dead_paths`: an entry that no longer resolves is stale config that gates,
  unless it was declared prospective. Without it an allow/exempt list keeps excusing
  folders that no longer exist, so an exclusion outlives its reason with nothing to
  say so.

The one thing it owns *below* that contract is the walk, published as
`read_tool_table`. A consumer whose table holds sub-tables rather than path lists
cannot use `read_path_lists`, but it needs exactly the same four decisions above, so
it takes the walk and applies its own shape rules to the raw values. `read_path_lists`
is itself built on it, which is what stops the two from drifting over where config
comes from: a walk that stopped at a different file would still return a perfectly
well-formed answer, so nothing else would notice.

It does not own:

- **Validating a raw table's values.** `read_tool_table` hands back whatever
  `tomllib` parsed. Only the consumer knows what shape its own keys should have, which
  is the same boundary drawn below: this module owns path lists, and nothing else.
- **Scalar config.** A boolean marker key is read by whoever cares.
  Generalizing to "any value of any type" would trade a precise contract for a dict of
  `object` the caller must re-validate anyway.
- **The consumer's resolved shape.** A gate's own `Config` dataclass names *its* keys
  (`allow` / `exempt` / `paths`) and stays with that gate. This module hands back a
  plain mapping and takes no view on what the keys mean.

An honestly narrow library beats one that claims to be generic and hardcodes a table
name, so that boundary is the contract, not an apology for it.

## Public surface

| Name | Purpose |
| --- | --- |
| `read_path_lists(start, *, table, keys, is_file, read_text, stop=None, allow_outside_base=False)` | Every requested key from `[tool.<table>]` in the nearest pyproject above `start`, resolved. Absent keys come back as `[]`, so a caller can index the result directly. Absolute entries are rejected, and entries escaping the pyproject directory are rejected unless `allow_outside_base=True` |
| `read_path_lists_if_present(start, *, table, keys, is_file, read_text, stop=None, allow_outside_base=False)` | Like `read_path_lists`, returning `None` when no `pyproject.toml` is found or `[tool.<table>]` is absent, so a caller walking a `chain()` can skip files without its table |
| `read_tool_table(start, *, table, is_file, read_text, stop=None)` | The same walk, raw: `(pyproject, table)` for the nearest pyproject above `start`, or `None` when there is none. For a consumer whose keys are not path lists |
| `nearest(start, *, is_file, stop=None)` | Which `pyproject.toml` answers for `start`, without reading it: the walk with the parse taken off, so a consumer can tell one source from another by identity. When `stop` is given, bounds the walk at `stop`; otherwise, with `default_is_file`, stops before POSIX world-writable ancestors and after the enclosing git checkout root |
| `chain(start, *, stop, is_file)` | Every `pyproject.toml` from `start` up to and including `stop`, nearest first, for config that **accumulates** down a tree rather than being answered by one file. A `start` outside `stop` yields `()`: the bound keeps anything above the checkout from changing a verdict, and what to do about a subject reached from outside it is the caller's policy |
| `is_under(path, roots)` | Is `path` one of `roots`, or beneath one? The subtree rule behind every exclude list |
| `dead_paths(configured, prospective, *, exists)` | Split entries that no longer resolve into `(gating, absent)` |
| `ConfigError` | Exit-2-class failure: config that could not be trusted (see *The error contract* below). Never raised for merely *absent* config. Its message names the `pyproject.toml` relative to the directory the walk starts in (the target `start`, or a file target's own directory), never absolutely, because consumers print it on stderr |
| `IsFileFn` · `ReadTextFn` · `ExistsFn` | The injected filesystem seam types |
| `default_is_file` · `default_is_dir` · `default_read_text` | The real implementations of those seams |

`default_read_text` decodes UTF-8 explicitly. That is the reason it lives here rather
than in each consumer: falling back to the platform default makes a pyproject holding
a non-ASCII string readable on one machine and a `UnicodeDecodeError` on another.
Because that error is caught and re-raised as `ConfigError`, the difference would
surface as a gate that mysteriously exits `2` on one developer's box.

## The error contract

`ConfigError` is the only exception the readers let a pyproject's content raise. A
consumer builds its exit-`2` line on catching that one type, so any other exception
leaving this module is a traceback one level up, and an uncaught exception exits `1`,
which most gates use for "a finding". Each row below is a separate cause, and only the
first arrives as the parser's own decode error:

| The input | What raises underneath | Outcome |
| --- | --- | --- |
| text that is not TOML | `tomllib.TOMLDecodeError` | `ConfigError`, quoting the parser's line and column |
| bytes that are not UTF-8 | `UnicodeDecodeError` | `ConfigError` |
| a directory, or a file that cannot be read, at the path | `OSError` | `ConfigError`, quoting the error's own text and never its absolute path |
| a document nested too deeply to parse (arrays, inline tables, a dotted key) | `RecursionError` | `ConfigError`: "it nests deeper than the parser can follow" |
| a `[tool]` or `[tool.<table>]` entry that is not a table | none: the validator refuses it | `ConfigError` naming the malformed table and the file |
| a path-list key that is not a list of strings | none: the validator refuses it | `ConfigError` naming the table, the key, and the file |
| a path-list entry that cannot be a path (TOML's `\u0000` escape yields a NUL) | `ValueError` from `Path.resolve` | `ConfigError` naming the table, the key, the file, and the entry's position counted from 1, never the entry's value |
| a target path that cannot be resolved (a NUL in `start`, or in `chain`'s `stop`) | `ValueError` from `Path.resolve` | `ConfigError` from `nearest`, `chain`, and both readers: nothing can say which file would have answered |
| an entry or a target the filesystem refuses to resolve (a relative target under a vanished working directory, say) | `OSError` from `Path.resolve` | `ConfigError` as in the two rows above, whose message names only the error's type (`FileNotFoundError`), because the error's own text carries the absolute path |
| an entry or a target inside a symlink loop, on Python before 3.13 | `RuntimeError` from `Path.resolve` | the same: `ConfigError` naming only the error's type |
| an absolute path-list entry, or a relative entry that escapes the pyproject directory (unless `allow_outside_base=True`) | none: the validator refuses it | `ConfigError` naming the table, the key, the file, and the entry's position counted from 1, never the entry's value |

One thing stays **outside** it, on purpose:

- **`is_under` returns `False` when `path` cannot be resolved.** It is a predicate over
  paths a walk already produced, so `(OSError, RuntimeError, ValueError)` from
  `Path.resolve` (including a symlink loop on Python before 3.13) yields `False` rather
  than crashing the caller or silently excluding the path.

The suite states the contract as a property as well as by example: `read_tool_table`
and `read_path_lists` each have a property test that accepts only the documented result
or a `ConfigError`. Their inputs differ. `read_tool_table`'s property feeds arbitrary
text as the whole document. `read_path_lists`' property feeds arbitrary strings as the
entries of one path-list key, inside a table that is otherwise well formed.

## Usage

A consumer resolves this folder from its own location (never a hardcoded path) and
maps the returned lists onto its own config type:

```python
sys.path.append(str(Path(__file__).resolve().parent.parent / "pyproject_config"))
import pyproject_config

def read_config(start, *, is_file, read_text) -> Config:
    lists = pyproject_config.read_path_lists(
        start, table="widget_gate", keys=("allow", "exclude"),
        is_file=is_file, read_text=read_text,
    )
    return Config(allow=frozenset(lists["allow"]), exclude=tuple(lists["exclude"]))
```

Keep the seams injected all the way down from the entry point, passing
`default_is_file` / `default_read_text` in `main()`. That is what lets a consumer's
own tests drive the unreadable-file and malformed-value branches without writing a
real file. What the module reads on its own is limited to resolving paths and, on the
unbounded walk, checking whether a folder is world-writable or a git checkout's root.

## Notes

- **Python 3.11+**, for the stdlib `tomllib`; this project's floor, 3.12, clears
  it.
- **Stateless.** It holds no state and has no config of its own. It imports
  `nested_checkout` from the folder beside its own, so the two are copied together.
- **One walk, one parse.** All requested keys are read from the first pyproject
  found, so asking for three keys does not open the file three times.

## Testing pyproject_config itself

```bash
python pyproject_config/test_pyproject_config.py
```

It ships no `samples/` directory: it transforms no input into an output. Because it
is imported through a runtime `sys.path` insert that mypy cannot see, it is also on
`[tool.mypy].mypy_path`.
