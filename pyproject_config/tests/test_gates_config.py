#!/usr/bin/env python3
"""Tests for layered gate config discovery, glob validation, and path-list reads."""

from __future__ import annotations

import os
import stat
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import pyproject_config as pc


def _sources(
    stage: str,
    start: Path,
    bodies: dict[Path, str],
    *,
    stop: Path | None = None,
    walk_down: bool = True,
    walk_dir: pc.WalkDirFn | None = None,
) -> tuple[pc.GateConfigSource, ...]:
    """Run ``read_gate_sources`` against an in-memory path-to-text mapping."""
    return pc.read_gate_sources(
        stage,
        start,
        stop=stop,
        walk_down=walk_down,
        is_file=bodies.__contains__,
        read_text=bodies.__getitem__,
        walk_dir=walk_dir,
    )


def _lists(
    stage: str,
    start: Path,
    bodies: dict[Path, str],
    *,
    keys: tuple[str, ...],
    bool_self_keys: tuple[str, ...] = (),
    stop: Path | None = None,
) -> dict[str, tuple[Path, ...]]:
    """Run ``read_gate_path_lists`` against an in-memory path-to-text mapping."""
    return pc.read_gate_path_lists(
        stage,
        start,
        keys=keys,
        bool_self_keys=bool_self_keys,
        stop=stop,
        is_file=bodies.__contains__,
        read_text=bodies.__getitem__,
    )


class ReadGateSourcesTest(unittest.TestCase):
    """``read_gate_sources`` collects layered sources in lowest-to-highest precedence."""

    def test_precedence_order_across_all_four_layers(self) -> None:
        with TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve() / "repo"
            sub = repo / "pkg"
            child = sub / "child"
            child.mkdir(parents=True)
            (repo / ".git").mkdir()
            (repo / "config" / "gates").mkdir(parents=True)

            fixtures = (
                (repo / "config" / "gates" / "widget_gate.toml", 'tier = "global"\n'),
                (repo / "pyproject.toml", '[tool.widget_gate]\ntier = "root_py"\n'),
                (sub / "pyproject.toml", '[tool.widget_gate]\ntier = "sub_py"\n'),
                (repo / ".gates.toml", '[widget_gate]\ntier = "root_gates"\n'),
                (sub / ".gates.toml", '[widget_gate]\ntier = "sub_gates"\n'),
                (child / ".gates.toml", '[widget_gate]\ntier = "child_gates"\n'),
            )
            for path, content in fixtures:
                path.write_text(content, encoding="utf-8", newline="\n")

            sources = pc.read_gate_sources("widget_gate", sub)
            self.assertEqual(
                [(s.path, s.base_dir, s.table["tier"], s.is_legacy) for s in sources],
                [
                    (fixtures[0][0], repo, "global", False),
                    (fixtures[1][0], repo, "root_py", True),
                    (fixtures[2][0], sub, "sub_py", True),
                    (fixtures[3][0], repo, "root_gates", False),
                    (fixtures[4][0], sub, "sub_gates", False),
                    (fixtures[5][0], child, "child_gates", False),
                ],
            )

    def test_walk_down_false_skips_descendants(self) -> None:
        with TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve() / "repo"
            child = repo / "child"
            child.mkdir(parents=True)
            (repo / ".git").mkdir()
            (repo / ".gates.toml").write_text(
                '[widget_gate]\nexclude = ["a"]\n', encoding="utf-8", newline="\n"
            )
            (child / ".gates.toml").write_text(
                '[widget_gate]\nexclude = ["b"]\n', encoding="utf-8", newline="\n"
            )
            sources = pc.read_gate_sources("widget_gate", repo, walk_down=False)
            self.assertEqual([s.path for s in sources], [repo / ".gates.toml"])

    def test_real_downward_walk_skips_venvs_nested_checkouts_and_caches(self) -> None:
        with TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve() / "repo"
            kept = repo / "kept"
            kept.mkdir(parents=True)
            (repo / ".git").mkdir()
            (kept / ".gates.toml").write_text(
                '[widget_gate]\nexclude = ["x"]\n', encoding="utf-8", newline="\n"
            )
            for rel, extra in (
                ("custom_env", ("pyvenv.cfg", "home = /usr/bin\n")),
                ("nested_repo", (".git", None)),
                ("node_modules", None),
            ):
                skipped = repo / rel
                skipped.mkdir()
                if extra is not None:
                    name, text = extra
                    if text is None:
                        (skipped / name).mkdir()
                    else:
                        (skipped / name).write_text(
                            text, encoding="utf-8", newline="\n"
                        )
                (skipped / ".gates.toml").write_text(
                    '[widget_gate]\nexclude = ["skip"]\n',
                    encoding="utf-8",
                    newline="\n",
                )

            sources = pc.read_gate_sources("widget_gate", repo)
            self.assertEqual([s.path for s in sources], [kept / ".gates.toml"])

    def test_fake_fs_skips_real_downward_disk_walk_when_walk_dir_is_none(self) -> None:
        with TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve() / "repo"
            child = repo / "child"
            child.mkdir(parents=True)
            (child / ".gates.toml").write_text(
                "not = = valid", encoding="utf-8", newline="\n"
            )
            self.assertEqual(_sources("widget_gate", repo, {}, stop=repo), ())

    def test_walk_dir_seam_supplies_descendants_and_deduplicates_start(self) -> None:
        root = Path("/proj").resolve()
        sub = root / "sub"
        outside = Path("/elsewhere").resolve() / ".gates.toml"
        bodies = {
            root / ".gates.toml": '[widget_gate]\nexclude = ["a"]\n',
            sub / ".gates.toml": '[widget_gate]\nexclude = ["b"]\n',
        }
        sources = _sources(
            "widget_gate",
            root,
            bodies,
            stop=root,
            walk_dir=lambda _d: [root / ".gates.toml", sub / ".gates.toml", outside],
        )
        self.assertEqual(
            [s.path for s in sources], [root / ".gates.toml", sub / ".gates.toml"]
        )

    def test_global_only_keys_allowed_at_root_and_non_global_allowed_nested(
        self,
    ) -> None:
        root = Path("/proj").resolve()
        sub = root / "sub"
        ok_bodies = {
            root / "config" / "gates" / "dep_audit.toml": 'offline = "skip"\n',
            root / ".gates.toml": '[dep_audit]\noffline = "skip"\n',
            sub / ".gates.toml": '[dep_audit]\nexclude = ["vendor"]\n',
        }
        self.assertEqual(len(_sources("dep_audit", sub, ok_bodies, stop=root)), 3)

        bad_bodies = {sub / ".gates.toml": '[dep_audit]\noffline = "skip"\n'}
        with self.assertRaises(pc.ConfigError) as caught:
            _sources("dep_audit", sub, bad_bodies, stop=root)
        self.assertIn("global-only", str(caught.exception))
        self.assertIn("offline", str(caught.exception))

        for stop_arg in (root, None):
            with self.subTest(stop=stop_arg), self.assertRaises(pc.ConfigError):
                _sources(
                    "dep_audit",
                    root,
                    bad_bodies,
                    stop=stop_arg,
                    walk_dir=lambda _d: [sub / ".gates.toml"],
                )

    def test_file_target_outside_stop_and_unrelated_tables(self) -> None:
        root = Path("/proj").resolve()
        target_file = root / "mod.py"
        bodies = {
            target_file: "",
            root / ".gates.toml": '[other_gate]\nexclude = ["x"]\n',
            root / "pyproject.toml": '[tool.other_gate]\nexclude = ["y"]\n',
        }
        self.assertEqual(_sources("widget_gate", target_file, bodies, stop=root), ())
        self.assertEqual(_sources("widget_gate", Path("/elsewhere"), {}, stop=root), ())

    def test_malformed_gates_toml_non_table_and_bad_stage_name_raise(self) -> None:
        root = Path("/proj").resolve()
        gates_file = root / ".gates.toml"
        with self.assertRaises(pc.ConfigError):
            _sources("widget_gate", root, {gates_file: "bad = = toml"}, stop=root)
        with self.assertRaises(pc.ConfigError):
            _sources(
                "widget_gate",
                root,
                {gates_file: 'widget_gate = "not a table"\n'},
                stop=root,
            )
        with self.assertRaises(pc.ConfigError):
            _sources("../bad", root, {}, stop=root)

    def test_temp_dir_without_git_and_posix_world_writable_stop(self) -> None:
        with TemporaryDirectory() as tmp:
            shared = Path(tmp).resolve() / "shared"
            sub = shared / "sub"
            sub.mkdir(parents=True)
            (shared / "config" / "gates").mkdir(parents=True)
            gate_file = shared / "config" / "gates" / "widget_gate.toml"
            gate_file.write_text('exclude = ["a"]\n', encoding="utf-8", newline="\n")

            sources = pc.read_gate_sources("widget_gate", sub)
            self.assertEqual([s.path for s in sources], [gate_file])

            def fake_stat(path: Path, *, follow_symlinks: bool = True) -> mock.Mock:
                mode = 0o777 if path == shared else 0o700
                return mock.Mock(st_mode=stat.S_IFDIR | mode)

            with (
                mock.patch.object(pc.os, "name", "posix"),
                mock.patch.object(pc.os, "stat", side_effect=fake_stat),
            ):
                self.assertEqual(pc.read_gate_sources("widget_gate", sub), ())


class ValidateExcludeGlobTest(unittest.TestCase):
    """``validate_exclude_glob`` rejects dangerous or catch-all patterns."""

    def test_valid_patterns_return_unchanged(self) -> None:
        source = Path(".gates.toml")
        for pattern in ("*.py", "vendor/**", "**/*.min.js", "dist/*", "foo..bar/*.c"):
            with self.subTest(pattern=pattern):
                self.assertEqual(pc.validate_exclude_glob(pattern, source), pattern)

    def test_rejects_empty_nul_absolute_traversal_and_all_wildcards(self) -> None:
        source = Path(".gates.toml")
        bad_patterns = (
            "",
            "   ",
            "a\x00b",
            "/etc",
            "/*",
            "C:/foo",
            "C:\\foo",
            "C:foo",
            "\\foo",
            "../**",
            "a/../b",
            "..\\foo",
            "..",
            "*",
            "**",
            "**/*",
            "**\\*",
            "./**/*",
            ".",
            "**/**",
        )
        for pattern in bad_patterns:
            with (
                self.subTest(pattern=pattern),
                self.assertRaises(pc.ConfigError) as exc,
            ):
                pc.validate_exclude_glob(pattern, source)
            self.assertNotIn("\x00", str(exc.exception))
            self.assertIn(".gates.toml", str(exc.exception))


class ReadGatePathListsTest(unittest.TestCase):
    """``read_gate_path_lists`` resolves, bounds, and guards layered path lists."""

    def test_boolean_self_keys_expand_true_and_false_and_reject_bad_shapes(
        self,
    ) -> None:
        root = Path("/proj").resolve()
        sub = root / "sub"
        bodies = {
            root / ".gates.toml": "[widget_gate]\nexempt = false\n",
            sub / ".gates.toml": '[widget_gate]\nexempt = true\nallow = ["ok"]\n',
        }
        result = _lists(
            "widget_gate",
            sub,
            bodies,
            keys=("exempt", "allow", "exclude"),
            bool_self_keys=("exempt",),
            stop=root,
        )
        self.assertEqual(result["exempt"], (sub,))
        self.assertEqual(result["allow"], ((sub / "ok").resolve(),))
        self.assertEqual(result["exclude"], ())

        with self.assertRaises(pc.ConfigError):
            _lists(
                "widget_gate",
                sub,
                {sub / ".gates.toml": "[widget_gate]\nexclude = true\n"},
                keys=("exclude",),
                bool_self_keys=("exempt",),
                stop=root,
            )
        with self.assertRaises(pc.ConfigError):
            _lists(
                "widget_gate",
                sub,
                {sub / ".gates.toml": "[widget_gate]\nexempt = 1\n"},
                keys=("exempt",),
                bool_self_keys=("exempt",),
                stop=root,
            )

    def test_parent_traversal_escape_and_absolute_paths_raise(self) -> None:
        root = Path("/proj").resolve()
        sub = root / "sub"
        cases = (
            '["../outside"]',
            '["/etc/passwd"]',
            '["C:/Windows"]',
            '["bad\\u0000path"]',
        )
        for raw_list in cases:
            bodies = {sub / ".gates.toml": f"[widget_gate]\nexclude = {raw_list}\n"}
            with self.subTest(raw_list=raw_list), self.assertRaises(pc.ConfigError):
                _lists("widget_gate", sub, bodies, keys=("exclude",), stop=root)

    def test_symlink_escape_with_local_lexical_path_raises_config_error(self) -> None:
        """Review Focus #1: symlink inside <dir> resolving outside <dir> MUST fail."""
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            outside = base / "outside"
            (outside / "secret").mkdir(parents=True)
            repo = base / "repo"
            unit = repo / "unit"
            unit.mkdir(parents=True)
            (repo / ".git").mkdir()
            os.symlink(outside, unit / "link", target_is_directory=True)
            (unit / ".gates.toml").write_text(
                '[widget_gate]\nexclude = ["link/secret"]\n',
                encoding="utf-8",
                newline="\n",
            )
            with self.assertRaises(pc.ConfigError) as caught:
                pc.read_gate_path_lists("widget_gate", unit, keys=("exclude",))
            self.assertIn("escapes", str(caught.exception))

    def test_repo_bounded_keys_allow_sibling_inside_repo_but_forbid_escaping_repo(
        self,
    ) -> None:
        root = Path("/proj").resolve()
        sub = root / "sub"
        ok = {sub / ".gates.toml": '[swift_gate]\nexclude = ["../shared_vendor"]\n'}
        self.assertEqual(
            _lists("swift_gate", sub, ok, keys=("exclude",), stop=root)["exclude"],
            ((root / "shared_vendor").resolve(),),
        )
        bad = {sub / ".gates.toml": '[swift_gate]\nexclude = ["../../outside_repo"]\n'}
        with self.assertRaises(pc.ConfigError) as caught:
            _lists("swift_gate", sub, bad, keys=("exclude",), stop=root)
        self.assertIn("escapes", str(caught.exception))

    def test_nested_unit_boundary_guard_drops_ancestor_exclude_covering_start(
        self,
    ) -> None:
        root = Path("/proj").resolve()
        parent = root / "parent"
        child = parent / "child"
        bodies = {
            parent / ".gates.toml": (
                "[widget_gate]\n"
                'exclude = ["child", "other", "child/inner", "."]\n'
                'allow = ["child"]\n'
            ),
            child / ".gates.toml": '[widget_gate]\nexclude = ["local"]\n',
        }
        result = _lists(
            "widget_gate", child, bodies, keys=("exclude", "allow"), stop=root
        )
        self.assertEqual(
            result["exclude"],
            (
                (parent / "other").resolve(),
                (parent / "child" / "inner").resolve(),
                (child / "local").resolve(),
            ),
        )
        self.assertEqual(result["allow"], (child,))

    def test_config_gates_exclude_covering_start_and_deduplication(self) -> None:
        root = Path("/proj").resolve()
        sub = root / "sub"
        bodies = {
            root / "config" / "gates" / "widget_gate.toml": (
                'exclude = ["sub", "sub/a"]\n'
            ),
            sub / ".gates.toml": '[widget_gate]\nexclude = ["a", "b"]\n',
        }
        result = _lists("widget_gate", sub, bodies, keys=("exclude",), stop=root)
        self.assertEqual(
            result["exclude"], (sub, (sub / "a").resolve(), (sub / "b").resolve())
        )
        self.assertEqual(
            _lists("widget_gate", Path("/elsewhere"), {}, keys=("exclude",), stop=root),
            {"exclude": ()},
        )


class ReadPathListsDelegationTest(unittest.TestCase):
    """Existing ``read_path_lists`` / ``read_path_lists_if_present`` delegation."""

    def test_delegates_when_config_gates_or_dot_gates_carries_table(self) -> None:
        root = Path("/proj").resolve()
        sub = root / "sub"
        bodies = {
            root / "config" / "gates" / "widget_gate.toml": 'exclude = ["a"]\n',
            root / "pyproject.toml": '[tool.widget_gate]\nexclude = ["../ext"]\n',
            sub / ".gates.toml": '[widget_gate]\nexclude = ["b"]\n',
        }
        lists = pc.read_path_lists(
            sub,
            table="widget_gate",
            keys=("exclude", "allow"),
            stop=root,
            allow_outside_base=True,
            is_file=bodies.__contains__,
            read_text=bodies.__getitem__,
        )
        self.assertEqual(
            lists,
            {
                "exclude": [
                    (root / "a").resolve(),
                    (root / "../ext").resolve(),
                    (sub / "b").resolve(),
                ],
                "allow": [],
            },
        )
        present = pc.read_path_lists_if_present(
            sub,
            table="widget_gate",
            keys=("exclude",),
            stop=root,
            allow_outside_base=True,
            is_file=bodies.__contains__,
            read_text=bodies.__getitem__,
        )
        self.assertEqual(present, {"exclude": lists["exclude"]})

    def test_ops_only_table_and_read_tool_table_do_not_delegate(self) -> None:
        root = Path("/proj").resolve()
        bodies = {
            root / "config" / "gates" / "gate_tree.toml": 'exclude = ["from_gates"]\n',
            root / ".gates.toml": '[gate_tree]\nexclude = ["from_dot"]\n',
            root / "pyproject.toml": '[tool.gate_tree]\nexclude = ["from_legacy"]\n',
        }
        lists = pc.read_path_lists(
            root,
            table="gate_tree",
            keys=("exclude",),
            stop=root,
            is_file=bodies.__contains__,
            read_text=bodies.__getitem__,
        )
        self.assertEqual(lists, {"exclude": [(root / "from_legacy").resolve()]})
        found = pc.read_tool_table(
            root,
            table="gate_tree",
            stop=root,
            is_file=bodies.__contains__,
            read_text=bodies.__getitem__,
        )
        self.assertEqual(found, (root / "pyproject.toml", {"exclude": ["from_legacy"]}))
