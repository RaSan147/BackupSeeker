from __future__ import annotations

from pathlib import Path
from typing import Any

from .base import GamePlugin
from .save_sources import SAVE_KIND_DIRECTORY, SAVE_KIND_REGISTRY_WINDOWS

_STEAM_APP_ID = "1388880"
_FOLDER_NAMES = [
	"DokiDokiLitClubPlus",
	"Doki Doki Literature Club Plus",
	"DokiDokiLiteratureClubPlus",
	"DDLCPlus",
	"DDLC Plus",
]
_EXE_NAMES = [
	"Doki Doki Literature Club Plus.exe",
	"DokiDokiLitClubPlus.exe",
	"DDLCPlus.exe",
]


class DdlcPlusPlugin(GamePlugin):
	"""Doki Doki Literature Club Plus! - Unity LocalLow save locations.

	Supports Steam, Epic, portable / Games-folder installs, and emulators.
	Detects the install directory even before the first launch (no save folder yet).
	Save path references verified on PCGamingWiki.
	"""

	version: str = "1.0.0"

	@property
	def game_id(self) -> str:
		return "ddlc_plus"

	@property
	def game_name(self) -> str:
		return "Doki Doki Literature Club Plus!"

	@property
	def save_sources(self) -> list[dict[str, Any]]:
		sources: list[dict[str, Any]] = [
			{
				"kind": SAVE_KIND_REGISTRY_WINDOWS,
				"key_path": rf"HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Steam App {_STEAM_APP_ID}",
				"value_name": "InstallLocation",
			},
			{
				"id": "localow_saves",
				"label": "Team Salvato LocalLow Saves",
				"kind": SAVE_KIND_DIRECTORY,
				"paths": [
					"%USERPROFILE%/AppData/LocalLow/Team Salvato/Doki Doki Literature Club Plus",
				],
			},
		]
		sources.extend(self.get_named_steam_emulator_sources(_STEAM_APP_ID))
		return sources

	@property
	def file_patterns(self) -> list[str]:
		return ["*.sav", "*.png"]

	@property
	def poster(self) -> str:
		return f"https://cdn.cloudflare.steamstatic.com/steam/apps/{_STEAM_APP_ID}/capsule_616x353.jpg"

	def _install_candidates(self) -> list[Path]:
		return self.find_smart_install_candidates(
			folder_names=_FOLDER_NAMES,
			exe_names=_EXE_NAMES,
			steam_app_id=_STEAM_APP_ID,
			epic_app_names=("DokiDokiLiteratureClubPlus", "DokiDokiLitClubPlus"),
			unity_log=("Team Salvato", "Doki Doki Literature Club Plus"),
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


EXPORT = [DdlcPlusPlugin]
