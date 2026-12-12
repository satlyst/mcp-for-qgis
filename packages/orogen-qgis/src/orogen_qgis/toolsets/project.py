# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""``project`` toolset: the current QGIS project as a whole."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Annotated, Any

from orogen_protocol import Param, Severity, ToolError, ToolResult, Toolset, tool
from orogen_qgis.describe import CrsInfo, crs_info, crs_warnings
from orogen_qgis.paths import existing_file, writable_target

PROJECT_SUFFIXES = (".qgz", ".qgs")


@dataclass
class ProjectInfo:
    """The current project.

    Args:
        title: Project title.
        file: Project file path, or ``None`` if never saved.
        crs: Project CRS, used for rendering and as the default for new layers.
        layer_count: Number of layers.
        unsaved_changes: True if the project changed since it was last saved or opened.
        ellipsoid: Ellipsoid used for $area/$length and distances, or ``None`` (planar).
    """

    title: str
    file: str | None
    crs: CrsInfo
    layer_count: int
    unsaved_changes: bool
    ellipsoid: str | None = None


def _project() -> Any:
    from qgis.core import QgsProject

    return QgsProject.instance()


def _info(project: Any) -> ProjectInfo:
    return ProjectInfo(
        title=project.title(),
        file=project.fileName() or None,
        crs=crs_info(project.crs()),
        layer_count=len(project.mapLayers()),
        unsaved_changes=bool(project.isDirty()),
        ellipsoid=None if project.ellipsoid() in ("", "NONE") else project.ellipsoid(),
    )


def parse_crs(crs: str) -> Any:
    """Turn ``EPSG:32644``, a WKT string or a PROJ string into a valid CRS.

    Raises:
        ToolError: ``invalid_crs`` if QGIS does not recognise it.
    """
    from qgis.core import QgsCoordinateReferenceSystem

    obj = QgsCoordinateReferenceSystem(crs)
    if not obj.isValid():
        obj = QgsCoordinateReferenceSystem.fromWkt(crs)
    if not obj.isValid() and crs.strip().startswith("+proj"):
        obj = QgsCoordinateReferenceSystem.fromProj(crs)
    if not obj.isValid():
        raise ToolError(
            f"'{crs}' is not a CRS QGIS recognises.",
            code="invalid_crs",
            hint="Use an authority id such as EPSG:4326 or EPSG:32644, or a WKT string.",
        )
    return obj


def temporary_layers(project: Any) -> dict[str, str]:
    """Layers whose data lives in Processing's temporary folder or in memory (name -> source)."""
    import tempfile

    tmp = os.path.realpath(tempfile.gettempdir())
    out: dict[str, str] = {}
    for layer in project.mapLayers().values():
        source = layer.source().split("|", 1)[0]
        if layer.providerType() == "memory":
            out[layer.name()] = "memory"
            continue
        try:
            real = os.path.realpath(source)
        except (OSError, ValueError):
            continue
        if real.startswith(tmp + os.sep) and f"{os.sep}processing_" in real:
            out[layer.name()] = source
    return out


class ProjectToolset(Toolset):
    """Tools for the project as a whole."""

    name = "project"
    description = "Create, open, save and inspect the current QGIS project and its CRS."
    version = "0.1.0"

    @tool(read_only=True, idempotent=True)
    def info(self) -> ToolResult[ProjectInfo]:
        """Describe the current project: title, file, CRS (with units) and layer count."""
        project = _project()
        info = _info(project)
        result = ToolResult(data=info)
        if info.layer_count:
            crs_warnings(result, info.crs, "The project")
        return result

    @tool(destructive=True)
    def new(
        self,
        crs: Annotated[str | None, Param(examples=("EPSG:32644",))] = None,
        title: str = "",
        discard_changes: bool = False,
    ) -> ProjectInfo:
        """Start a new, empty project, replacing the current one.

        Refuses if the current project has unsaved changes, unless ``discard_changes`` is true.

        Args:
            crs: CRS for the new project (authority id or WKT). Defaults to QGIS's default.
            title: Project title.
            discard_changes: Throw away unsaved changes in the current project.
        """
        project = _project()
        new_crs = parse_crs(crs) if crs else None  # validate before changing anything
        _guard_unsaved(project, discard_changes)
        project.clear()
        if new_crs is not None:
            project.setCrs(new_crs, True)  # also set the CRS's ellipsoid, as QGIS desktop
        project.setTitle(title)
        project.setDirty(False)
        return _info(project)

    @tool(destructive=True)
    def open(self, path: str, discard_changes: bool = False) -> ToolResult[ProjectInfo]:
        """Open a project file (.qgz or .qgs), replacing the current project.

        Args:
            path: Absolute path of the project file.
            discard_changes: Throw away unsaved changes in the current project.
        """
        project = _project()
        file = existing_file(path, "project file")
        if file.suffix.lower() not in PROJECT_SUFFIXES:
            raise ToolError(f"'{file.name}' is not a QGIS project (.qgz/.qgs).", code="bad_format")
        _guard_unsaved(project, discard_changes)
        if not project.read(str(file)):
            raise ToolError(
                f"QGIS could not read '{file}': {project.error() or 'unknown error'}.",
                code="read_failed",
            )
        result = ToolResult(data=_info(project))
        bad = [lyr.name() for lyr in project.mapLayers().values() if not lyr.isValid()]
        if bad:
            result.warn(
                "broken_layers",
                f"{len(bad)} layer(s) could not be loaded (data moved or missing): "
                f"{', '.join(bad[:10])}.",
                layers=bad,
            )
        return result

    @tool(destructive=False)
    def save(self, path: str | None = None, overwrite: bool = False) -> ToolResult[ProjectInfo]:
        """Save the project, to its current file or to a new path.

        Args:
            path: Absolute .qgz/.qgs path. Omit to save to the current file.
            overwrite: Allow replacing an existing file at ``path``.
        """
        project = _project()
        if path is None:
            if not project.fileName():
                raise ToolError(
                    "The project has never been saved, so there is no file to save to.",
                    code="no_file",
                    hint="Pass a path ending in .qgz.",
                )
            target = project.fileName()
        else:
            same = project.fileName() and path == project.fileName()
            target = str(
                writable_target(
                    path,
                    suffixes=PROJECT_SUFFIXES,
                    overwrite=overwrite or bool(same),
                    what="project file",
                )
            )
        if not project.write(target):
            raise ToolError(
                f"QGIS could not write '{target}': {project.error() or 'unknown error'}.",
                code="write_failed",
            )
        result: ToolResult[ProjectInfo] = ToolResult(data=_info(project))
        temporary = temporary_layers(project)
        if temporary:
            names = ", ".join(sorted(temporary))
            result.warn(
                "temporary_layers",
                f"{len(temporary)} layer(s) read temporary files or memory that disappear when "
                f"this session ends: {names}. The saved project will open without them. Re-run "
                "those steps with output paths, or export the layers, then save again.",
                Severity.WARNING,
                layers=sorted(temporary),
            )
            result.complete = False
        return result

    @tool(destructive=False, idempotent=True)
    def set_crs(self, crs: str, ellipsoid: str | None = None) -> ToolResult[ProjectInfo]:
        """Set the project CRS (affects rendering and new layers; does not reproject data).

        The project ellipsoid (used for $area, $length and ellipsoidal distances) follows the
        CRS unless ``ellipsoid`` is given.

        Args:
            crs: Authority id (e.g. EPSG:32644) or WKT.
            ellipsoid: Ellipsoid acronym (e.g. EPSG:7030), or "NONE" for planar measures.
        """
        from qgis.core import QgsEllipsoidUtils

        project = _project()
        if ellipsoid and ellipsoid.upper() != "NONE":
            known = {a.upper(): a for a in QgsEllipsoidUtils.acronyms()}
            if ellipsoid.upper() not in known:
                # QGIS stores an unknown name and then measures on the plane without a word.
                raise ToolError(
                    f"Unknown ellipsoid '{ellipsoid}'.",
                    code="invalid_arguments",
                    hint='Use an acronym such as EPSG:7030 (WGS 84), or "NONE" for planar '
                    "measures. Leave it out to follow the CRS.",
                )
            ellipsoid = known[ellipsoid.upper()]
        project.setCrs(parse_crs(crs), True)  # ellipsoid follows, as in QGIS desktop
        if ellipsoid:
            project.setEllipsoid(ellipsoid)
        project.setDirty(True)
        result = ToolResult(data=_info(project))
        crs_warnings(result, crs_info(project.crs()), "The project")
        return result


def _guard_unsaved(project: Any, discard_changes: bool) -> None:
    if discard_changes:
        return
    if project.isDirty():
        raise ToolError(
            "The current project has unsaved changes.",
            code="unsaved_changes",
            hint="Save it with project.save first, or pass discard_changes=true to drop them.",
        )
    # Edits in a layer's edit session do not make the project dirty, but closing loses them.
    editing = sorted(
        layer.name()
        for layer in project.mapLayers().values()
        if getattr(layer, "isModified", lambda: False)()
    )
    if editing:
        raise ToolError(
            f"Layer(s) with unsaved edits: {', '.join(editing)}.",
            code="unsaved_changes",
            hint="Save them with edits_commit (or drop them with edits_rollback) first, or "
            "pass discard_changes=true to lose them.",
            details={"layers": editing},
        )
