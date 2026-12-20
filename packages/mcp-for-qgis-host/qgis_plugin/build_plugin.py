# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Build the MCP for QGIS plugin: a zip for the plugin manager, or a dev install into a profile.

The plugin folder ``mcp_for_qgis_desktop`` gets ``lib/mcp_for_qgis_host`` and
``lib/mcp_for_qgis_protocol`` (the GPL host code and the MIT protocol) and their licences. The
proprietary server is never part of the plugin: it runs as a separate program (ADR-0011, ADR-0012).
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PACKAGES = HERE.parent.parent
SOURCES = {
    "mcp_for_qgis_host": PACKAGES / "mcp-for-qgis-host" / "src" / "mcp_for_qgis_host",
    "mcp_for_qgis_protocol": PACKAGES / "mcp-for-qgis-protocol" / "src" / "mcp_for_qgis_protocol",
}
LICENSES = {
    "LICENSE": PACKAGES / "mcp-for-qgis-host" / "LICENSE",
    "LICENSE.mcp_for_qgis_protocol": PACKAGES / "mcp-for-qgis-protocol" / "LICENSE",
}
NAME = "mcp_for_qgis_desktop"
_SKIP = shutil.ignore_patterns("__pycache__", "*.pyc", "tests")


def version() -> str:
    """The plugin version: mcp_for_qgis_host's version, without a dev suffix."""
    text = (SOURCES["mcp_for_qgis_host"] / "__init__.py").read_text(encoding="utf-8")
    found = re.search(r'__version__ = "([^"]+)"', text)
    return re.sub(r"\.dev\d*$", "", found.group(1)) if found else "0.0.0"


def assemble(target: Path, *, link: bool = False) -> Path:
    """Write the plugin folder to ``target / mcp_for_qgis_desktop`` and return it."""
    folder = target / NAME
    if folder.is_symlink() or folder.is_file():
        folder.unlink()
    elif getattr(folder, "is_junction", lambda: False)():  # Windows, Python 3.12+
        folder.rmdir()
    elif folder.exists():
        shutil.rmtree(folder)
    shutil.copytree(HERE / NAME, folder, ignore=_SKIP)
    lib = folder / "lib"
    lib.mkdir()
    for name, source in SOURCES.items():
        if link:
            _link(lib / name, source)
        else:
            shutil.copytree(source, lib / name, ignore=_SKIP)
    for name, source in LICENSES.items():
        if source.exists():
            shutil.copy2(source, folder / name)
    meta = folder / "metadata.txt"
    meta.write_text(
        re.sub(r"^version=.*$", f"version={version()}", meta.read_text(encoding="utf-8"),
               flags=re.MULTILINE),
        encoding="utf-8",
    )  # fmt: skip
    return folder


def _link(link: Path, source: Path) -> None:
    """Make ``link`` point at the folder ``source`` (edits to the sources apply on reload).

    A symbolic link; on Windows, where making one needs Developer Mode or an elevated shell, a
    directory junction if that is refused (any user may make one, on the same machine).
    """
    try:
        link.symlink_to(source, target_is_directory=True)
    except OSError:
        if sys.platform != "win32":
            raise
        import _winapi

        _winapi.CreateJunction(str(source), str(link))


def build_zip(path: Path) -> Path:
    """Build the installable zip at ``path``."""
    with tempfile.TemporaryDirectory() as tmp:
        folder = assemble(Path(tmp))
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            for file in sorted(folder.rglob("*")):
                if file.is_file():
                    archive.write(file, file.relative_to(folder.parent).as_posix())
    return path


def install(profile: Path, *, link: bool = False, enable: bool = True) -> Path:
    """Install into a QGIS profile folder, and enable the plugin there."""
    plugins = profile / "python" / "plugins"
    plugins.mkdir(parents=True, exist_ok=True)
    folder = assemble(plugins, link=link)
    for ini in settings_files(profile) if enable else []:
        ini.parent.mkdir(parents=True, exist_ok=True)
        text = ini.read_text(encoding="utf-8") if ini.exists() else ""
        if f"{NAME}=true" not in text:
            if "[PythonPlugins]" in text:
                text = text.replace("[PythonPlugins]", f"[PythonPlugins]\n{NAME}=true", 1)
            else:
                text += f"\n[PythonPlugins]\n{NAME}=true\n"
            ini.write_text(text, encoding="utf-8")
    return folder


def settings_files(profile: Path) -> list[Path]:
    """The settings files of a profile in which the plugin is enabled.

    QGIS 3 reads ``QGIS/QGIS3.ini``, QGIS 4 ``QGIS/QGIS4.ini``. The files that exist are used;
    in a new profile the one its path names (``.../QGIS/QGIS4/profiles/default``), else both.
    """
    names = ["QGIS3.ini", "QGIS4.ini"]
    found = [n for n in names if (profile / "QGIS" / n).exists()]
    if not found:
        found = [n for n in names if n.removesuffix(".ini") in profile.parts] or names
    return [profile / "QGIS" / n for n in found]


def main(argv: list[str] | None = None) -> int:
    """Command line entry point."""
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--zip", type=Path, help="Write the plugin zip here.")
    group.add_argument("--install", type=Path, metavar="PROFILE_DIR",
                       help="Install into this QGIS profile folder and enable it.")  # fmt: skip
    parser.add_argument("--link", action="store_true",
                        help="With --install: symlink the sources (development).")  # fmt: skip
    args = parser.parse_args(argv)
    if args.zip:
        print(build_zip(args.zip))
    else:
        print(install(args.install, link=args.link))
    return 0


if __name__ == "__main__":
    sys.exit(main())
