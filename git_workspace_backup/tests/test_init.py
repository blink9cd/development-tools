#!/usr/bin/env python3
"""Tests for ``--mode init``: interactive and non-interactive config scaffolding."""

from __future__ import annotations

import io
import tomllib
import unittest
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from unittest import mock

import _cli_case as cc

import atomic_write
import backup_checkout
import backup_config as bc
import backup_drift as bd
from backup_init import (
    _classify_interactive,
    _write_config,
    escape_glob_pattern,
    render_config,
)


class _FakeTty(io.StringIO):
    """In-memory text stream that reports itself as an interactive TTY."""

    def isatty(self) -> bool:
        return True


class InitModeTests(cc.CliCase):
    """End-to-end CLI tests for ``--mode init`` on a fake Host."""

    def test_non_interactive_preview_does_not_write_and_lists_ignored_paths(
        self,
    ) -> None:
        code = self.main("--mode", "init", "--destination", "/opt/fixture-dest")
        self.assertEqual(code, 0, self.err.getvalue())
        self.assertFalse((self.tree.workspace / bc.STANDALONE_CONFIG).exists())
        out = self.out.getvalue()
        self.assertIn('destination = "/opt/fixture-dest"', out)
        self.assertIn(".notes", out)
        self.assertIn("cache", out)
        self.assertIn("--apply", out)

    def test_non_interactive_apply_writes_valid_standalone_config(self) -> None:
        code = self.main("--mode", "init", "--destination", "~/backup-init", "--apply")
        self.assertEqual(code, 0, self.err.getvalue())
        target = self.tree.workspace / bc.STANDALONE_CONFIG
        self.assertTrue(target.is_file())
        loaded = bc.load_config(self.tree.workspace, home=self.tree.home)
        self.assertEqual(loaded.pyproject, target)
        self.assertEqual(
            loaded.destination, bc.canonical_path(self.tree.home / "backup-init")
        )
        self.assertEqual(loaded.keep, bc.DEFAULT_KEEP)

    def test_non_interactive_uses_default_icloud_destination_when_omitted(self) -> None:
        code = self.main("--mode", "init", "--apply")
        self.assertEqual(code, 0, self.err.getvalue())
        loaded = bc.load_config(self.tree.workspace, home=self.tree.home)
        self.assertEqual(
            loaded.destination,
            bc.icloud_drive_root(self.tree.home) / "workspace-backup",
        )

    def test_dry_run_and_apply_together_are_refused(self) -> None:
        code = self.main("--mode", "init", "--dry-run", "--apply")
        self.assertEqual(code, 2)
        self.assert_one_error_line("--dry-run")

    def test_existing_standalone_config_is_not_clobbered(self) -> None:
        target = self.tree.workspace / bc.STANDALONE_CONFIG
        target.write_text(
            'destination = "/opt/existing"\n', encoding="utf-8", newline="\n"
        )
        code = self.main("--mode", "init", "--apply")
        self.assertEqual(code, 2)
        self.assert_one_error_line(bc.STANDALONE_CONFIG)
        self.assertEqual(
            target.read_text(encoding="utf-8"), 'destination = "/opt/existing"\n'
        )

    def test_dangling_symlink_at_standalone_config_is_not_clobbered(self) -> None:
        target = self.tree.workspace / bc.STANDALONE_CONFIG
        target.symlink_to(self.tmp / "does-not-exist")
        code = self.main("--mode", "init", "--apply")
        self.assertEqual(code, 2)
        self.assert_one_error_line(bc.STANDALONE_CONFIG)
        self.assertTrue(target.is_symlink())

    def test_unclassified_paths_with_newlines_cannot_inject_toml_keys(self) -> None:
        rendered = render_config(
            destination="/opt/fixture-dest",
            extras=(),
            regenerable=(),
            unclassified=('bad\nkeep = 999\rhome_files = [".ssh/id_rsa"]',),
        )
        parsed = tomllib.loads(rendered)
        self.assertEqual(parsed["keep"], bc.DEFAULT_KEEP)
        self.assertEqual(parsed["home_files"], [])
        self.assertNotIn("999\n", rendered)

    def test_interactive_tty_classifies_ignored_paths_and_writes_on_confirm(
        self,
    ) -> None:
        # fixture workspace has ignored paths: .notes, cache, new_folder (sorted).
        # Prompts: destination, .notes (invalid then 'e'), cache (empty -> 'r'),
        # new_folder ('s' -> skip), confirm write ('y').
        inp = _FakeTty("~/my-backups\n?\ne\n\ns\ny\n")
        host = replace(self.host(), inp=inp)
        code = self.main("--mode", "init", host=host)
        self.assertEqual(code, 0, self.err.getvalue())
        target = self.tree.workspace / bc.STANDALONE_CONFIG
        self.assertTrue(target.is_file())
        loaded = bc.load_config(self.tree.workspace, home=self.tree.home)
        self.assertEqual(
            loaded.destination, bc.canonical_path(self.tree.home / "my-backups")
        )
        self.assertEqual(loaded.extras, (".notes",))
        self.assertEqual(loaded.regenerable, ("cache",))
        self.assertNotIn("new_folder", loaded.extras)
        self.assertNotIn("new_folder", loaded.regenerable)

    def test_interactive_tty_decline_does_not_write(self) -> None:
        # Empty destination uses default; classify all 3 as 'r', then decline write ('n').
        inp = _FakeTty("\nr\nr\nr\nn\n")
        host = replace(self.host(), inp=inp)
        code = self.main("--mode", "init", host=host)
        self.assertEqual(code, 0, self.err.getvalue())
        self.assertFalse((self.tree.workspace / bc.STANDALONE_CONFIG).exists())
        self.assertIn("Did not write", self.out.getvalue())

    def test_interactive_tty_dry_run_skips_write_prompt(self) -> None:
        # Provide --destination so destination prompt is skipped; classify 3 paths; no write prompt.
        inp = _FakeTty("e\nr\ns\n")
        host = replace(self.host(), inp=inp)
        code = self.main(
            "--mode",
            "init",
            "--destination",
            "/opt/fixture-dest",
            "--dry-run",
            host=host,
        )
        self.assertEqual(code, 0, self.err.getvalue())
        self.assertFalse((self.tree.workspace / bc.STANDALONE_CONFIG).exists())
        self.assertIn("Dry run", self.out.getvalue())

    def test_interactive_tty_apply_writes_without_confirm_prompt(self) -> None:
        inp = _FakeTty("e\nr\ns\n")
        host = replace(self.host(), inp=inp)
        code = self.main(
            "--mode", "init", "--destination", "/opt/fixture-dest", "--apply", host=host
        )
        self.assertEqual(code, 0, self.err.getvalue())
        self.assertTrue((self.tree.workspace / bc.STANDALONE_CONFIG).is_file())

    def test_interactive_tty_eof_and_bad_destination_are_refused(self) -> None:
        with self.subTest("eof on destination"):
            host = replace(self.host(), inp=_FakeTty(""))
            self.assertEqual(self.main("--mode", "init", host=host), 2)
            self.assert_one_error_line("end of input")
        with self.subTest("relative destination"):
            host = replace(self.host(), inp=_FakeTty("relative/path\n"))
            self.assertEqual(self.main("--mode", "init", host=host), 2)
            self.assert_one_error_line("absolute")
        with self.subTest("eof during classification"):
            host = replace(self.host(), inp=_FakeTty("/opt/fixture-dest\n"))
            self.assertEqual(self.main("--mode", "init", host=host), 2)
            self.assert_one_error_line("end of input")
        with self.subTest("eof on confirm"):
            host = replace(self.host(), inp=_FakeTty("/opt/fixture-dest\ne\nr\ns\n"))
            self.assertEqual(self.main("--mode", "init", host=host), 2)
            self.assert_one_error_line("end of input")

    def test_init_with_no_ignored_paths_in_repo(self) -> None:
        # Remove the ignored files/dirs so git status --ignored returns nothing.
        for name in (".notes", "cache", "new_folder"):
            path = self.tree.workspace / name
            if path.is_dir():
                for child in list(path.rglob("*")):
                    if child.is_file():
                        child.unlink()
                path.rmdir()
            elif path.exists():
                path.unlink()
        code = self.main("--mode", "init", "--destination", "/opt/fixture-dest")
        self.assertEqual(code, 0, self.err.getvalue())
        self.assertNotIn("Unclassified ignored paths", self.out.getvalue())

    def test_init_refuses_git_status_failure_and_non_git_repo(self) -> None:
        with self.subTest("git status fails"):
            # Fallback to real git for rev-parse, fail status
            def selective_run(
                argv: Sequence[str], cwd: "Path | None", timeout: float
            ) -> tuple[int, str, str]:
                if "status" in argv:
                    return 128, "", "fatal: broken"
                return self.runner(argv, cwd, timeout)

            host = replace(self.host(), run=selective_run)
            self.assertEqual(self.main("--mode", "init", host=host), 2)
            self.assert_one_error_line("git status")
        with self.subTest("outside git checkout"):
            non_git = self.tmp / "plain-dir"
            non_git.mkdir()
            code = self.main("--mode", "init", "--repo", str(non_git))
            self.assertEqual(code, 2)
            self.assert_one_error_line("--repo")

    def test_interactive_prompt_escapes_control_chars_in_ignored_paths(self) -> None:
        evil = "bad/\x1b[31mred\x1b[0m\u202e"
        out = io.StringIO()
        extras, regenerable = _classify_interactive(
            (evil,), inp=_FakeTty("s\n"), out=out
        )
        self.assertEqual((extras, regenerable), ((), ()))
        prompt = out.getvalue()
        self.assertNotIn("\x1b", prompt)
        self.assertNotIn("\u202e", prompt)
        self.assertIn("\\x1b[31m", prompt)

    def test_glob_metacharacters_are_escaped_and_round_trip_literally(self) -> None:
        raw_paths = (
            "app/[id]/page.ts",
            "weird*dir/a?b.txt",
            "sub/**",
            "bracket]only",
        )
        out = io.StringIO()
        extras, regenerable = _classify_interactive(
            raw_paths, inp=_FakeTty("e\ne\nr\nr\n"), out=out
        )
        self.assertEqual(extras, ("app/[[]id]/page.ts", "weird[*]dir/a[?]b.txt"))
        self.assertEqual(regenerable, ("sub/[*][*]", "bracket]only"))
        for raw, pat in zip(raw_paths, (*extras, *regenerable)):
            self.assertEqual(escape_glob_pattern(raw), pat)
            self.assertTrue(bd.pattern_matches(pat, raw))
        self.assertFalse(bd.pattern_matches(extras[0], "app/i/page.ts"))
        self.assertFalse(bd.pattern_matches(extras[1], "weirdXdir/a1b.txt"))
        self.assertFalse(bd.pattern_matches(regenerable[0], "sub/anything"))

    def test_non_bmp_and_del_characters_render_valid_toml(self) -> None:
        rendered = render_config(
            destination="/opt/🚀-dest",
            extras=("dir/🧪.txt", "del\x7f.txt"),
            regenerable=("cache/🔥",),
            unclassified=("notes/📝",),
        )
        parsed = tomllib.loads(rendered)
        self.assertEqual(parsed["destination"], "/opt/🚀-dest")
        self.assertEqual(parsed["extras"], ["dir/🧪.txt", "del\x7f.txt"])
        self.assertEqual(parsed["regenerable"], ["cache/🔥"])
        self.assertIn("📝", rendered)
        self.assertNotIn("\x7f", rendered)

    def test_write_config_uses_atomic_create_and_escapes_control_chars_on_exists(
        self,
    ) -> None:
        evil_target = self.tmp / "bad\x1b[31m.toml"
        with mock.patch.object(
            atomic_write, "create_bytes", side_effect=FileExistsError("exists")
        ) as create:
            with self.assertRaises(backup_checkout.Refused) as caught:
                _write_config(evil_target, 'destination = "/opt/d"\n')
        create.assert_called_once()
        message = str(caught.exception)
        self.assertNotIn("\x1b", message)
        self.assertIn("\\x1b[31m", message)


if __name__ == "__main__":
    unittest.main()
