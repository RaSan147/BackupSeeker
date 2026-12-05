"""Tests for the shared restore planner used by both the GUI and the portable CLI."""

from __future__ import annotations

import io
import os
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from BackupSeeker.archive import portable_contract as pc
from BackupSeeker.core import ConfigManager, GameProfile, run_backup, run_restore
from BackupSeeker.plugins.base import GamePlugin
from BackupSeeker.ui_shared import format_restore_confirmation_text


class _MultiRepackPlugin(GamePlugin):
	game_id = "multi_repack_game"
	game_name = "Multi Repack Game"

	def __init__(self, sources: list[dict]) -> None:
		self._sources = sources

	@property
	def save_sources(self) -> list[dict]:
		return self._sources


def _plugin(*pairs: tuple[str, list[Path]]) -> _MultiRepackPlugin:
	return _MultiRepackPlugin(
		[{"id": ident, "kind": "directory", "paths": [str(p) for p in paths]} for ident, paths in pairs]
	)


class TestSharedRestorePlanner(unittest.TestCase):
	def test_choose_existing_destination_prefers_non_empty(self) -> None:
		with tempfile.TemporaryDirectory() as td:
			base = Path(td)
			empty = base / "empty"
			full = base / "full"
			empty.mkdir()
			full.mkdir()
			(full / "a.sav").write_text("x")
			chosen = pc.choose_existing_destination([str(empty), str(full)])
			self.assertIsNotNone(chosen)
			assert chosen is not None
			self.assertEqual(chosen.name, "full")

	def test_choose_existing_destination_ignores_missing_paths(self) -> None:
		with tempfile.TemporaryDirectory() as td:
			base = Path(td)
			self.assertIsNone(pc.choose_existing_destination([str(base / "nope" / "deeper")]))
			self.assertFalse((base / "nope").exists())

	def test_wrapper_transform_flat_to_wrapped(self) -> None:
		with tempfile.TemporaryDirectory() as td:
			dest = Path(td)
			(dest / "76561197960267366" / "Slots").mkdir(parents=True)
			strip, add = pc.compute_wrapper_dir_transform(dest, ["Slots/Slot_1/Data.sav"])
			self.assertIsNone(strip)
			self.assertEqual(add, "76561197960267366")

	def test_wrapper_transform_wrapped_to_flat(self) -> None:
		with tempfile.TemporaryDirectory() as td:
			dest = Path(td)
			(dest / "Slots").mkdir(parents=True)
			strip, add = pc.compute_wrapper_dir_transform(dest, ["76561197960267366/Slots/Slot_1/Data.sav"])
			self.assertEqual(strip, "76561197960267366")
			self.assertIsNone(add)

	def test_wrapper_transform_ignores_empty_sibling_dir_for_flat_archive(self) -> None:
		"""A flat archive must not be captured by an unrelated empty folder (e.g. leftover 'Saves')."""
		with tempfile.TemporaryDirectory() as td:
			dest = Path(td)
			(dest / "76561197960267366" / "Slots").mkdir(parents=True)
			(dest / "Saves").mkdir()
			strip, add = pc.compute_wrapper_dir_transform(dest, ["Slots/Slot_1/Data.sav"])
			self.assertIsNone(strip)
			self.assertEqual(add, "76561197960267366")

	def test_wrapper_transform_flat_archive_only_empty_dest_dir(self) -> None:
		"""Flat archives with leaf files should not be wrapped into an arbitrary empty folder."""
		with tempfile.TemporaryDirectory() as td:
			dest = Path(td)
			(dest / "OnlyDir").mkdir()
			self.assertEqual(pc.compute_wrapper_dir_transform(dest, ["achievements.ini"]), (None, None))

	def test_wrapper_transform_between_wrappers(self) -> None:
		with tempfile.TemporaryDirectory() as td:
			dest = Path(td)
			(dest / "epic_abc123" / "Slots").mkdir(parents=True)
			strip, add = pc.compute_wrapper_dir_transform(dest, ["76561197960267366/Slots/x.sav"])
			self.assertEqual(strip, "76561197960267366")
			self.assertEqual(add, "epic_abc123")

	def test_wrapper_transform_already_aligned(self) -> None:
		with tempfile.TemporaryDirectory() as td:
			dest = Path(td)
			(dest / "Slots").mkdir()
			self.assertEqual(pc.compute_wrapper_dir_transform(dest, ["Slots/a.sav"]), (None, None))

	def test_target_path_applies_transform(self) -> None:
		target = pc.RestoreTargetPlan(
			sanitized_key="k",
			dest_root=Path("C:/dest"),
			strip_prefix="old",
			add_prefix="new",
		)
		self.assertEqual(target.map_rel("old/Slots/a.sav"), "new/Slots/a.sav")
		self.assertEqual(target.map_rel("other/a.sav"), "new/other/a.sav")

	def test_is_within_root_blocks_escape(self) -> None:
		with tempfile.TemporaryDirectory() as td:
			root = Path(td)
			self.assertTrue(pc.is_within_root(root, root / "a" / "b.sav"))
			self.assertFalse(pc.is_within_root(root, root / ".." / "evil.sav"))

	def test_build_plan_raises_without_any_existing_dir(self) -> None:
		with tempfile.TemporaryDirectory() as td:
			base = Path(td)
			with self.assertRaises(pc.RestoreTargetError):
				pc.build_restore_plan({"k": ["a.sav"]}, {"k": [str(base / "missing")]})

	def test_build_plan_migrates_to_existing_component_target(self) -> None:
		with tempfile.TemporaryDirectory() as td:
			base = Path(td)
			other = base / "other_repack"
			other.mkdir()
			plan = pc.build_restore_plan(
				{"k": ["Slots/a.sav"]},
				{"k": [str(base / "missing")]},
				migration_candidates=[str(other)],
			)
			self.assertEqual(len(plan), 1)
			self.assertEqual(plan[0].dest_root.resolve(), other.resolve())

	def test_best_destination_prefers_layout_matching_candidate(self) -> None:
		"""One key with alternative roots: the existing one is used (missing ones never created)."""
		with tempfile.TemporaryDirectory() as td:
			base = Path(td)
			parent = base / "883710"
			nested = parent / "remote"
			nested.mkdir(parents=True)

			chosen = pc.choose_existing_destination([str(parent / "absent"), str(nested)])
			self.assertIsNotNone(chosen)
			assert chosen is not None
			self.assertEqual(chosen.resolve(), nested.resolve())

	def test_wrapper_transform_strips_dest_named_wrapper(self) -> None:
		"""If the destination folder's own name is an archive wrapper, that wrapper is stripped.

		This is plain structural alignment: files must land inside ``dest`` at the depth the
		game reads them, not one level too deep.
		"""
		with tempfile.TemporaryDirectory() as td:
			remote = Path(td) / "RUNE" / "883710" / "remote"
			remote.mkdir(parents=True)
			rels = ["remote/win64_save/slot1.bin", "win64_save/slot1.bin"]
			strip, add = pc.compute_wrapper_dir_transform(remote, rels)
			self.assertEqual((strip, add), ("remote", None))

			target = pc.RestoreTargetPlan("rune", remote, strip, add)
			expected = remote / "win64_save" / "slot1.bin"
			for rel in rels:
				self.assertEqual(target.target_path(rel), expected)

	def test_wrapper_transform_strips_dest_named_wrapper_when_empty(self) -> None:
		"""The same alignment must work when the destination folder is still empty."""
		with tempfile.TemporaryDirectory() as td:
			remote = Path(td) / "RUNE" / "883710" / "remote"
			remote.mkdir(parents=True)
			self.assertEqual(
				pc.compute_wrapper_dir_transform(remote, ["remote/win64_save/x.bin"]),
				("remote", None),
			)


class TestAlternativeRoots(unittest.TestCase):
	"""A key listing alternative roots must resolve to one folder, never walk a folder twice."""

	def test_paths_priority_selects_single_existing_root(self) -> None:
		from BackupSeeker.plugins.base import GamePlugin
		from BackupSeeker.plugins.save_sources import select_entry_paths

		with tempfile.TemporaryDirectory() as td:
			base = Path(td)
			deep = base / "883710" / "remote" / "win64_save"
			shallow = base / "883710" / "remote"
			deep.mkdir(parents=True)

			entry = {
				"id": "rune",
				"kind": "directory",
				"paths": [str(deep), str(shallow)],
				"paths_priority": True,
			}
			self.assertEqual(select_entry_paths(entry), [str(deep)])

			# Without the flag both are walked (multi-location saves stay supported).
			entry_multi = dict(entry)
			entry_multi.pop("paths_priority")
			self.assertEqual(len(select_entry_paths(entry_multi)), 2)

	def test_paths_priority_falls_back_to_list_when_none_exist(self) -> None:
		from BackupSeeker.plugins.save_sources import select_entry_paths

		entry = {
			"id": "k",
			"kind": "directory",
			"paths": ["/definitely/not/here/a", "/definitely/not/here/b"],
			"paths_priority": True,
		}
		self.assertEqual(len(select_entry_paths(entry)), 2)

	def test_emulator_sources_declare_priority_for_subfolder_pairs(self) -> None:
		from BackupSeeker.plugins.stray import StrayPlugin

		plug = StrayPlugin()
		for src in plug.save_sources:
			if src.get("kind") != "directory":
				continue
			paths = [str(p) for p in src.get("paths") or []]
			if len(paths) < 2:
				continue
			# Any entry listing >1 root must be an explicit choice, not an accidental double walk.
			if any(a.rstrip("\\/").lower().startswith(b.rstrip("\\/").lower() + "\\") for a in paths for b in paths if a != b):
				self.assertTrue(
					src.get("paths_priority"),
					f"{src.get('id')} lists a folder and its subfolder without paths_priority",
				)

	def test_nested_alternatives_do_not_duplicate_backup_files(self) -> None:
		from BackupSeeker.plugins.base import GamePlugin

		with tempfile.TemporaryDirectory() as td:
			base = Path(td)
			remote = base / "883710" / "remote"
			(remote / "win64_save").mkdir(parents=True)
			(remote / "win64_save" / "slot1.bin").write_text("save")

			class Nested(GamePlugin):
				game_id = "nested_real"
				game_name = "Nested Real"

				@property
				def save_sources(self):
					return [
						{
							"id": "rune",
							"kind": "directory",
							"paths": [str(remote / "win64_save"), str(remote)],
							"paths_priority": True,
						}
					]

			plug = Nested()
			prof = GameProfile(id="p", plugin_id="nested_real")
			cfg = ConfigManager()
			cfg.config_dir = base / "cfg"
			cfg.backups_dir = base / "bk"

			zp = base / "b.zip"
			run_backup(prof, cfg, plug, dest_zip=zp)
			with zipfile.ZipFile(zp) as zf:
				members = [n for n in zf.namelist() if not n.startswith("_backupseeker/")]
			self.assertEqual(members, ["rune/slot1.bin"])

			run_restore(prof, cfg, zp, plug, clear_first=True)
			self.assertTrue((remote / "win64_save" / "slot1.bin").exists())
			self.assertFalse((remote / "remote").exists())


class TestPortableRestorePipeline(unittest.TestCase):
	"""The stdlib CLI embedded in every backup ZIP must behave like the app restore."""

	def _make_bundle_dir(self, base: Path, roots: list[dict]) -> Path:
		seeker = base / "_backupseeker"
		seeker.mkdir(parents=True)
		import json

		(seeker / "bundle.json").write_text(
			json.dumps({"format": 1, "roots": roots, "plugin": {"clear_folder_on_restore": True}}),
			encoding="utf-8",
		)
		return base

	def test_portable_creates_nothing_for_missing_components(self) -> None:
		with tempfile.TemporaryDirectory() as td:
			base = Path(td)
			missing = base / "never_exists"
			present = base / "present"
			present.mkdir()
			(present / "achievements.ini").write_text("a=1")

			backup_root = self._make_bundle_dir(base / "restore", [
				{"sanitized_key": "unreal_native", "contracted_save_path": str(missing)},
				{"sanitized_key": "codex_dodi", "contracted_save_path": str(present)},
			])
			(backup_root / "unreal_native" / "Slots").mkdir(parents=True)
			(backup_root / "unreal_native" / "Slots" / "Slot_1.sav").write_text("save")
			(backup_root / "codex_dodi").mkdir()
			(backup_root / "codex_dodi" / "achievements.ini").write_text("a=1")

			ctx = pc.PortableRestoreContext(
				pc.load_bundle_from_seeker_dir(backup_root / "_backupseeker") or {},
				backup_root,
				backup_root / "_backupseeker" / "embed",
			)
			buf = io.StringIO()
			err = io.StringIO()
			with redirect_stdout(buf), redirect_stderr(err):
				ctx.run_default_file_and_registry()

			self.assertFalse(missing.exists())
			self.assertFalse((present / "Slots").exists())
			self.assertIn("No existing save folder found", err.getvalue())

	@unittest.skipIf(os.name != "nt", "junction test is Windows-only")
	def test_portable_adapts_wrapper_layout(self) -> None:
		with tempfile.TemporaryDirectory() as td:
			base = Path(td)
			saves = base / "SaveGames"
			(saves / "76561197960267366" / "Slots").mkdir(parents=True)

			backup_root = self._make_bundle_dir(base / "restore", [
				{"sanitized_key": "unreal_native", "contracted_save_path": str(saves)},
			])
			(backup_root / "unreal_native" / "Slots" / "Slot_1").mkdir(parents=True)
			(backup_root / "unreal_native" / "Slots" / "Slot_1" / "Data.sav").write_text("payload")

			ctx = pc.PortableRestoreContext(
				pc.load_bundle_from_seeker_dir(backup_root / "_backupseeker") or {},
				backup_root,
				base / "embed",
			)
			buf = io.StringIO()
			original = pc.prompt_yes
			pc.prompt_yes = lambda _q: True
			try:
				with redirect_stdout(buf):
					ctx.run_default_file_and_registry()
			finally:
				pc.prompt_yes = original

			expected = saves / "76561197960267366" / "Slots" / "Slot_1" / "Data.sav"
			self.assertTrue(expected.exists())
			self.assertEqual(expected.read_text(), "payload")
			self.assertFalse((saves / "Slots").exists())


class TestPortableLoaderContract(unittest.TestCase):
	"""The embedded loader must honour the same plugin conventions as the app."""

	def test_loader_has_no_defensive_attribute_probing(self) -> None:
		"""Plugin modules are first-party code: ``EXPORT`` and ``portable_restore`` are guaranteed."""

		import inspect as _inspect

		from BackupSeeker.archive.templates import portable_loader as loader

		src = _inspect.getsource(loader.main)
		self.assertIn("mod.EXPORT", src)
		self.assertNotIn("getattr(mod", src)
		self.assertNotIn("hasattr(mod", src)

	def test_embedded_stub_exposes_save_sources_module(self) -> None:
		"""Without this stub every mechanical plugin fails to import and restore degrades."""
		import sys as _sys

		from BackupSeeker.archive.templates import portable_loader as loader

		keys = (
			"BackupSeeker",
			"BackupSeeker.core",
			"BackupSeeker.plugins",
			"BackupSeeker.plugins.base",
			"BackupSeeker.plugins.save_sources",
			"BackupSeeker.plugins.prompt_validation",
		)
		# Start from a clean slate so the stubs (not the real package) get installed.
		saved = {k: _sys.modules.pop(k) for k in keys if k in _sys.modules}
		try:
			loader._install_minimal_backupseeker_stubs()
			from BackupSeeker.plugins.base import GamePlugin

			self.assertTrue(callable(GamePlugin.portable_restore))
			self.assertEqual(GamePlugin.save_sources, [])
			self.assertIn("BackupSeeker.plugins.save_sources", _sys.modules)
			self.assertIn("BackupSeeker.plugins.prompt_validation", _sys.modules)
		finally:
			for key in keys:
				_sys.modules.pop(key, None)
			_sys.modules.update(saved)


class TestRestoreConfirmationFacts(unittest.TestCase):
	def test_details_and_text_describe_actual_targets(self) -> None:
		from BackupSeeker.core import restore_confirmation_details

		with tempfile.TemporaryDirectory() as td:
			base = Path(td)
			present = base / "present"
			present.mkdir()
			(present / "Slot_1.sav").write_text("x")

			plug = _plugin(("saves", [present]), ("other", [base / "missing"]))
			prof = GameProfile(id="p", plugin_id="multi_repack_game")
			cfg = ConfigManager()
			cfg.config_dir = base / "config"
			cfg.backups_dir = base / "backups"

			zip_path = base / "b.zip"
			run_backup(prof, cfg, plug, dest_zip=zip_path)

			details = restore_confirmation_details(prof, plug, cfg, zip_path)
			self.assertTrue(details["targets_resolved"])
			self.assertEqual(len(details["roots"]), 1)
			self.assertEqual(Path(details["roots"][0]["expanded_path"]).resolve(), present.resolve())

			text = format_restore_confirmation_text(details, zip_path.name)
			self.assertNotIn(str(base / "missing"), text)

	def test_details_report_unresolved_component(self) -> None:
		from BackupSeeker.archive.bundle import build_bundle
		from BackupSeeker.core import restore_confirmation_details

		with tempfile.TemporaryDirectory() as td:
			base = Path(td)
			plug = _plugin(("saves", [base / "missing"]))
			prof = GameProfile(id="p", plugin_id="multi_repack_game")
			cfg = ConfigManager()
			cfg.config_dir = base / "config"
			cfg.backups_dir = base / "backups"

			body = build_bundle(
				created_at="2026-01-01T00:00:00",
				profile_id="p",
				display_name="Game",
				plugin_id="multi_repack_game",
				plugin_version="1.0",
				file_patterns=["*"],
				manifest_keys=["saves"],
				logical_keys_map={"saves": "saves"},
				roots=[
					{
						"logical_key": "saves",
						"sanitized_key": "saves",
						"contracted_save_path": str(base / "missing"),
						"included_in_archive": True,
						"files_in_backup": 1,
					}
				],
				plugin_snapshot={"game_id": "multi_repack_game"},
				registry_export=None,
			)
			zp = base / "x.zip"
			with zipfile.ZipFile(zp, "w") as zf:
				import json

				zf.writestr("_backupseeker/bundle.json", json.dumps(body))
				zf.writestr("saves/Slot_1.sav", "x")

			details = restore_confirmation_details(prof, plug, cfg, zp)
			self.assertFalse(details["targets_resolved"])
			self.assertEqual(details["unresolved_component"], "saves")

			text = format_restore_confirmation_text(details, zp.name)
			self.assertIn("Launch the game", text)

	def test_restore_does_not_wipe_when_target_unresolved(self) -> None:
		with tempfile.TemporaryDirectory() as td:
			base = Path(td)
			saves = base / "saves"
			saves.mkdir()
			(saves / "Slot_1.sav").write_text("keep me")

			plug = _plugin(("saves", [saves]))
			prof = GameProfile(id="p", plugin_id="multi_repack_game")
			cfg = ConfigManager()
			cfg.config_dir = base / "config"
			cfg.backups_dir = base / "backups"

			zp = base / "b.zip"
			run_backup(prof, cfg, plug, dest_zip=zp)

			# Remove the folder afterwards: restore must refuse and leave nothing destroyed.
			import shutil

			shutil.rmtree(saves)
			with self.assertRaises(FileNotFoundError):
				run_restore(prof, cfg, zp, plug)
			self.assertFalse(saves.exists())

			# Recreate with data and ensure a successful restore keeps only backup content.
			saves.mkdir()
			(saves / "Slot_1.sav").write_text("new data")
			run_restore(prof, cfg, zp, plug, clear_first=True)
			self.assertEqual((saves / "Slot_1.sav").read_text(), "keep me")


if __name__ == "__main__":
	unittest.main()
