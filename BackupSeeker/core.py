"""Core logic for BackupSeeker Game Save Manager.

This module is a cleaned-up, importable version of the single-file
implementation in `gemini.py`. It exposes reusable building blocks
without any GUI wiring so other tools can call into it.
"""

from __future__ import annotations

import fnmatch
import glob
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, cast
import time

try:
	import winreg
except Exception:  # pragma: no cover
	winreg = None

if winreg is not None:
	_WINREG_HKEY_BY_NAME: dict[str, Any] = {
		"HKEY_CLASSES_ROOT": winreg.HKEY_CLASSES_ROOT,
		"HKEY_CURRENT_USER": winreg.HKEY_CURRENT_USER,
		"HKEY_LOCAL_MACHINE": winreg.HKEY_LOCAL_MACHINE,
		"HKEY_USERS": winreg.HKEY_USERS,
		"HKEY_CURRENT_CONFIG": winreg.HKEY_CURRENT_CONFIG,
	}
else:
	_WINREG_HKEY_BY_NAME = {}

from . import archive as _archive_ns
from . import plugin_runtime as _pr
from .archive.constants import (
	BACKUP_BUNDLE_PATH,
	PORTABLE_CONTRACT_EMBED_PATH,
	PORTABLE_LOADER_EMBED_PATH,
	RESTORE_CLI_PATH,
	ZIP_README_PATH,
)
from .pyroDB4 import PyroDB, PyroTable
from .archive.metadata import (  # noqa: F401
	cached_archive_metadata,
	read_archive_metadata,
	summarize_archive_metadata,
)
from .archive.restore_core import is_safe_zip_member_rest
from .registry_win import export_registry_entries

# Single ZIP member uncompressed size guard (restore / UI probe).
MAX_RESTORE_ENTRY_UNCOMPRESSED_BYTES = 512 * 1024 * 1024
CONFIG_FORMAT_VERSION = 1


def _normalize_ui_view_value(raw: object, default: str = "list") -> str:
	"""Normalize persisted list/cards toggle to 'list' or 'cards'."""

	s = str(raw).strip().lower() if raw is not None else ""
	if s in ("cards", "card"):
		return "cards"
	if s == "list":
		return "list"
	if s.startswith("c"):
		return "cards"
	return default if default in ("list", "cards") else "list"


def log_and_reraise(ctx: str, *, likely_cause: str | None = None) -> None:
	"""Emit a full traceback with context, optional root-cause hint; re-raises the active exception."""
	hint = f"\nLikely cause: {likely_cause}" if likely_cause else ""
	logging.error(
		"%s\n%s%s\n%s",
		"!" * 72,
		ctx,
		hint,
		"!" * 72,
		exc_info=True,
	)
	raise


def sanitize_backup_filename_component(label: str, *, max_len: int = 80) -> str:
	"""Safe fragment for backup .zip filenames (Windows-safe, no trailing dots/spaces)."""

	s = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", (label or "").strip())
	s = re.sub(r"_+", "_", s).strip(" ._")
	if not s:
		s = "backup"
	return s[:max_len]


def _manifest_roots_from_profile(
	profile: GameProfile,
	plugin: object | None,
	*,
	manifest_keys: set[str],
	key_to_logical: dict[str, str],
	archive_rows: list[tuple[str, Path, Path]],
) -> list[dict[str, Any]]:
	"""Build ``roots`` entries for format 4 (one row per configured save root)."""

	count_by_sk: dict[str, int] = {}
	for sk, _, _ in archive_rows:
		count_by_sk[sk] = count_by_sk.get(sk, 0) + 1

	roots_out: list[dict[str, Any]] = []
	for logical_key, contracted in profile.effective_save_locations(plugin):
		sk = zip_sanitized_key(logical_key, plugin)
		logical = key_to_logical.get(sk, logical_key)
		roots_out.append(
			{
				"logical_key": logical,
				"sanitized_key": sk,
				"contracted_save_path": contracted,
				"included_in_archive": sk in manifest_keys,
				"files_in_backup": int(count_by_sk.get(sk, 0)),
			}
		)
	return roots_out


class PathUtils:
	"""Robust path manipulation and environment variable handling."""

	_shell_folders_cache: dict[str, str] = {}

	@staticmethod
	def get_windows_shell_folder(name: str, default_fallback: str) -> str:
		if name in PathUtils._shell_folders_cache:
			return PathUtils._shell_folders_cache[name]

		val = None
		if winreg is not None:
			try:
				reg_path = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
				with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_path) as key:
					raw_val, _ = winreg.QueryValueEx(key, name)
					val = os.path.expandvars(raw_val)
			except Exception:
				pass

		if not val:
			val = os.path.expandvars(default_fallback)

		PathUtils._shell_folders_cache[name] = val
		return val

	@staticmethod
	def clean_input_path(raw_path: str) -> str:
		if not raw_path:
			return ""
		clean = raw_path.strip()
		if clean.lower().startswith("file:///"):
			clean = clean[8:]
		elif clean.lower().startswith("file://"):
			clean = clean[7:]
		return os.path.normpath(clean)

	@staticmethod
	def expand(path_str: str) -> Path:
		if not path_str:
			return Path("")

		if platform.system() == "Windows":
			norm_path = path_str.replace("\\", "/")
			mappings = [
				(r"^%USERPROFILE%/(?:OneDrive/)?Documents", "Personal", "%USERPROFILE%/Documents"),
				(r"^%USERPROFILE%/(?:OneDrive/)?Saved Games", "{4C5C2F52-7905-46D2-9598-E73F28247014}", "%USERPROFILE%/Saved Games"),
				(r"^%USERPROFILE%/(?:OneDrive/)?Desktop", "Desktop", "%USERPROFILE%/Desktop"),
				(r"^%USERPROFILE%/(?:OneDrive/)?Pictures", "My Pictures", "%USERPROFILE%/Pictures"),
				(r"^%USERPROFILE%/(?:OneDrive/)?Music", "My Music", "%USERPROFILE%/Music"),
				(r"^%USERPROFILE%/(?:OneDrive/)?Videos", "My Video", "%USERPROFILE%/Videos"),
			]

			for pattern, reg_name, fallback in mappings:
				if re.match(pattern, norm_path, re.IGNORECASE):
					real_path = PathUtils.get_windows_shell_folder(reg_name, fallback)
					path_str = re.sub(pattern, real_path.replace("\\", "/"), norm_path, flags=re.IGNORECASE)
					break

		expanded = os.path.expandvars(path_str)
		expanded = os.path.expanduser(expanded)
		return Path(expanded)

	@staticmethod
	def contract(abs_path: str) -> str:
		if not abs_path:
			return ""

		abs_path = os.path.abspath(abs_path)

		env_vars: dict[str, str] = {}
		for key, value in os.environ.items():
			if len(value) > 3 and os.path.exists(value):
				env_vars[key] = os.path.abspath(value)

		sorted_vars = sorted(env_vars.items(), key=lambda item: len(item[1]), reverse=True)
		norm_abs_path = os.path.normcase(abs_path)

		for var_name, var_path in sorted_vars:
			norm_var_path = os.path.normcase(var_path)
			if norm_abs_path.startswith(norm_var_path):
				remaining = abs_path[len(var_path) :]
				if not remaining:
					return f"%{var_name}%" if platform.system() == "Windows" else f"${var_name}"
				if remaining.startswith(os.sep):
					clean_remaining = remaining.lstrip(os.sep)
					if platform.system() == "Windows":
						return os.path.join(f"%{var_name}%", clean_remaining)
					return os.path.join(f"${var_name}", clean_remaining)
		return abs_path

	@staticmethod
	def has_wildcard(path_str: str) -> bool:
		"""Check if a path string contains glob wildcard characters (* or ?)."""
		if not path_str:
			return False
		return "*" in path_str or "?" in path_str

	@staticmethod
	def expand_wildcards(path_str: str) -> list[Path]:
		"""Expand environment variables and resolve any glob patterns to existing filesystem paths."""
		if not path_str:
			return []
		if not PathUtils.has_wildcard(path_str):
			return [PathUtils.expand(path_str)]
		expanded_base = str(PathUtils.expand(path_str))
		try:
			matched = [Path(p) for p in glob.glob(expanded_base, recursive=True)]
			return matched
		except Exception:
			return []


def sanitize_location_key(key: str) -> str:
	"""Stable folder name inside backup ZIP archives."""
	s = re.sub(r"[^a-zA-Z0-9_-]+", "_", (key or "").strip())
	s = (s[:64] if len(s) > 64 else s) if s else "loc"
	return s or "loc"


def zip_sanitized_key(logical_key: str, plugin: object | None) -> str:
	"""ZIP root folder name for a logical save root (optional per-plugin aliases)."""

	p = _pr.as_game_plugin(plugin)
	aliases = p.zip_key_aliases if p is not None else None
	if isinstance(aliases, dict):
		raw = aliases.get(logical_key)
		if isinstance(raw, str) and raw.strip():
			return sanitize_location_key(raw.strip())
	return sanitize_location_key(logical_key)


def path_matches_file_patterns(rel_posix: str, patterns: list[str]) -> bool:
	if not patterns:
		return True
	name = Path(rel_posix).name
	for pat in patterns:
		if fnmatch.fnmatch(name, pat):
			return True
		if fnmatch.fnmatch(rel_posix.replace("\\", "/"), pat):
			return True
	return False


_SKIP_WALK_DIRS = frozenset(
	{
		".git",
		"__pycache__",
		"node_modules",
		".svn",
		".hg",
	}
)


def _relative_excluded(rel_posix: str, exclude_globs: list[str]) -> bool:
	for pat in exclude_globs:
		if fnmatch.fnmatch(rel_posix, pat) or fnmatch.fnmatch(Path(rel_posix).name, pat):
			return True
	return False


def collect_files_under(
	root: Path,
	patterns: list[str],
	*,
	exclude_globs: list[str] | None = None,
) -> list[Path]:
	"""All files under root matching glob-style patterns; optional glob excludes (e.g. ``**/cache/**``)."""
	out: list[Path] = []
	excl = list(exclude_globs) if exclude_globs else []
	try:
		root_r = root.resolve()
	except OSError:
		return out
	if not root_r.exists():
		return out
	for dirpath, dirnames, filenames in os.walk(root_r):
		dirnames[:] = [d for d in dirnames if d not in _SKIP_WALK_DIRS]
		for fn in filenames:
			full = Path(dirpath) / fn
			try:
				rel = full.relative_to(root_r).as_posix()
			except ValueError:
				continue
			if excl and _relative_excluded(rel, excl):
				continue
			if path_matches_file_patterns(rel, patterns):
				out.append(full)
	out.sort(key=lambda p: str(p))
	return out


def verify_save_locations_report(profile: GameProfile, plugin: object | None) -> dict[str, Any]:
	"""Structured status for UI: folders, file counts, optional registry hints."""
	patterns = profile.effective_file_patterns(plugin)
	locs = profile.effective_save_locations(plugin)
	pg = _pr.as_game_plugin(plugin)
	label_map: dict[str, str] = {}
	if pg is not None and getattr(pg, "save_sources", None):
		for s in pg.save_sources:
			if not isinstance(s, dict):
				continue
			eid = str(s.get("id") or "").strip() or "path_0"
			lbl = str(s.get("label") or s.get("name") or "").strip()
			if lbl and eid not in label_map:
				label_map[eid] = lbl

	location_rows: list[dict[str, Any]] = []
	for logical_key, contracted in locs:
		if PathUtils.has_wildcard(contracted):
			matching = PathUtils.expand_wildcards(contracted)
			if matching:
				for root in matching:
					exists = root.exists()
					nfiles = 0
					if exists:
						try:
							nfiles = len(collect_files_under(root.resolve(), patterns))
						except OSError:
							nfiles = 0
					location_rows.append(
						{
							"logical_key": logical_key,
							"label": label_map.get(logical_key, ""),
							"contracted_path": PathUtils.contract(str(root)),
							"expanded_path": str(root),
							"exists": exists,
							"file_count": nfiles,
							"has_data": nfiles > 0,
						}
					)
			else:
				location_rows.append(
					{
						"logical_key": logical_key,
						"label": label_map.get(logical_key, ""),
						"contracted_path": contracted,
						"expanded_path": str(PathUtils.expand(contracted)),
						"exists": False,
						"file_count": 0,
						"has_data": False,
					}
				)
		else:
			root = PathUtils.expand(contracted)
			exists = root.exists()
			nfiles = 0
			if exists:
				try:
					nfiles = len(collect_files_under(root.resolve(), patterns))
				except OSError:
					nfiles = 0
			location_rows.append(
				{
					"logical_key": logical_key,
					"label": label_map.get(logical_key, ""),
					"contracted_path": contracted,
					"expanded_path": str(root),
					"exists": exists,
					"file_count": nfiles,
					"has_data": nfiles > 0,
				}
			)

	reg_rows: list[dict[str, Any]] = []
	pg = _pr.as_game_plugin(plugin)
	rk_list = list(pg.registry_keys) if pg is not None and pg.registry_keys else []

	if rk_list and winreg is not None:
		for key_path, value_name in rk_list:
			ok = False
			val_disp = ""
			try:
				hkey_str, _, sub_key = key_path.partition("\\")
				hkey = _WINREG_HKEY_BY_NAME.get(hkey_str, winreg.HKEY_CURRENT_USER)
				with winreg.OpenKey(hkey, sub_key) as key:
					install_path, _ = winreg.QueryValueEx(key, value_name)
					ok = bool(install_path and Path(str(install_path)).exists())
					val_disp = str(install_path)[:200]
			except OSError:
				val_disp = "(not found)"
			except Exception as ex:
				val_disp = str(ex)[:120]
			reg_rows.append(
				{
					"key_path": key_path,
					"value_name": value_name,
					"present_and_valid": ok,
					"detail": val_disp,
				}
			)
	elif rk_list:
		for key_path, value_name in rk_list:
			reg_rows.append(
				{
					"key_path": key_path,
					"value_name": value_name,
					"present_and_valid": False,
					"detail": "registry checks require Windows",
				}
			)

	detected = False
	pg2 = _pr.as_game_plugin(plugin)
	if pg2 is not None:
		try:
			detected = bool(pg2.is_detected())
		except Exception:
			detected = False

	return {
		"locations": location_rows,
		"registry": reg_rows,
		"plugin_is_detected": detected,
	}


def _stored_path_field_from_profile_dict(raw_path: object) -> str:
	"""Normalize a ``save_path`` string loaded from JSON for manual profiles."""

	if not isinstance(raw_path, str):
		return ""
	raw = raw_path.strip()
	if not raw:
		return ""
	if "%" in raw or "$" in raw:
		idx = min([i for i in [raw.find("%"), raw.find("$")] if i != -1])
		raw = raw[idx:]
	if raw.startswith(("%", "$")):
		return raw
	return PathUtils.contract(raw)


def _plugin_inputs_dict_from_json(data: dict) -> dict[str, str]:
	"""Parse ``plugin_inputs`` from persisted profile JSON."""

	out: dict[str, str] = {}
	raw_pi = data.get("plugin_inputs")
	if not isinstance(raw_pi, dict):
		return out
	for k, v in raw_pi.items():
		ks = str(k).strip()
		if not ks:
			continue
		cv = _stored_path_field_from_profile_dict(v)
		if cv:
			out[ks] = cv
	return out


@dataclass
class GameProfile:
	"""Persisted profile.

	Plugin-backed rows (`plugin_id` set) store minimal fields on disk; display
	name, icons, and default save paths come from the plugin at runtime.
	Named user pins live in ``plugin_inputs`` (keys match ``prompt.input_key``
	and usually the ``directory`` entry ``id``); the profile editor path row maps
	via :meth:`GamePlugin.profile_primary_input_key` (see :mod:`BackupSeeker.plugins.base`).
	"""

	id: str = ""
	name: str = ""  # Manual profile title; for plugin-backed rows optional cache of plugin display name
	save_path: str = ""
	plugin_inputs: dict[str, str] = field(default_factory=dict)
	file_patterns: list[str] | None = None
	plugin_id: str = ""
	plugin_version: str = ""
	icon: str = ""  # Manual profiles only; plugin profiles use plugin assets
	poster: str = ""
	executable_path: str = ""

	def __post_init__(self) -> None:
		if self.file_patterns is None:
			self.file_patterns = ["*"]
		if self.plugin_inputs is None:
			self.plugin_inputs = {}
		if self.icon is None:
			self.icon = ""
		if self.poster is None:
			self.poster = ""
		if self.executable_path is None:
			self.executable_path = ""

	def editor_primary_path_display(self, plugin: object | None) -> str:
		"""Initial text for the profile editor path row."""

		if not self.plugin_id:
			return (self.save_path or "").strip()
		if plugin is None:
			return ""
		pk_fn = getattr(plugin, "profile_primary_input_key", None)
		key_raw = pk_fn() if callable(pk_fn) else None
		key = key_raw.strip() if isinstance(key_raw, str) else ""
		if key:
			return (self.plugin_inputs.get(key) or "").strip()
		return ""

	def apply_editor_primary_path(self, plugin: object | None, raw_path: str) -> None:
		"""Persist the editor path row (manual: ``save_path``; plugin: ``plugin_inputs``)."""

		clean = PathUtils.clean_input_path(raw_path or "")
		contracted = PathUtils.contract(clean) if clean else ""
		if not self.plugin_id:
			self.save_path = contracted
			return
		pk_fn = getattr(plugin, "profile_primary_input_key", None)
		key_raw = pk_fn() if callable(pk_fn) else None
		key = key_raw.strip() if isinstance(key_raw, str) else ""
		if key:
			if contracted:
				self.plugin_inputs[key] = contracted
			else:
				self.plugin_inputs.pop(key, None)

	def resolved_name(self, plugin: object | None) -> str:
		if self.plugin_id:
			pg = _pr.as_game_plugin(plugin)
			if pg is not None:
				gn = pg.game_name
				if isinstance(gn, str) and gn.strip():
					return gn.strip()
			fallback = (self.name or "").strip()
			if fallback:
				return fallback
			return (self.plugin_id or "").strip() or "Game"
		return (self.name or "").strip()

	def effective_save_locations(self, plugin: object | None) -> list[tuple[str, str]]:
		"""Return (logical_key, contracted_path) pairs for backup/restore.

		Plugin-backed profiles normally use roots from the plugin. Plugins may
		override via ``save_locations_for_profile(self)`` when optional pins in
		``plugin_inputs`` resolve concrete paths.
		"""
		if self.plugin_id and plugin is not None:
			pg = _pr.as_game_plugin(plugin)
			if pg is not None:
				fn = getattr(pg, "save_locations_for_profile", None)
				if callable(fn):
					try:
						resolved = fn(self)
					except Exception:
						resolved = None
					if isinstance(resolved, list) and resolved:
						return resolved
			pairs: list[tuple[str, str]] = []
			if pg is not None:
				seq = pg.save_locations
				if seq is not None and isinstance(seq, list):
					for item in seq:
						if isinstance(item, (tuple, list)) and len(item) >= 2:
							k, p = str(item[0]).strip(), str(item[1]).strip()
							if p:
								pairs.append((k or "loc", p))
			if pairs:
				return pairs
			if pg is not None:
				paths = pg.save_paths
				if isinstance(paths, list) and paths:
					return [(f"path_{i}", p) for i, p in enumerate(paths)]
			return []
		sp = (self.save_path or "").strip()
		return [("profile", sp)] if sp else []

	def effective_save_path(self, plugin: object | None) -> str:
		"""Short hint for hooks; UI should prefer ``verify_save_locations_report``."""
		locs = self.effective_save_locations(plugin)
		if self.plugin_id:
			n = len(locs)
			return f"{n} save root(s) - run Verify for status" if n else ""
		if not locs:
			return ""
		if len(locs) == 1:
			return locs[0][1]
		return "; ".join(f"{k}: {p}" for k, p in locs)

	def effective_file_patterns(self, plugin: object | None) -> list[str]:
		fp = self.file_patterns if self.file_patterns is not None else ["*"]
		if self.plugin_id and plugin is not None and fp == ["*"]:
			pg = _pr.as_game_plugin(plugin)
			got = pg.file_patterns if pg is not None else None
			if isinstance(got, list) and got:
				return list(got)
		return fp

	def find_candidate_executables(self, plugin: object | None = None) -> list[str]:
		"""Scan for candidate executable paths on the machine."""
		candidates: list[str] = []
		seen: set[str] = set()

		def _add(path_str: str) -> None:
			if not path_str:
				return
			try:
				expanded = PathUtils.expand(path_str)
				if expanded.is_file() and expanded.suffix.lower() == ".exe":
					resolved = str(expanded.resolve())
					if resolved not in seen:
						seen.add(resolved)
						candidates.append(resolved)
				elif expanded.is_dir():
					# Scan shallow for .exe
					try:
						for f in expanded.glob("*.exe"):
							if f.is_file():
								res = str(f.resolve())
								if res not in seen:
									seen.add(res)
									candidates.append(res)
					except OSError:
						pass
			except Exception:
				pass

		# 1. Configured executable
		if self.executable_path:
			_add(self.executable_path)

		# 2. Detected install directory from plugin (e.g. Unity Player.log or registry probe)
		if plugin is not None:
			pg = _pr.as_game_plugin(plugin)
			if pg is not None and hasattr(pg, "get_detected_install_path"):
				try:
					inst = pg.get_detected_install_path()
					if inst is not None:
						_add(str(inst))
				except Exception:
					pass

		# 3. Registry paths from plugin
		if plugin is not None:
			pg = _pr.as_game_plugin(plugin)
			if pg is not None and pg.registry_keys and winreg is not None:
				for key_path, value_name in pg.registry_keys:
					try:
						hkey_str, _, sub_key = key_path.partition("\\")
						hkey = _WINREG_HKEY_BY_NAME.get(hkey_str, winreg.HKEY_CURRENT_USER)
						with winreg.OpenKey(hkey, sub_key) as key:
							val, _ = winreg.QueryValueEx(key, value_name)
							if isinstance(val, str) and val.strip():
								_add(val.strip())
					except Exception:
						pass

		# 4. Check save locations / pin parent directories for executables
		for _, contracted in self.effective_save_locations(plugin):
			try:
				p = PathUtils.expand(contracted)
				if p.exists():
					curr = p if p.is_dir() else p.parent
					# Check up to 3 parent levels
					for _ in range(3):
						_add(str(curr))
						if curr.parent == curr:
							break
						curr = curr.parent
			except Exception:
				pass

		def _candidate_rank(p_str: str) -> int:
			name = Path(p_str).name.lower()
			for bad in ("unins", "uninstall", "crashhandler", "crashreport", "helper", "setup", "update"):
				if bad in name:
					return 1
			return 0

		candidates.sort(key=_candidate_rank)
		return candidates

	def launch_executable(self, exe_path: str | None = None) -> bool:
		"""Launch the game executable."""
		target = exe_path or self.executable_path
		if not target:
			return False
		try:
			expanded = PathUtils.expand(target)
			if not expanded.exists() or not expanded.is_file():
				return False
			workdir = str(expanded.parent)
			subprocess.Popen([str(expanded)], cwd=workdir, shell=False)
			return True
		except Exception:
			logging.exception("Failed to launch game executable: %s", target)
			return False

	def as_operation_dict(self, plugin: object | None) -> dict:
		pv = (self.plugin_version or "").strip()
		if not pv and plugin is not None:
			pg = _pr.as_game_plugin(plugin)
			v = pg.version if pg is not None else ""
			if isinstance(v, str):
				pv = v.strip()
		return {
			"id": self.id,
			"name": self.resolved_name(plugin),
			"save_path": self.effective_save_path(plugin),
			"save_locations": self.effective_save_locations(plugin),
			"file_patterns": self.effective_file_patterns(plugin),
			"plugin_id": self.plugin_id,
			"plugin_version": pv,
		}

	def to_dict(self) -> dict[str, Any]:
		common: dict[str, Any] = {
			"id": self.id,
		}
		if self.executable_path:
			common["executable_path"] = self.executable_path
		if self.plugin_id:
			out = {**common, "plugin_id": self.plugin_id}
			if (self.plugin_version or "").strip():
				out["plugin_version"] = self.plugin_version
			if (self.name or "").strip():
				out["name"] = self.name.strip()
			pi = self.plugin_inputs or {}
			if pi:
				out["plugin_inputs"] = dict(pi)
			fps = self.file_patterns if self.file_patterns is not None else ["*"]
			if fps != ["*"]:
				out["file_patterns"] = fps
			return out
		out = {
			**common,
			"name": self.name,
			"save_path": self.save_path,
			"icon": self.icon or "",
			"poster": self.poster or "",
		}
		fps = self.file_patterns if self.file_patterns is not None else ["*"]
		if fps != ["*"]:
			out["file_patterns"] = fps
		return out

	@classmethod
	def from_dict(cls, data: dict) -> GameProfile:
		plugin_id_early = (data.get("plugin_id") or "").strip()
		if plugin_id_early:
			save_path = ""
			plugin_inputs = _plugin_inputs_dict_from_json(data)
		else:
			save_path = _stored_path_field_from_profile_dict(data.get("save_path", ""))
			plugin_inputs = {}

		icon = data.get("icon", "") or ""
		poster = data.get("poster", "") or ""
		exe_path = (data.get("executable_path") or "").strip()

		fp = data.get("file_patterns")
		if not isinstance(fp, list) or not fp:
			fp = ["*"]

		return cls(
			id=data.get("id", ""),
			name=data.get("name", ""),
			save_path=save_path if isinstance(save_path, str) else "",
			plugin_inputs=plugin_inputs,
			file_patterns=fp,
			plugin_id=plugin_id_early,
			plugin_version=data.get("plugin_version", ""),
			icon=icon,
			poster=poster,
			executable_path=exe_path,
		)



# GameProfile columns stored in the games table (superset of all to_dict() keys).
_GAMES_TABLE_COLUMNS: tuple[str, ...] = (
	"id", "name", "save_path", "plugin_inputs", "file_patterns",
	"plugin_id", "plugin_version", "icon", "poster", "executable_path",
)


class ConfigManager:
	def __init__(self, app_dir: Path | None = None) -> None:
		self.app_dir = app_dir or Path(os.path.dirname(os.path.abspath(__file__)))

		# ── two separate files ───────────────────────────────────────────────
		# gsm_settings.pdb  –  scalar / structured settings (PyroDB, auto_dump)
		# gsm_games.pdb     –  one row per GameProfile    (PyroTable, WAL)
		self._settings_pdb_path = self.app_dir / "gsm_settings.pdb"
		self._games_pdb_path    = self.app_dir / "gsm_games.pdb"

		# View-only JSON export for human inspection
		self.config_view_json_path = self.app_dir / "gsm_config.json"

		# Persistent handles — open once, live for the lifetime of ConfigManager
		self._settings: PyroDB  = PyroDB(str(self._settings_pdb_path), auto_dump=True)
		self._games_tbl: PyroTable = PyroTable(
			str(self._games_pdb_path),
			auto_dump=True,
			use_wal=True,
		)
		# Ensure columns + unique index on "id" exist (idempotent across restarts).
		self._games_tbl.add_column(*_GAMES_TABLE_COLUMNS, exist_ok=True, AD=False)
		if "id" not in self._games_tbl.indexed_columns:
			self._games_tbl.index_column("id", mode="unique", AD=True)

		# Backup location settings
		# backup_location_mode: "cwd" | "fixed"
		# backup_fixed_path: user-chosen absolute path when mode == "fixed"
		self.backup_location_mode: str = "cwd"
		self.backup_fixed_path: str = ""
		self.backup_root = Path.cwd() / "backups"

		self.games: dict[str, GameProfile] = {}
		self.theme: str = "system"
		self.window_geometry: str | None = None
		self.table_widths: list[int] = []
		self.config_format_version: int = CONFIG_FORMAT_VERSION
		# List vs cards view (per surface), values: "list" | "cards"
		self.ui_view_dashboard_profiles: str = "list"
		self.ui_view_profiles_management: str = "list"
		self.ui_view_backups_management: str = "list"
		self.ui_view_restore_dialog: str = "list"
		self.developer_mode: bool = False

		self.backup_root.mkdir(parents=True, exist_ok=True)
		self.load_config()
		# Re-evaluate backup root after loading config settings.
		self.update_backup_root()
		self.backup_root.mkdir(parents=True, exist_ok=True)

	@property
	def config_path(self) -> Path:
		"""Property for backward compatibility pointing to the viewable JSON export."""
		return self.config_view_json_path

	def update_backup_root(self) -> None:
		"""Update backup_root based on current mode/path settings."""
		if self.backup_location_mode == "fixed" and self.backup_fixed_path:
			p = PathUtils.expand(self.backup_fixed_path)
			self.backup_root = p
		else:
			self.backup_root = Path.cwd() / "backups"

	def set_backup_mode_cwd(self) -> None:
		self.backup_location_mode = "cwd"
		self.backup_fixed_path = ""
		self.update_backup_root()
		self.backup_root.mkdir(parents=True, exist_ok=True)
		self.save_config()

	def set_backup_mode_fixed(self, fixed_path: str) -> None:
		self.backup_location_mode = "fixed"
		self.backup_fixed_path = fixed_path
		self.update_backup_root()
		self.backup_root.mkdir(parents=True, exist_ok=True)
		self.save_config()


	def add_game_from_plugin(self, plugin_data: dict) -> str:
		"""Add a game profile originating from a plugin detection result."""
		pid = plugin_data.get("plugin_id") or plugin_data.get("id", "")
		if not pid:
			raise ValueError("plugin_data must include plugin_id")
		profile = GameProfile(
			id=f"plugin_{pid}_{datetime.now().strftime('%Y%m%d%H%M%S')}",
			name="",
			save_path="",
			plugin_id=pid,
			plugin_version=str(plugin_data.get("plugin_version", "") or ""),
			icon="",
			poster="",
		)
		self.games[profile.id] = profile
		self.save_config()
		return profile.id

	def sync_plugin_versions_from(self, plugin_manager: object | None) -> None:
		"""Align stored plugin_version and display name cache with loaded plugins."""
		if plugin_manager is None:
			return
		from .plugin_manager import PluginManager

		if not isinstance(plugin_manager, PluginManager):
			return
		for prof in self.games.values():
			if not prof.plugin_id:
				continue
			plug = plugin_manager.get_plugin_for_profile(prof.plugin_id)
			if plug is None:
				continue
			ver = plug.version
			if isinstance(ver, str) and ver.strip():
				prof.plugin_version = ver.strip()
			gn = plug.game_name
			if isinstance(gn, str) and gn.strip():
				prof.name = gn.strip()

	def load_config(self) -> None:
		# ── load settings ────────────────────────────────────────────────────
		settings = dict(self._settings.items())

		self.theme = settings.get("theme", "system")
		wg = settings.get("window_geometry")
		self.window_geometry = wg if isinstance(wg, str) and wg else None
		self.table_widths = settings.get("table_widths", [])
		self.backup_location_mode = settings.get("backup_location_mode", self.backup_location_mode)
		self.backup_fixed_path = settings.get("backup_fixed_path", self.backup_fixed_path)
		cfv = settings.get("config_format_version", 1)
		self.config_format_version = int(cfv) if isinstance(cfv, int) else 1
		self.developer_mode = bool(settings.get("developer_mode", False))

		uv = settings.get("ui_views")
		if isinstance(uv, dict):
			self.ui_view_dashboard_profiles = _normalize_ui_view_value(
				uv.get("dashboard_profiles"), self.ui_view_dashboard_profiles
			)
			self.ui_view_profiles_management = _normalize_ui_view_value(
				uv.get("profiles_management"), self.ui_view_profiles_management
			)
			self.ui_view_backups_management = _normalize_ui_view_value(
				uv.get("backups_management"), self.ui_view_backups_management
			)
			self.ui_view_restore_dialog = _normalize_ui_view_value(
				uv.get("restore_dialog"), self.ui_view_restore_dialog
			)

		# ── load games ───────────────────────────────────────────────────────
		self.games.clear()
		for row in self._games_tbl.rows():
			try:
				profile = GameProfile.from_dict(row)
				self.games[profile.id] = profile
			except Exception:
				pass

		# ── format migration ─────────────────────────────────────────────────
		if self.config_format_version != CONFIG_FORMAT_VERSION:
			for prof in self.games.values():
				if prof.plugin_id:
					prof.save_path = ""
					prof.plugin_inputs = {}
			self.config_format_version = CONFIG_FORMAT_VERSION
			self.save_config()

	def save_config(self) -> None:
		# ── persist settings ─────────────────────────────────────────────────
		settings = {
			"theme": self.theme,
			"window_geometry": self.window_geometry,
			"table_widths": self.table_widths,
			"backup_location_mode": self.backup_location_mode,
			"backup_fixed_path": self.backup_fixed_path,
			"config_format_version": CONFIG_FORMAT_VERSION,
			"developer_mode": self.developer_mode,
			"last_updated": datetime.now().isoformat(),
			"ui_views": {
				"dashboard_profiles": self.ui_view_dashboard_profiles,
				"profiles_management": self.ui_view_profiles_management,
				"backups_management": self.ui_view_backups_management,
				"restore_dialog": self.ui_view_restore_dialog,
			},
		}
		for k, v in settings.items():
			self._settings[k] = v  # auto_dump=True — each write is durable

		# ── persist games (WAL-backed PyroTable) ─────────────────────────────
		# Ensure all columns exist (idempotent).
		self._games_tbl.add_column(*_GAMES_TABLE_COLUMNS, exist_ok=True, AD=False)

		# Build a lookup of existing row objects keyed by profile id.
		existing: dict[str, Any] = {}
		for row_obj in self._games_tbl.rows_obj():
			rid = row_obj.get("id")
			if rid:
				existing[rid] = row_obj

		# Update / insert each in-memory profile.
		want_ids: set[str] = set()
		for prof in self.games.values():
			want_ids.add(prof.id)
			row = {col: prof.to_dict().get(col) for col in _GAMES_TABLE_COLUMNS}
			row_obj = existing.get(prof.id)
			if row_obj is None:
				# New profile — append a row.
				self._games_tbl.add_row(row, AD=True)
			else:
				# Existing profile — bulk-update changed cells.
				changed = {col: row[col] for col in _GAMES_TABLE_COLUMNS if row_obj.get(col) != row[col]}
				if changed:
					row_obj.update(changed, ignore_extra=True, AD=True)

		# Delete rows whose profile no longer exists in self.games.
		for prof_id, row_obj in list(existing.items()):
			if prof_id not in want_ids:
				row_obj.del_row(AD=True)

		# ── view-only JSON export ─────────────────────────────────────────────
		try:
			combined = dict(settings)
			combined["games"] = [p.to_dict() for p in self.games.values()]
			tmp_path = self.config_view_json_path.with_suffix(".tmp")
			with open(tmp_path, "w", encoding="utf-8") as f:
				json.dump(combined, f, indent=2)
			try:
				tmp_path.replace(self.config_view_json_path)
			except PermissionError:
				import shutil
				shutil.copyfile(str(tmp_path), str(self.config_view_json_path))
				try:
					tmp_path.unlink(missing_ok=True)
				except OSError:
					pass
		except Exception:
			pass

	def get_game_backup_dir(self, folder_component: str) -> Path:
		"""Per-game folder under :attr:`backup_root` (``folder_component`` is sanitized).

		Does not create the directory; callers that write backups must mkdir.
		"""

		safe = sanitize_backup_filename_component(folder_component)
		return self.backup_root / safe

	def get_safety_backup_dir(self, folder_component: str) -> Path:
		"""``Safety`` subfolder for pre-restore ZIPs (``folder_component`` is sanitized).

		Does not create the directory; callers that write backups must mkdir.
		"""

		safe = sanitize_backup_filename_component(folder_component)
		return self.backup_root / safe / "Safety"

	def backup_dir_for_profile(self, profile: GameProfile, plugin: object | None) -> Path:
		"""Same directory ``run_backup`` writes into for this profile + plugin resolution."""

		return self.get_game_backup_dir(profile.resolved_name(plugin))

	def safety_backup_dir_for_profile(self, profile: GameProfile, plugin: object | None) -> Path:
		"""Safety ZIP folder paired with :meth:`backup_dir_for_profile`."""

		return self.get_safety_backup_dir(profile.resolved_name(plugin))


def clear_before_restore(plugin: object | None) -> bool:
	"""Delete each save root before unpacking (`run_restore`). Manual profiles default to True."""

	return _pr.clear_folder_on_restore(plugin)


def restore_confirmation_details(
	profile: GameProfile,
	plugin: object | None,
	config: ConfigManager,
) -> dict[str, Any]:
	"""Facts for UI copy: wipe vs merge, and whether safety ZIPs are written per root."""

	label = profile.resolved_name(plugin)
	clear_first = clear_before_restore(plugin)
	locs = profile.effective_save_locations(plugin)
	safety_folder = config.safety_backup_dir_for_profile(profile, plugin)
	roots: list[dict[str, Any]] = []
	for logical_key, contracted in locs:
		dest = PathUtils.expand(contracted)
		has_files = False
		if dest.exists():
			has_files = any(dest.iterdir())
		roots.append(
			{
				"logical_key": logical_key,
				"expanded_path": str(dest),
				"has_existing_files": has_files,
				"safety_zip_first": has_files,
			}
		)

	return {
		"game_label": label,
		"clear_before_unpack": clear_first,
		"safety_folder_display": str(safety_folder),
		"roots": roots,
		"any_safety_zip": any(r["safety_zip_first"] for r in roots),
		"policy_from_plugin": bool(plugin is not None and (profile.plugin_id or "").strip()),
	}


def _gather_archive_rows(
	profile: GameProfile,
	plugin: object | None,
	*,
	allow_empty_mechanical_fallback: bool,
) -> tuple[list[tuple[str, Path, Path]], list[str], list[str]]:
	"""Try ``mechanical_collect_archive_rows``, else walk each configured root."""

	patterns = profile.effective_file_patterns(plugin)
	locs = profile.effective_save_locations(plugin)
	if not locs:
		return [], [], []

	exclude_globs: list[str] = []
	if plugin is not None:
		raw_ex = _pr.backup_exclude_globs(plugin)
		if raw_ex:
			exclude_globs = [str(x) for x in raw_ex]

	mechanical: list[tuple[str, Path, Path]] | None = None
	if plugin is not None:
		try:
			raw = _pr.mechanical_collect_archive_rows(
				plugin,
				profile.as_operation_dict(plugin),
				patterns=patterns,
				exclude_globs=exclude_globs,
			)
			if isinstance(raw, list):
				mechanical = cast(list[tuple[str, Path, Path]], raw)
		except _pr.PluginHookError:
			raise
		except Exception:
			logging.exception(
				"mechanical_collect_archive_rows failed for %r",
				_pr.plugin_log_id(plugin),
			)

	if mechanical:
		archive_rows = mechanical
		hints = []
		root_diagnostics = []
	else:
		if mechanical is not None and not allow_empty_mechanical_fallback:
			raise RuntimeError("mechanical_collect_archive_rows returned no files.")

		archive_rows = []
		hints = []
		root_diagnostics = []
		seen_roots: set[tuple[str, Path]] = set()
		for logical_key, contracted in locs:
			key = zip_sanitized_key(logical_key, plugin)
			roots = PathUtils.expand_wildcards(contracted) if PathUtils.has_wildcard(contracted) else [PathUtils.expand(contracted)]
			if not roots:
				root_diagnostics.append(
					f"{logical_key}: folder does not exist ({contracted})"
				)
				continue
			for root in roots:
				hints.append(f"{logical_key}->{contracted}")

				if not root.exists():
					root_diagnostics.append(
						f"{logical_key}: folder does not exist ({contracted})"
					)
					continue
				try:
					root_res = root.resolve()
				except Exception:
					root_res = root

				if (key, root_res) in seen_roots:
					continue
				seen_roots.add((key, root_res))

				try:
					files = collect_files_under(root, patterns, exclude_globs=exclude_globs)
				except OSError:
					continue
				for fpath in files:
					try:
						rel = fpath.relative_to(root_res)
					except ValueError:
						continue
					archive_rows.append((key, fpath, rel))

				if not files:
					pat_hint = ", ".join(patterns) if patterns else "*"
					root_diagnostics.append(
						f"{logical_key}: folder exists but no files matched patterns [{pat_hint}] ({contracted})"
					)

	# Deduplicate archive_rows based on target arcname inside the ZIP archive.
	# Keep the one with the latest modification time if duplicate names exist.
	seen_arcnames: dict[str, tuple[tuple[str, Path, Path], float]] = {}
	for row in archive_rows:
		key, fpath, rel = row
		arcname = f"{key}/{rel.as_posix()}"
		try:
			mtime = fpath.stat().st_mtime
		except Exception:
			mtime = 0.0

		if arcname in seen_arcnames:
			_, existing_mtime = seen_arcnames[arcname]
			if mtime > existing_mtime:
				seen_arcnames[arcname] = (row, mtime)
		else:
			seen_arcnames[arcname] = (row, mtime)

	deduped_rows = [val[0] for val in seen_arcnames.values()]
	return deduped_rows, hints, root_diagnostics


def _plugin_snapshot_and_registry(plugin: object | None) -> tuple[dict[str, Any], dict[str, Any] | None]:
	snapshot = _pr.call_to_snapshot_dict(plugin)
	if plugin is None:
		return snapshot, None
	pairs = _pr.registry_export_pairs(plugin)
	if not pairs:
		return snapshot, None
	reg = export_registry_entries(pairs)
	return (snapshot, reg) if isinstance(reg, dict) and reg.get("entries") else (snapshot, None)


def _finalize_bundle_body(plugin: object | None, body: dict[str, Any]) -> dict[str, Any]:
	if plugin is None:
		return body
	try:
		out = _pr.mechanical_finalize_bundle(plugin, body)
		return cast(dict[str, Any], out) if isinstance(out, dict) else body
	except _pr.PluginHookError:
		raise
	except Exception:
		logging.exception("mechanical_finalize_bundle failed for %r", _pr.plugin_log_id(plugin))
		return body


def run_backup(
	profile: GameProfile,
	config: ConfigManager,
	plugin: object | None = None,
	*,
	relaxed: bool = False,
	dest_zip: Path | None = None,
	bundle_app_extra: dict[str, Any] | None = None,
) -> Path | None:
	"""Backup all configured save roots into one ZIP (bundle.json format 1 + README + portable restore_cli).

	:param relaxed: If True, use the same collection rules but do not raise when nothing is found
		(missing roots / empty mechanical result falls back to walking; still no rows → return ``None``).
	:param dest_zip: Output path; default is under :meth:`ConfigManager.backup_dir_for_profile`.
	:param bundle_app_extra: Merged into the bundle ``app`` section (e.g. safety checkpoint metadata).
	"""

	from .archive.bundle import build_bundle
	from .archive.packaging import (
		build_archive_readme,
		build_restore_cli_script,
		embedded_plugin_arc_path,
		read_portable_embed_sources,
		resolve_plugin_source_for_embed,
	)

	label = profile.resolved_name(plugin)
	locs = profile.effective_save_locations(plugin)
	if not locs:
		if relaxed:
			return None
		raise FileNotFoundError("No save locations configured for this profile.")

	bmf = _archive_ns.constants.BUNDLE_FORMAT_VERSION
	timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
	base_name = sanitize_backup_filename_component(label)
	if dest_zip is None:
		dest_zip = config.backup_dir_for_profile(profile, plugin) / f"{base_name}_{timestamp}_bsmf{bmf}.zip"
	compression = zipfile.ZIP_DEFLATED

	archive_rows, hints, root_diagnostics = _gather_archive_rows(
		profile, plugin, allow_empty_mechanical_fallback=relaxed
	)

	if not archive_rows:
		if relaxed:
			return None
		detail = (
			"; ".join(root_diagnostics)
			if root_diagnostics
			else f"Configured: {' | '.join(hints)}"
		)
		raise RuntimeError(
			"No save files found in any configured location. "
			f"{detail}"
		)

	key_to_logical: dict[str, str] = {zip_sanitized_key(k, plugin): k for k, _ in locs}
	manifest_keys_sorted = sorted({str(k) for k, _, _ in archive_rows})
	logical_keys_map = {sk: key_to_logical.get(sk, sk) for sk in manifest_keys_sorted}
	roots = _manifest_roots_from_profile(
		profile,
		plugin,
		manifest_keys=set(manifest_keys_sorted),
		key_to_logical=key_to_logical,
		archive_rows=archive_rows,
	)

	created_at = datetime.now().isoformat(timespec="seconds")
	snapshot, registry_export = _plugin_snapshot_and_registry(plugin)

	app_extra: dict[str, Any] = {"generator": "run_backup"}
	if bundle_app_extra:
		app_extra.update(bundle_app_extra)

	bundle_body = _finalize_bundle_body(
		plugin,
		build_bundle(
			created_at=created_at,
			profile_id=(profile.id or "").strip(),
			display_name=profile.resolved_name(plugin),
			plugin_id=(profile.plugin_id or "").strip(),
			plugin_version=str(profile.as_operation_dict(plugin).get("plugin_version") or ""),
			file_patterns=list(profile.effective_file_patterns(plugin)),
			manifest_keys=list(manifest_keys_sorted),
			logical_keys_map=logical_keys_map,
			roots=roots,
			plugin_snapshot=snapshot,
			registry_export=registry_export,
			app_extra=app_extra,
		),
	)

	extra_lines: list[str] = []
	if plugin is not None:
		extra_lines = _pr.extra_readme_lines(plugin)

	readme_text = build_archive_readme(bundle_body, extra_lines=extra_lines or None)

	embed_arcname: str | None = None
	embed_py_source: str | None = None
	if plugin is not None:
		psrc = resolve_plugin_source_for_embed(plugin)
		if psrc is not None:
			try:
				embed_py_source = psrc.read_text(encoding="utf-8")
				embed_arcname = embedded_plugin_arc_path(_pr.embed_arc_basename(plugin))
			except OSError:
				logging.exception("Could not read plugin source for embed: %s", psrc)

	cli_src = build_restore_cli_script(
		embedded_plugin_arcname=embed_arcname,
		has_registry_export=bool(registry_export),
	)

	pc_text, pl_text = read_portable_embed_sources()

	dest_zip = Path(dest_zip)
	dest_zip.parent.mkdir(parents=True, exist_ok=True)

	with zipfile.ZipFile(dest_zip, "w", compression) as zf:
		zf.writestr(BACKUP_BUNDLE_PATH, json.dumps(bundle_body, indent=2))
		zf.writestr(ZIP_README_PATH, readme_text)
		zf.writestr(RESTORE_CLI_PATH, cli_src)
		zf.writestr(PORTABLE_CONTRACT_EMBED_PATH, pc_text)
		zf.writestr(PORTABLE_LOADER_EMBED_PATH, pl_text)
		if embed_arcname and embed_py_source is not None:
			zf.writestr(embed_arcname, embed_py_source)
		for key, full_path, rel in archive_rows:
			arcname = f"{key}/{rel.as_posix()}"
			zf.write(full_path, arcname)

	return dest_zip


def _unique_expand_roots(locs: list[tuple[str, str]]) -> list[Path]:
	seen: set[str] = set()
	out: list[Path] = []
	for _, contracted in locs:
		try:
			roots = PathUtils.expand_wildcards(contracted) if PathUtils.has_wildcard(contracted) else [PathUtils.expand(contracted)]
		except Exception:
			continue
		for p in roots:
			try:
				p_res = p.resolve()
			except Exception:
				p_res = p
			key = str(p_res)
			if key not in seen:
				seen.add(key)
				out.append(p_res)
	return out


def _compute_wrapper_dir_transform(
	dest_root: Path,
	archive_rel_paths: list[str],
) -> tuple[str | None, str | None]:
	"""Detect account/profile wrapper folder differences between archive and ``dest_root``.

	Returns ``(strip_prefix, add_prefix)`` without relying on platform-specific ID formats:
	- Flat archive -> wrapped dest (e.g. ``Slots/...`` -> ``<AccountID>/Slots/...``): ``(None, dest_wrapper)``
	- Wrapped archive -> differently wrapped dest (e.g. ``<ID1>/Slots/...`` -> ``<ID2>/Slots/...``): ``(arch_wrapper, dest_wrapper)``
	- Wrapped archive -> flat dest (e.g. ``<ID1>/Slots/...`` -> ``Slots/...``): ``(arch_wrapper, None)``
	"""
	if not archive_rel_paths or not dest_root.exists() or not dest_root.is_dir():
		return (None, None)

	try:
		dest_children = list(dest_root.iterdir())
	except OSError:
		return (None, None)
	if not dest_children:
		return (None, None)

	dest_names = {c.name for c in dest_children}
	dest_dirs = [c for c in dest_children if c.is_dir()]

	arch_top_names = {p.split("/", 1)[0] for p in archive_rel_paths}

	# If dest_root already shares any top-level entry with the archive, layouts already align.
	if dest_names & arch_top_names:
		return (None, None)

	def _dir_entries(d: Path) -> set[str]:
		try:
			return {c.name for c in d.iterdir()}
		except OSError:
			return set()

	def _find_matching_subdir(expected_inner_names: set[str]) -> str | None:
		matched: list[tuple[float, str]] = []
		for d in dest_dirs:
			if _dir_entries(d) & expected_inner_names:
				try:
					mtime = d.stat().st_mtime
				except OSError:
					mtime = 0.0
				matched.append((mtime, d.name))
		if matched:
			matched.sort(key=lambda x: x[0], reverse=True)
			return matched[0][1]
		return None

	# 1. Flat archive -> wrapped dest (e.g. dest/<AccountID>/ contains Slots/)
	dest_wrapper = _find_matching_subdir(arch_top_names)
	if dest_wrapper is not None:
		return (None, dest_wrapper)

	# 2. Wrapped archive (all paths share a single top-level directory, e.g. <ID1>/Slots/...)
	all_have_subpath = all("/" in p for p in archive_rel_paths)
	arch_wrapper: str | None = None
	if all_have_subpath and len(arch_top_names) == 1:
		arch_wrapper = next(iter(arch_top_names))
		arch_inner_names = {p.split("/", 2)[1] for p in archive_rel_paths}

		# 2a. Wrapped archive -> flat dest (dest directly contains inner entries like Slots/)
		if dest_names & arch_inner_names:
			return (arch_wrapper, None)

		# 2b. Wrapped archive -> differently wrapped dest
		dest_wrapper = _find_matching_subdir(arch_inner_names)
		if dest_wrapper is not None and dest_wrapper != arch_wrapper:
			return (arch_wrapper, dest_wrapper)

	# 3. Single empty directory fallback (e.g. game was just launched and created empty <AccountID>/)
	if len(dest_children) == 1 and len(dest_dirs) == 1 and not _dir_entries(dest_dirs[0]):
		empty_dir = dest_dirs[0].name
		if arch_wrapper is not None and empty_dir != arch_wrapper:
			return (arch_wrapper, empty_dir)
		return (None, empty_dir)

	return (None, None)


def _expand_candidate_roots(contracted: str) -> list[Path]:
	try:
		if PathUtils.has_wildcard(contracted):
			return PathUtils.expand_wildcards(contracted)
		return [PathUtils.expand(contracted)]
	except Exception:
		return []


def _pick_existing_dir(contracted_paths: list[str]) -> Path | None:
	"""Return the best existing directory from candidate paths, preferring non-empty ones."""
	existing: list[Path] = []
	seen: set[str] = set()
	for contracted in contracted_paths:
		for p in _expand_candidate_roots(contracted):
			try:
				p_res = p.resolve()
			except Exception:
				p_res = p
			key = str(p_res)
			if key in seen:
				continue
			seen.add(key)
			if p_res.exists() and p_res.is_dir():
				existing.append(p_res)
	if not existing:
		return None
	for p in existing:
		try:
			if any(p.iterdir()):
				return p
		except OSError:
			continue
	return existing[0]


def run_restore(
	profile: GameProfile,
	config: ConfigManager,
	backup_file: Path,
	plugin: object | None = None,
	*,
	clear_first: bool | None = None,
	restore_registry: bool | None = None,
) -> None:
	"""Restore save files from a bundle archive (``bundle.json`` format 1 only)."""

	from .registry_win import import_registry_entries

	if clear_first is None:
		clear_first = clear_before_restore(plugin)

	meta = read_archive_metadata(backup_file)
	if meta is None:
		raise RuntimeError(
			f"This backup archive is missing a valid bundle ({BACKUP_BUNDLE_PATH}, format {_archive_ns.constants.BUNDLE_FORMAT_VERSION})."
		)

	raw = meta.raw
	locs = profile.effective_save_locations(plugin)
	if not locs and isinstance(raw, dict):
		roots_meta = raw.get("roots")
		if isinstance(roots_meta, list):
			locs = [
				(str(r.get("logical_key") or r.get("sanitized_key") or "loc"), str(r.get("contracted_save_path")))
				for r in roots_meta
				if isinstance(r, dict) and r.get("contracted_save_path")
			]

	if not locs:
		raise FileNotFoundError("No save locations configured for this profile.")
	gm = raw.get("game")
	if isinstance(gm, dict) and isinstance(gm.get("plugin_id"), str):
		arch_pid = gm["plugin_id"].strip()
		if arch_pid and (profile.plugin_id or "").strip() and arch_pid != (profile.plugin_id or "").strip():
			logging.warning(
				"Restore: archive plugin_id %r differs from profile %r - using current profile paths",
				arch_pid,
				(profile.plugin_id or "").strip(),
			)

	candidates_by_sk: dict[str, list[str]] = {}
	all_contracted: list[str] = []
	for logical_key, contracted in locs:
		sk_key = zip_sanitized_key(logical_key, plugin)
		candidates_by_sk.setdefault(sk_key, []).append(contracted)
		all_contracted.append(contracted)

	# Fallback from bundle manifest roots if some key isn't in current profile
	for r in raw.get("roots", []):
		if isinstance(r, dict):
			sk_entry = r.get("sanitized_key")
			cp_entry = r.get("contracted_save_path")
			if sk_entry and cp_entry and sk_entry not in candidates_by_sk:
				candidates_by_sk.setdefault(sk_entry, []).append(cp_entry)

	# Inspect archive keys and relative paths before modifying anything on disk
	archive_keys: list[str] = []
	seen_archive_keys: set[str] = set()
	archive_rels_by_sk: dict[str, list[str]] = {}
	with zipfile.ZipFile(backup_file, "r") as zf:
		for info in zf.infolist():
			name = info.filename
			if not name or name.endswith("/"):
				continue
			n = name.replace("\\", "/")
			if n.startswith("_backupseeker/"):
				continue
			parts = n.split("/", 1)
			if len(parts) < 2:
				continue
			sk, rest = parts[0], parts[1]
			if not is_safe_zip_member_rest(rest):
				continue
			if sk not in seen_archive_keys:
				seen_archive_keys.add(sk)
				archive_keys.append(sk)
			archive_rels_by_sk.setdefault(sk, []).append(rest)

	# Cross-repacker migration candidates must NOT include keys already present in the archive,
	# because keys present in the same archive are distinct components (e.g. saves vs achievements).
	migration_candidates: list[str] = [
		contracted
		for logical_key, contracted in locs
		if zip_sanitized_key(logical_key, plugin) not in seen_archive_keys
	]

	is_manual_single_root = (
		not (profile.plugin_id or "").strip()
		and len(locs) == 1
		and not PathUtils.has_wildcard(locs[0][1])
	)

	# Resolve each archive key to an existing destination directory on disk.
	# Never create folders for every possible repacker/candidate path.
	resolved_dest_by_sk: dict[str, Path] = {}
	steam_id_transform_by_sk: dict[str, tuple[str | None, str | None]] = {}
	for sk in archive_keys:
		dest = _pick_existing_dir(candidates_by_sk.get(sk, []))
		if dest is None:
			# Cross-repacker migration: target whichever save folder actually exists for this game.
			dest = _pick_existing_dir(migration_candidates)
		if dest is None:
			if is_manual_single_root:
				dest = PathUtils.expand(locs[0][1])
			else:
				game_label = profile.resolved_name(plugin)
				raise FileNotFoundError(
					f"No existing save data folder was found for {game_label}. "
					"Please launch the game and create a save (or reach the first auto-save) "
					"so its save folder is generated, then try restoring again."
				)
		resolved_dest_by_sk[sk] = dest
		steam_id_transform_by_sk[sk] = _compute_wrapper_dir_transform(
			dest,
			archive_rels_by_sk.get(sk, []),
		)

	bmf = _archive_ns.constants.BUNDLE_FORMAT_VERSION
	ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
	base_name = sanitize_backup_filename_component(profile.resolved_name(plugin))
	run_backup(
		profile,
		config,
		plugin,
		relaxed=True,
		dest_zip=config.safety_backup_dir_for_profile(profile, plugin)
		/ f"SAFETY_{base_name}_{ts}_bsmf{bmf}.zip",
		bundle_app_extra={
			"generator": "run_restore_safety_checkpoint",
			"safety_checkpoint_format": bmf,
		},
	)

	# Only prepare (and optionally clear) the actual resolved destination directories.
	prepared_dests: set[str] = set()
	for dest in resolved_dest_by_sk.values():
		dest_key = str(dest)
		if dest_key in prepared_dests:
			continue
		prepared_dests.add(dest_key)
		try:
			if clear_first and dest.exists():
				shutil.rmtree(dest)
			dest.mkdir(parents=True, exist_ok=True)
		except Exception:
			logging.warning("Could not prepare restore destination directory %s", dest, exc_info=True)

	with zipfile.ZipFile(backup_file, "r") as zf:
		for info in zf.infolist():
			name = info.filename
			if not name or name.endswith("/"):
				continue
			n = name.replace("\\", "/")
			if n.startswith("_backupseeker/"):
				continue
			parts = n.split("/", 1)
			if len(parts) < 2:
				continue
			sk, rest = parts[0], parts[1]
			if not is_safe_zip_member_rest(rest):
				logging.warning("Skipping unsafe archive path in %s: %s", backup_file, name)
				continue
			dest_root = resolved_dest_by_sk.get(sk)
			if dest_root is None:
				continue
			if info.file_size > MAX_RESTORE_ENTRY_UNCOMPRESSED_BYTES:
				raise RuntimeError(
					f"Refusing to extract oversized entry ({info.file_size} bytes): {name!r}"
				)
			strip_prefix, add_prefix = steam_id_transform_by_sk.get(sk, (None, None))
			target_rest = rest
			if strip_prefix and target_rest.startswith(f"{strip_prefix}/"):
				target_rest = target_rest[len(strip_prefix) + 1 :]
			if add_prefix:
				target_rest = f"{add_prefix}/{target_rest}"
			out_path = dest_root / target_rest.replace("/", os.sep)
			out_path.parent.mkdir(parents=True, exist_ok=True)
			with zf.open(info) as src, open(out_path, "wb") as dst:
				shutil.copyfileobj(src, dst)

	do_reg = restore_registry
	if do_reg is None:
		do_reg = bool(meta.has_registry_export and platform.system() == "Windows")

	reg_done = False
	if do_reg and meta.has_registry_export:
		import_registry_entries(raw.get("registry_export"))
		reg_done = True

	if plugin is not None:
		try:
			_pr.mechanical_after_app_restore(
				plugin,
				{
					"backup_file": backup_file,
					"profile": profile.as_operation_dict(plugin),
					"registry_restored": reg_done,
					"raw_bundle": raw,
				},
			)
		except _pr.PluginHookError:
			raise
		except Exception:
			logging.exception(
				"mechanical_after_app_restore failed for %r",
				_pr.plugin_log_id(plugin),
			)


