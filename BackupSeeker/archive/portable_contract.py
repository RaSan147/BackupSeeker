"""Stdlib-only portable restore API (copied into each backup archive under ``_backupseeker/embed/``).

``PortableRestoreContext`` exposes the default file-copy + registry pipeline. Mechanical
(``.py``) plugins can wrap or replace it via ``GamePlugin.portable_restore(ctx)``.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BUNDLE_FORMAT = 1


def _strip_wrapping_quotes(s: str) -> str:
	t = (s or "").strip()
	if len(t) >= 2 and ((t[0] == t[-1] == '"') or (t[0] == t[-1] == "'")):
		return t[1:-1].strip()
	return t


def expand_contracted(path_str: str) -> Path:
	if not path_str:
		return Path("")
	if "*" in path_str or "?" in path_str:
		import glob
		expanded = os.path.expanduser(os.path.expandvars(path_str))
		try:
			matched = [Path(p) for p in glob.glob(expanded, recursive=True)]
			if matched:
				return matched[0]
		except Exception:
			pass
		safe = path_str.replace("*", "default").replace("?", "1")
		return Path(os.path.expanduser(os.path.expandvars(safe)))
	expanded = os.path.expandvars(path_str)
	expanded = os.path.expanduser(expanded)
	return Path(expanded)


def is_safe_relative_path(rel_posix: str) -> bool:
	if not rel_posix or rel_posix.startswith(("/", "\\")):
		return False
	for seg in Path(rel_posix.replace("\\", "/").replace("/", os.sep)).parts:
		if seg == "..":
			return False
	if os.name == "nt":
		parts = rel_posix.replace("\\", "/").split("/", 1)
		if parts and len(parts[0]) == 2 and parts[0][1] == ":":
			return False
	return True


def roots_from_bundle(bundle: dict[str, Any]) -> dict[str, str]:
	out: dict[str, str] = {}
	for r in bundle.get("roots") or []:
		if not isinstance(r, dict):
			continue
		sk = r.get("sanitized_key")
		cp = r.get("contracted_save_path")
		if isinstance(sk, str) and isinstance(cp, str) and cp.strip():
			out[sk] = cp.strip()
	for sk in bundle.get("keys") or []:
		if not isinstance(sk, str) or sk in out:
			continue
		for r in bundle.get("roots") or []:
			if isinstance(r, dict) and r.get("sanitized_key") == sk:
				cp = r.get("contracted_save_path")
				if isinstance(cp, str) and cp.strip():
					out[sk] = cp.strip()
					break
	return out


def prompt_yes(question: str) -> bool:
	try:
		return input(question).strip().lower() in ("y", "yes")
	except EOFError:
		return False


# ---------------------------------------------------------------------------
# Shared restore planning
#
# This module is copied verbatim into every backup archive (``_backupseeker/embed/``),
# and the desktop app imports it from ``BackupSeeker.archive``. Both restore pipelines
# MUST use these helpers so the GUI and the portable CLI can never drift apart.
# ---------------------------------------------------------------------------

_PATH_SEP_RE = ("/", "\\")


class RestoreTargetError(RuntimeError):
	"""No existing destination folder could be resolved for a backup component."""


def expand_contracted_paths(path_str: str) -> list[Path]:
	"""Expand one contracted path to every existing/unexpanded concrete candidate."""

	if not path_str or not str(path_str).strip():
		return []
	text = str(path_str).strip()
	if "*" in text or "?" in text:
		import glob

		expanded = os.path.expanduser(os.path.expandvars(text))
		try:
			found = [Path(p) for p in glob.glob(expanded, recursive=True)]
		except Exception:
			found = []
		if found:
			return found
		safe = text.replace("*", "default").replace("?", "1")
		return [Path(os.path.expanduser(os.path.expandvars(safe)))]
	return [Path(os.path.expanduser(os.path.expandvars(text)))]


def _list_dir_names(path: Path) -> set[str]:
	try:
		return {c.name for c in path.iterdir()}
	except OSError:
		return set()


def _split_top(rel_posix: str) -> str:
	return rel_posix.replace("\\", "/").split("/", 1)[0]


def compute_wrapper_dir_transform(
	dest_root: Path,
	archive_rel_paths: list[str],
) -> tuple[str | None, str | None]:
	"""Detect account/profile wrapper folder differences between archive and ``dest_root``.

	Returns ``(strip_prefix, add_prefix)`` based purely on structure - never on
	platform-specific ID formats - so it works for SteamID64, Epic hex IDs, GOG IDs,
	Ubisoft UUIDs or any custom profile folder.

	- Flat archive -> wrapped dest (``Slots/…`` -> ``<ID>/Slots/…``): ``(None, <ID>)``
	- Wrapped archive -> differently wrapped dest (``<A>/Slots/…`` -> ``<B>/Slots/…``): ``(<A>, <B>)``
	- Wrapped archive -> flat dest (``<A>/Slots/…`` -> ``Slots/…``): ``(<A>, None)``
	"""

	if not archive_rel_paths or not dest_root or not dest_root.exists() or not dest_root.is_dir():
		return (None, None)

	arch_top_names = {_split_top(p) for p in archive_rel_paths}

	# The archive was rooted one level above the destination: its top-level entry is the
	# destination folder itself (e.g. dest ``…/883710/remote`` with members ``remote/…``).
	# That wrapper belongs to the parent, so strip it rather than nesting it again.
	if dest_root.name and dest_root.name in arch_top_names:
		return (dest_root.name, None)

	try:
		dest_children = list(dest_root.iterdir())
	except OSError:
		return (None, None)
	if not dest_children:
		return (None, None)

	dest_names = {c.name for c in dest_children}
	dest_dirs = [c for c in dest_children if c.is_dir()]

	# Already aligned: archive and destination share a top-level entry.
	if dest_names & arch_top_names:
		return (None, None)

	def _find_matching_subdir(expected_inner_names: set[str]) -> str | None:
		matched: list[tuple[float, str]] = []
		for d in dest_dirs:
			if _list_dir_names(d) & expected_inner_names:
				try:
					mtime = d.stat().st_mtime
				except OSError:
					mtime = 0.0
				matched.append((mtime, d.name))
		if matched:
			matched.sort(key=lambda x: x[0], reverse=True)
			return matched[0][1]
		return None

	# 1. Flat archive -> wrapped destination.
	dest_wrapper = _find_matching_subdir(arch_top_names)
	if dest_wrapper is not None:
		return (None, dest_wrapper)

	arch_wrapper: str | None = None
	all_have_subpath = all("/" in p.replace("\\", "/") for p in archive_rel_paths)
	if all_have_subpath and len(arch_top_names) == 1:
		arch_wrapper = next(iter(arch_top_names))
		arch_inner_names = {
			p.replace("\\", "/").split("/", 2)[1]
			for p in archive_rel_paths
			if p.replace("\\", "/").count("/") >= 1
		}

		# 2a. Wrapped archive -> flat destination.
		if dest_names & arch_inner_names:
			return (arch_wrapper, None)

		# 2b. Wrapped archive -> differently wrapped destination.
		dest_wrapper = _find_matching_subdir(arch_inner_names)
		if dest_wrapper is not None and dest_wrapper != arch_wrapper:
			return (arch_wrapper, dest_wrapper)

	# 3. Single empty directory (e.g. game launched once and created an empty account folder).
	# Only valid for structured archives (every path has a sub-folder), otherwise a lone empty
	# folder on disk could wrongly capture flat files such as ``achievements.ini``.
	if (
		all_have_subpath
		and len(dest_children) == 1
		and len(dest_dirs) == 1
		and not _list_dir_names(dest_dirs[0])
	):
		empty_dir = dest_dirs[0].name
		if arch_wrapper is not None and empty_dir != arch_wrapper:
			return (arch_wrapper, empty_dir)
		return (None, empty_dir)

	return (None, None)


def choose_existing_destination(
	contracted_paths: list[str],
	*,
	expand_paths=expand_contracted_paths,
) -> Path | None:
	"""Return the best existing directory among ``contracted_paths`` (prefers non-empty ones)."""

	existing: list[Path] = []
	seen: set[str] = set()
	for contracted in contracted_paths:
		for p in expand_paths(str(contracted)):
			try:
				p_res = p.resolve()
			except Exception:
				p_res = p
			key = str(p_res)
			if key in seen:
				continue
			seen.add(key)
			try:
				if p_res.exists() and p_res.is_dir():
					existing.append(p_res)
			except OSError:
				continue
	if not existing:
		return None
	for p in existing:
		try:
			if any(p.iterdir()):
				return p
		except OSError:
			continue
	return existing[0]


@dataclass(frozen=True)
class RestoreTargetPlan:
	"""Resolved restore destination for one archive component (``<sanitized_key>/``)."""

	sanitized_key: str
	dest_root: Path
	strip_prefix: str | None = None
	add_prefix: str | None = None

	def map_rel(self, rel_posix: str) -> str:
		"""Map an archive-relative POSIX path to the path used under :attr:`dest_root`."""

		rel = rel_posix.replace("\\", "/")
		if self.strip_prefix and rel.startswith(self.strip_prefix + "/"):
			rel = rel[len(self.strip_prefix) + 1 :]
		if self.add_prefix:
			rel = f"{self.add_prefix}/{rel}"
		return rel

	def target_path(self, rel_posix: str) -> Path:
		return self.dest_root / self.map_rel(rel_posix).replace("/", os.sep)


def build_restore_plan(
	archive_rels_by_key: dict[str, list[str]],
	candidates_by_key: dict[str, list[str]],
	*,
	migration_candidates: list[str] | None = None,
	expand_paths=expand_contracted_paths,
	manual_single_root: str | None = None,
) -> list[RestoreTargetPlan]:
	"""Resolve each archive component to an existing on-disk folder.

	Never invents folders for candidate paths that do not exist. ``migration_candidates``
	lets a component move into whichever save folder this install actually uses, but the
	caller must exclude keys that are also present in the archive (those are distinct
	components such as saves vs. emulator achievements).
	"""

	plan: list[RestoreTargetPlan] = []
	for sk, rels in archive_rels_by_key.items():
		dest = choose_existing_destination(candidates_by_key.get(sk, []), expand_paths=expand_paths)
		if dest is None and migration_candidates:
			dest = choose_existing_destination(migration_candidates, expand_paths=expand_paths)
		if dest is None:
			if manual_single_root:
				roots = expand_paths(manual_single_root)
				dest = roots[0] if roots else None
			if dest is None:
				raise RestoreTargetError(sk)
		strip_prefix, add_prefix = compute_wrapper_dir_transform(dest, rels)
		plan.append(
			RestoreTargetPlan(
				sanitized_key=sk,
				dest_root=dest,
				strip_prefix=strip_prefix,
				add_prefix=add_prefix,
			)
		)
	return plan


def group_archive_rels(archive_members: list[str]) -> dict[str, list[str]]:
	"""Group archive member names by ``<sanitized_key>/`` rest path (skips reserved members)."""

	out: dict[str, list[str]] = {}
	for member in archive_members:
		if not member or member.endswith("/"):
			continue
		n = member.replace("\\", "/")
		if n.startswith("_backupseeker/"):
			continue
		parts = n.split("/", 1)
		if len(parts) < 2 or not parts[1]:
			continue
		out.setdefault(parts[0], []).append(parts[1])
	return out


def is_within_root(root: Path, candidate: Path) -> bool:
	"""True when ``candidate`` stays inside ``root`` after resolution (blocks symlink escapes)."""

	try:
		root_abs = os.path.abspath(str(root))
		cand_abs = os.path.abspath(str(candidate))
	except Exception:
		return False
	try:
		return os.path.commonpath([root_abs, cand_abs]) == root_abs
	except ValueError:
		return False


def restore_registry(bundle: dict[str, Any]) -> None:
	reg = bundle.get("registry_export")
	if not isinstance(reg, dict):
		return
	try:
		import winreg  # type: ignore
	except ImportError:
		print("Registry restore requires Windows.", file=sys.stderr)
		return

	entries = reg.get("entries")
	if not isinstance(entries, list):
		return

	for item in entries:
		if not isinstance(item, dict):
			continue
		hive_s = item.get("hive")
		subkey = item.get("subkey")
		val_name = item.get("value_name")
		win_type = item.get("win_type")
		val_data = item.get("data")
		if (
			not isinstance(hive_s, str)
			or not isinstance(subkey, str)
			or not isinstance(val_name, str)
			or win_type not in ("REG_SZ", "REG_EXPAND_SZ", "REG_DWORD")
		):
			continue
		hkey = getattr(winreg, hive_s, None)
		if hkey is None:
			continue
		try:
			with winreg.CreateKeyEx(hkey, subkey, 0, winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE) as key:
				if win_type == "REG_DWORD" and isinstance(val_data, int):
					winreg.SetValueEx(key, val_name, 0, winreg.REG_DWORD, val_data)
				elif isinstance(val_data, str):
					reg_t = winreg.REG_EXPAND_SZ if win_type == "REG_EXPAND_SZ" else winreg.REG_SZ
					winreg.SetValueEx(key, val_name, 0, reg_t, val_data)
		except OSError as e:
			print(f"warning: registry write failed ({subkey}\\{val_name}): {e}", file=sys.stderr)


class PortableRestoreContext:
	"""Bundled restore: JSON snapshot uses only this class; mechanical plugins receive it for customization."""

	def __init__(self, bundle: dict[str, Any], backup_root: Path, embed_dir: Path) -> None:
		self.bundle = bundle
		self.backup_root = backup_root
		self.embed_dir = embed_dir

	def collect_restore_inputs(self, plugin: Any) -> dict[str, str]:
		"""Prompt for ``plugin.restore_input_specs()`` via stdin (no CLI args)."""

		try:
			from BackupSeeker.plugins.prompt_validation import validate_restore_input
		except ImportError:

			def validate_restore_input(kind: str, raw: str, validations):  # noqa: ANN001
				vals = {str(v).strip().lower() for v in (validations or ()) if str(v).strip()}
				s = (raw or "").strip()
				if "optional" in vals and not s:
					return True, ""
				if ("must" in vals or "required" in vals) and not s:
					return False, "Required."
				if (kind or "") == "existing_directory":
					if not s:
						return False, "Enter a folder path."
					candidate = Path(s)
					if not candidate.is_dir():
						return False, "Not an existing folder."
				return True, ""

		specs = plugin.restore_input_specs()
		if not specs:
			return {}
		out: dict[str, str] = {}
		for spec in specs:
			key = spec.key
			prompt = spec.prompt
			kind = spec.kind or "existing_directory"
			example = spec.example
			vals = tuple(spec.validations or ())
			if not key:
				continue
			while True:
				try:
					msg = prompt
					ex = example.strip() if isinstance(example, str) else ""
					if ex:
						msg = f"{prompt}\n(e.g. {ex})" if prompt.strip() else f"(e.g. {ex})"
					raw = input(f"{msg}\n> ")
				except EOFError:
					raw = ""
				line = _strip_wrapping_quotes(raw)
				ok, err = validate_restore_input(str(kind), line, vals)
				if ok:
					out[key] = line
					break
				print(err or "Invalid input.", file=sys.stderr)
		return out

	def apply_bundle_root_paths(self, overrides: dict[str, str]) -> None:
		"""Replace ``contracted_save_path`` on bundle roots whose ``sanitized_key`` is in ``overrides``."""

		if not overrides:
			return
		roots = self.bundle.get("roots")
		if not isinstance(roots, list):
			return
		for r in roots:
			if not isinstance(r, dict):
				continue
			sk = r.get("sanitized_key")
			if not isinstance(sk, str) or sk not in overrides:
				continue
			cp = overrides[sk]
			if isinstance(cp, str) and cp.strip():
				r["contracted_save_path"] = cp.strip()

	def run_default_file_and_registry(self) -> None:
		"""Standard pipeline: prompt per root, copy trees, optional registry."""

		pl = self.bundle.get("plugin") if isinstance(self.bundle.get("plugin"), dict) else {}
		clear_first = bool(pl.get("clear_folder_on_restore", True))

		key_to_contracted = roots_from_bundle(self.bundle)
		if not key_to_contracted:
			print("Bundle has no save roots.", file=sys.stderr)
			return

		gm = self.bundle.get("game") if isinstance(self.bundle.get("game"), dict) else {}
		title = gm.get("display_name") if isinstance(gm.get("display_name"), str) else "backup"
		print(f"BackupSeeker portable restore — {title}")
		print(f"Backup folder: {self.backup_root}")
		print()

		# Discover which components are actually inside the archive.
		archive_rels_by_key: dict[str, list[str]] = {}
		for child in sorted(self.backup_root.iterdir()) if self.backup_root.is_dir() else []:
			if not child.is_dir() or child.name.startswith("_backupseeker"):
				continue
			rels: list[str] = []
			for dirpath, _, filenames in os.walk(child):
				for fn in filenames:
					full = Path(dirpath) / fn
					try:
						rels.append(full.relative_to(child).as_posix())
					except ValueError:
						continue
			if rels:
				archive_rels_by_key[child.name] = rels

		if not archive_rels_by_key:
			print("No save folders found next to the backup metadata.", file=sys.stderr)
			return

		# Keys present in the archive are distinct components, so they must not be
		# migration targets for one another (e.g. saves vs. emulator achievements).
		migration_candidates = [
			cp for sk, cp in key_to_contracted.items() if sk not in archive_rels_by_key
		]
		candidates_by_key = {sk: [cp] for sk, cp in key_to_contracted.items()}

		try:
			plan = build_restore_plan(
				archive_rels_by_key,
				candidates_by_key,
				migration_candidates=migration_candidates,
			)
		except RestoreTargetError as ex:
			missing = str(ex) or "a save component"
			print(
				f"\nNo existing save folder found for [{missing}].\n"
				"Launch the game and create a save (or reach the first auto-save) so its save\n"
				"folder is generated, then run this restore again.",
				file=sys.stderr,
			)
			return

		planned_by_key = {p.sanitized_key: p for p in plan}

		for sk in sorted(planned_by_key):
			target = planned_by_key[sk]
			dest = target.dest_root
			src_dir = self.backup_root / sk
			if not src_dir.is_dir():
				print(f"[{sk}] skip — folder not in archive: {sk}/")
				continue

			note = ""
			if target.add_prefix:
				note = f" (files placed under '{target.add_prefix}/')"

			if dest.exists() and any(dest.iterdir()):
				if not prompt_yes(
					f"[{sk}] Destination already contains data:\n  {dest}\n"
					f"Overwrite existing files there? [y/N]: "
				):
					print(f"[{sk}] skipped.")
					continue

			try:
				if clear_first and dest.exists():
					shutil.rmtree(dest)
				dest.mkdir(parents=True, exist_ok=True)
			except Exception as ex:
				print(f"warning: could not prepare destination {dest}: {ex}", file=sys.stderr)

			n = 0
			for dirpath, _, filenames in os.walk(src_dir):
				for fn in filenames:
					full = Path(dirpath) / fn
					try:
						rel = full.relative_to(src_dir).as_posix()
					except ValueError:
						continue
					if not is_safe_relative_path(rel):
						print(f"warning: skipped unsafe path {rel}")
						continue
					out_path = target.target_path(rel)
					if not is_within_root(dest, out_path):
						print(f"warning: skipped path outside destination {rel}")
						continue
					try:
						out_path.parent.mkdir(parents=True, exist_ok=True)
						shutil.copy2(full, out_path)
					except Exception as ex:
						print(f"warning: could not write {out_path}: {ex}", file=sys.stderr)
						continue
					n += 1
			print(f"[{sk}] restored {n} file(s) -> {dest}{note}")

		reg = self.bundle.get("registry_export")
		if isinstance(reg, dict) and reg.get("entries") and sys.platform.startswith("win"):
			print()
			if prompt_yes("Apply exported registry values from this backup? [y/N]: "):
				restore_registry(self.bundle)


def load_bundle_from_seeker_dir(seeker_dir: Path) -> dict[str, Any] | None:
	p = seeker_dir / "bundle.json"
	if not p.is_file():
		return None
	try:
		data = json.loads(p.read_text(encoding="utf-8"))
	except (UnicodeDecodeError, json.JSONDecodeError):
		return None
	if not (isinstance(data, dict) and data.get("format") == BUNDLE_FORMAT):
		return None
	return data


def run_json_only_restore(bundle: dict[str, Any], backup_root: Path, embed_dir: Path) -> None:
	PortableRestoreContext(bundle, backup_root, embed_dir).run_default_file_and_registry()
