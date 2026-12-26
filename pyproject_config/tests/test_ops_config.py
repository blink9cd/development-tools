#!/usr/bin/env python3
"""Tests for repository-root discovery and operational tool config loading."""

from __future__ import annotations

import os
import stat
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import pyproject_config as pc


class ConstantsTest(unittest.TestCase):
    """Public constants exposed by pyproject_config match the contract verbatim."""

    def test_gates_filename_and_allowed_non_stage_tables(self) -> None:
        self.assertEqual(pc.GATES_FILENAME, ".gates.toml")
        self.assertEqual(
            pc.ALLOWED_NON_STAGE_TABLES,
            frozenset({"mypy", "gate_tree", "web_subjects", "gate_cache"}),
        )

    def test_global_only_keys(self) -> None:
        self.assertEqual(
            dict(pc.GLOBAL_ONLY_KEYS),
            {
                "dep_audit": frozenset({"offline"}),
                "cli_doc_consistency": frozenset({"run_help", "check_positionals"}),
                "context_budget": frozenset({"default_budget_words"}),
                "pyproject_lint": frozenset({"forbid_root_tool_tables"}),
            },
        )

    def test_repo_bounded_keys(self) -> None:
        self.assertEqual(
            dict(pc.REPO_BOUNDED_KEYS),
            {
                "mypy": frozenset({"extra_paths"}),
                "claim_check": frozenset({"bases"}),
                "swift_gate": frozenset({"exclude"}),
            },
        )

    def test_ops_only_tables(self) -> None:
        self.assertEqual(
            pc.OPS_ONLY_TABLES,
            frozenset(
                {
                    "agent_status",
                    "actions_minutes",
                    "bug_report_export",
                    "build_toolkit",
                    "check_pass",
                    "ci",
                    "gate_hook",
                    "gate_tree",
                    "gate_tree_sweep",
                    "install_prereqs",
                    "memory_doctor",
                    "windows",
                    "workspace_backup",
                }
            ),
        )


class FindRepoRootTest(unittest.TestCase):
    """``find_repo_root`` locates the nearest enclosing git checkout root."""

    def test_finds_git_directory_from_nested_subdirectory(self) -> None:
        with TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve() / "repo"
            nested = repo / "a" / "b"
            nested.mkdir(parents=True)
            (repo / ".git").mkdir()
            self.assertEqual(pc.find_repo_root(nested), repo)

    def test_finds_git_worktree_file(self) -> None:
        with TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve() / "worktree"
            nested = repo / "pkg"
            nested.mkdir(parents=True)
            (repo / ".git").write_text(
                "gitdir: /repo/.git/worktrees/wt\n", encoding="utf-8", newline="\n"
            )
            self.assertEqual(pc.find_repo_root(nested), repo)

    def test_returns_none_when_no_git_marker_exists(self) -> None:
        with TemporaryDirectory() as tmp:
            plain = Path(tmp).resolve() / "plain"
            plain.mkdir()
            self.assertIsNone(pc.find_repo_root(plain))

    def test_stops_before_posix_world_writable_directory(self) -> None:
        with TemporaryDirectory() as tmp:
            shared = Path(tmp).resolve() / "shared"
            child = shared / "sub"
            child.mkdir(parents=True)
            (shared / ".git").mkdir()

            def fake_stat(path: Path, *, follow_symlinks: bool = True) -> mock.Mock:
                if path == shared:
                    return mock.Mock(st_mode=stat.S_IFDIR | 0o777)
                return mock.Mock(st_mode=stat.S_IFDIR | 0o700)

            with (
                mock.patch.object(pc.os, "name", "posix"),
                mock.patch.object(pc.os, "stat", side_effect=fake_stat),
            ):
                self.assertIsNone(pc.find_repo_root(child))

    def test_injected_is_dir_seam_finds_root_or_returns_none(self) -> None:
        repo = Path("/proj").resolve()
        nested = repo / "a" / "b"
        self.assertEqual(
            pc.find_repo_root(nested, is_dir=lambda p: p == repo / ".git"), repo
        )
        self.assertIsNone(pc.find_repo_root(nested, is_dir=lambda _p: False))

    def test_unresolvable_start_raises_config_error(self) -> None:
        with self.assertRaises(pc.ConfigError):
            pc.find_repo_root(Path("/proj/bad\x00path"))


class ReadOpsConfigTest(unittest.TestCase):
    """``read_ops_config`` loads config/ops/<tool>.toml with legacy pyproject fallback."""

    def test_ops_file_wins_over_legacy_pyproject(self) -> None:
        root = Path("/proj").resolve()
        ops_file = root / "config" / "ops" / "gate_tree.toml"
        pyproject = root / "pyproject.toml"
        bodies = {
            ops_file: 'max_workers = 4\nexclude = ["vendor"]\n',
            pyproject: "[tool.gate_tree]\nmax_workers = 1\n",
        }
        path, data = pc.read_ops_config(
            root,
            "gate_tree",
            is_file=bodies.__contains__,
            read_text=bodies.__getitem__,
        )
        self.assertEqual(path, ops_file)
        self.assertEqual(data, {"max_workers": 4, "exclude": ["vendor"]})

    def test_falls_back_to_legacy_pyproject_tool_table(self) -> None:
        root = Path("/proj").resolve()
        pyproject = root / "pyproject.toml"
        bodies = {pyproject: "[tool.gate_tree]\nmax_workers = 2\n"}
        path, data = pc.read_ops_config(
            root,
            "gate_tree",
            is_file=bodies.__contains__,
            read_text=bodies.__getitem__,
        )
        self.assertEqual(path, pyproject)
        self.assertEqual(data, {"max_workers": 2})

    def test_returns_none_and_empty_when_tool_table_absent_in_pyproject(self) -> None:
        root = Path("/proj").resolve()
        pyproject = root / "pyproject.toml"
        bodies = {pyproject: '[tool.other_tool]\nk = "v"\n'}
        path, data = pc.read_ops_config(
            root,
            "gate_tree",
            is_file=bodies.__contains__,
            read_text=bodies.__getitem__,
        )
        self.assertEqual((path, data), (None, {}))

    def test_returns_none_and_empty_when_no_config_files_exist(self) -> None:
        root = Path("/proj").resolve()
        path, data = pc.read_ops_config(
            root,
            "gate_tree",
            is_file=lambda _p: False,
            read_text=lambda _p: "",
        )
        self.assertEqual((path, data), (None, {}))

    def test_malformed_ops_file_raises_without_falling_back(self) -> None:
        root = Path("/proj").resolve()
        ops_file = root / "config" / "ops" / "gate_tree.toml"
        pyproject = root / "pyproject.toml"
        bodies = {
            ops_file: "not = = valid",
            pyproject: "[tool.gate_tree]\nmax_workers = 2\n",
        }
        with self.assertRaises(pc.ConfigError) as caught:
            pc.read_ops_config(
                root,
                "gate_tree",
                is_file=bodies.__contains__,
                read_text=bodies.__getitem__,
            )
        message = str(caught.exception)
        self.assertIn("cannot read or parse", message)
        self.assertIn(os.path.join("config", "ops", "gate_tree.toml"), message)
        self.assertNotIn(str(root), message)

    def test_unreadable_ops_file_raises_config_error(self) -> None:
        root = Path("/proj").resolve()
        ops_file = root / "config" / "ops" / "gate_tree.toml"

        def boom(_p: Path) -> str:
            raise OSError("permission denied")

        with self.assertRaises(pc.ConfigError):
            pc.read_ops_config(
                root,
                "gate_tree",
                is_file=lambda p: p == ops_file,
                read_text=boom,
            )

    def test_malformed_fallback_pyproject_raises_config_error(self) -> None:
        root = Path("/proj").resolve()
        pyproject = root / "pyproject.toml"
        with self.assertRaises(pc.ConfigError):
            pc.read_ops_config(
                root,
                "gate_tree",
                is_file=lambda p: p == pyproject,
                read_text=lambda _p: "bad = = toml",
            )

    def test_non_table_tool_entry_in_fallback_raises_config_error(self) -> None:
        root = Path("/proj").resolve()
        pyproject = root / "pyproject.toml"
        with self.assertRaises(pc.ConfigError):
            pc.read_ops_config(
                root,
                "gate_tree",
                is_file=lambda p: p == pyproject,
                read_text=lambda _p: '[tool]\ngate_tree = "bad"\n',
            )

    def test_invalid_tool_name_raises_config_error(self) -> None:
        root = Path("/proj").resolve()
        for bad_name in ("", "../escape", "a/b", "a\\b", "bad\x00name", "."):
            with self.subTest(bad_name=bad_name), self.assertRaises(pc.ConfigError):
                pc.read_ops_config(
                    root,
                    bad_name,
                    is_file=lambda _p: False,
                    read_text=lambda _p: "",
                )

    def test_real_filesystem_reads_ops_file_with_defaults(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ops_dir = root / "config" / "ops"
            ops_dir.mkdir(parents=True)
            ops_file = ops_dir / "gate_tree.toml"
            ops_file.write_text('mode = "fast"\n', encoding="utf-8", newline="\n")
            path, data = pc.read_ops_config(root, "gate_tree")
            self.assertEqual(path, ops_file)
            self.assertEqual(data, {"mode": "fast"})
