from __future__ import annotations

from pathlib import Path
from typing import Any

from .base import GamePlugin
from .save_sources import SAVE_KIND_DIRECTORY, SAVE_KIND_REGISTRY_WINDOWS

_STEAM_APP_ID = "698780"
# Ren'Py project id used for the save folder (PCGamingWiki).
_RENPY_SAVE_DIR = "DDLC-1454445547"
_FOLDER_NAMES = [
	"Doki Doki Literature Club",
	"DokiDokiLiteratureClub",
	"DDLC",
	"ddlc",
]
_EXE_NAMES = [
	"DDLC.exe",
	"Doki Doki Literature Club.exe",
]


class DdlcPlugin(GamePlugin):
	"""Doki Doki Literature Club! - Ren'Py save locations.

	Supports Steam, AppData Ren'Py saves, and Steam emulators.
	Detects the install directory even before the first launch (no Ren'Py folder yet).
	Save path references verified on PCGamingWiki.
	"""

	version: str = "1.1.0"

	@property
	def game_id(self) -> str:
		return "ddlc"

	@property
	def game_name(self) -> str:
		return "Doki Doki Literature Club!"

	@property
	def save_sources(self) -> list[dict[str, Any]]:
		sources: list[dict[str, Any]] = [
			{
				"kind": SAVE_KIND_REGISTRY_WINDOWS,
				"key_path": rf"HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Steam App {_STEAM_APP_ID}",
				"value_name": "InstallLocation",
			},
			{
				"id": "renpy_saves",
				"label": "Ren'Py AppData Saves",
				"kind": SAVE_KIND_DIRECTORY,
				"paths": [
					f"%APPDATA%/RenPy/{_RENPY_SAVE_DIR}",
					# Older guides sometimes list a one-off digit variant.
					"%APPDATA%/RenPy/DDLC-1454445546",
				],
			},
		]
		sources.extend(self.get_named_steam_emulator_sources(_STEAM_APP_ID))
		return sources

	@property
	def file_patterns(self) -> list[str]:
		# Slot saves plus Ren'Py persistent state across playthroughs.
		return ["*.save", "persistent"]

	@property
	def poster(self) -> str:
		return f"https://cdn.cloudflare.steamstatic.com/steam/apps/{_STEAM_APP_ID}/capsule_616x353.jpg"

	def _install_candidates(self) -> list[Path]:
		return self.find_smart_install_candidates(
			folder_names=_FOLDER_NAMES,
			exe_names=_EXE_NAMES,
			steam_app_id=_STEAM_APP_ID,
		)

	def is_detected(self) -> bool:
		if super().is_detected():
			return True
		return bool(self._install_candidates())

	def get_detected_install_path(self) -> Path | None:
		reg_path = super().get_detected_install_path()
		if reg_path is not None and reg_path.exists():
			return reg_path
		cands = self._install_candidates()
		return cands[0] if cands else None


EXPORT = [DdlcPlugin]
