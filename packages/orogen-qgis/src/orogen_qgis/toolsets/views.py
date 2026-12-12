# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Bookmarks and map themes: named extents and named sets of visible layers with their styles.

Measured on QGIS 3.44 (docs/research/layout-atlas-themes-3d-research.md):

- A map theme records only the NAME of each layer's style ("default"). Restyling the layer
  later changes how the old theme looks. Themes made here pin a copy of each style
  ("theme: <name>"), so a theme keeps its look.
- Bookmarks accept duplicate names; a name must find one bookmark here. Only project
  bookmarks are used - never the user's profile bookmarks.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from orogen_protocol import Severity, ToolError, ToolResult, Toolset, tool
from orogen_qgis.journal import THEME_PIN_PREFIX
from orogen_qgis.toolsets.layers import resolve_layer

#: Styles pinned for a theme; the change journal keeps them with the theme (journal.capture).
PIN_PREFIX = THEME_PIN_PREFIX


@dataclass
class BookmarkInfo:
    """A project bookmark (a named extent)."""

    name: str
    group: str
    crs: str
    extent: dict[str, float]


@dataclass
class ThemeInfo:
    """A map theme.

    Args:
        name: Theme name.
        layers: Visible layers, top first.
        pinned: True if each layer's style was pinned when the theme was made.
        missing: Layers the theme names that are no longer in the project.
    """

    name: str
    layers: list[str]
    pinned: bool
    missing: list[str] = field(default_factory=list)


class BookmarksToolset(Toolset):
    """Named extents (project bookmarks)."""

    name = "bookmarks"
    description = (
        "Save named extents (e.g. 'Kedarnath') and reuse them as extent in map.render and "
        "layout.create_map."
    )

    @tool(destructive=False)
    def add(
        self,
        name: str,
        extent: dict[str, Any] | str,
        *,
        group: str = "",
        overwrite: bool = False,
    ) -> BookmarkInfo:
        """Save an extent under a name in the project.

        Args:
            name: Bookmark name (unique).
            extent: ``{"xmin","ymin","xmax","ymax","crs"?}`` (crs default: project CRS) or a
                layer name to take its extent.
            group: Optional group name.
            overwrite: Replace a bookmark with the same name.
        """
        from qgis.core import QgsBookmark, QgsReferencedRectangle

        manager = _manager()
        if not name.strip():
            raise ToolError("The bookmark name is empty.", code="invalid_arguments")
        existing = [b for b in manager.bookmarks() if b.name().lower() == name.lower()]
        if existing and not overwrite:
            raise ToolError(
                f"A bookmark named '{existing[0].name()}' exists.",
                code="already_exists",
                hint="Pass overwrite=true or another name.",
            )
        rect, crs = _extent_and_crs(extent)
        for b in existing:
            manager.removeBookmark(b.id())
        bookmark = QgsBookmark()
        bookmark.setName(name)
        bookmark.setGroup(group)
        bookmark.setExtent(QgsReferencedRectangle(rect, crs))
        added = manager.addBookmark(bookmark)
        if isinstance(added, tuple) and not added[1]:
            raise ToolError("QGIS refused the bookmark.", code="write_failed")
        _dirty()
        return _bookmark_info(find_bookmark(name))

    @tool(name="list", read_only=True, idempotent=True)
    def list_bookmarks(self) -> list[BookmarkInfo]:
        """List the project's bookmarks."""
        return [_bookmark_info(b) for b in _manager().bookmarks()]

    @tool(destructive=True, idempotent=True)
    def remove(self, name: str) -> dict[str, str]:
        """Remove a bookmark.

        Args:
            name: Bookmark name.
        """
        bookmark = find_bookmark(name)
        if bookmark is None:
            raise ToolError(
                f"No bookmark named '{name}'.",
                code="not_found",
                hint=f"Bookmarks: {_bookmark_names() or 'none'}",
            )
        _manager().removeBookmark(bookmark.id())
        _dirty()
        return {"removed": bookmark.name()}


class ThemesToolset(Toolset):
    """Map themes: named sets of visible layers with their styles."""

    name = "themes"
    description = (
        "Save which layers are visible (and their styles) as a named map theme; draw it with "
        "map.render(theme=...) or layout.create_map(theme=...), or apply it to the project."
    )

    @tool(destructive=False)
    def create(
        self,
        name: str,
        *,
        layers: list[str] | None = None,
        pin_styles: bool = True,
        overwrite: bool = False,
    ) -> ToolResult[ThemeInfo]:
        """Save a map theme: these layers visible, with their current styles.

        The project's own layer visibility is not changed.

        Args:
            name: Theme name (unique).
            layers: Layers visible in the theme (default: the currently visible layers).
            pin_styles: Keep each layer's current style for this theme, so later style
                changes do not alter it (QGIS otherwise records only the style's name).
            overwrite: Replace a theme with the same name.
        """
        from qgis.core import QgsMapThemeCollection, QgsProject

        result: ToolResult[ThemeInfo] = ToolResult()
        project = QgsProject.instance()
        themes = project.mapThemeCollection()
        if not name.strip():
            raise ToolError("The theme name is empty.", code="invalid_arguments")
        if themes.hasMapTheme(name) and not overwrite:
            raise ToolError(
                f"A map theme named '{name}' exists.",
                code="already_exists",
                hint="Pass overwrite=true or another name.",
            )
        root = project.layerTreeRoot()
        wanted = [resolve_layer(r) for r in layers] if layers is not None else None
        nodes = root.findLayers()
        before = {n.layerId(): n.itemVisibilityChecked() for n in nodes}
        if wanted is not None:
            if not wanted:
                raise ToolError("A theme needs at least one layer.", code="invalid_arguments")
            ids = {lyr.id() for lyr in wanted}
            for n in nodes:
                n.setItemVisibilityChecked(n.layerId() in ids)
            for lyr in wanted:  # a layer inside a hidden group must show too
                node = root.findLayer(lyr.id())
                parent = node.parent() if node is not None else None
                while parent is not None and parent is not root:
                    parent.setItemVisibilityChecked(True)
                    parent = parent.parent()
        try:
            from qgis.core import QgsLayerTreeModel

            model = QgsLayerTreeModel(root)
            record = QgsMapThemeCollection.createThemeFromCurrentState(root, model)
        finally:
            for n in nodes:
                n.setItemVisibilityChecked(before.get(n.layerId(), True))
        if not record.layerRecords():
            raise ToolError(
                "No layer is visible, so the theme would be empty.",
                code="invalid_arguments",
                hint="Pass layers=[...].",
            )
        if themes.hasMapTheme(name):
            _drop_pins(name)
        if pin_styles:
            records = []
            for rec in record.layerRecords():
                lyr = rec.layer()
                pin = PIN_PREFIX + name
                manager = lyr.styleManager()
                if pin in manager.styles():
                    manager.removeStyle(pin)
                manager.addStyleFromLayer(pin)
                rec.usingCurrentStyle = True
                rec.currentStyle = pin
                records.append(rec)
            record.setLayerRecords(records)
        if themes.hasMapTheme(name):
            themes.update(name, record)
        else:
            themes.insert(name, record)
        _dirty()
        result.data = theme_info(name)
        return result

    @tool(name="list", read_only=True, idempotent=True)
    def list_themes(self) -> list[ThemeInfo]:
        """List the project's map themes and their visible layers."""
        from qgis.core import QgsProject

        return [theme_info(n) for n in QgsProject.instance().mapThemeCollection().mapThemes()]

    @tool(destructive=False)
    def apply(self, name: str) -> ToolResult[ThemeInfo]:
        """Apply a map theme to the project: set layer visibility and styles as saved.

        Args:
            name: Theme name.
        """
        from qgis.core import QgsLayerTreeModel, QgsProject

        result: ToolResult[ThemeInfo] = ToolResult()
        check_theme(name)
        project = QgsProject.instance()
        root = project.layerTreeRoot()
        project.mapThemeCollection().applyTheme(name, root, QgsLayerTreeModel(root))
        info = theme_info(name)
        if info.missing:
            result.warn(
                "theme_layers_missing",
                f"The theme names layers no longer in the project: {', '.join(info.missing)}.",
                Severity.WARNING,
            )
        _dirty()
        result.data = info
        return result

    @tool(destructive=True, idempotent=True)
    def remove(self, name: str) -> dict[str, str]:
        """Remove a map theme (and the styles pinned for it).

        Args:
            name: Theme name.
        """
        from qgis.core import QgsProject

        check_theme(name)
        _drop_pins(name)
        QgsProject.instance().mapThemeCollection().removeMapTheme(name)
        _dirty()
        return {"removed": name}


# ----------------------------------------------------------------------------------------
# Shared with map.render and layout.create_map
# ----------------------------------------------------------------------------------------


def find_bookmark(name: str) -> Any:
    """The project bookmark called ``name`` (case-insensitive), or None."""
    hits = [b for b in _manager().bookmarks() if b.name() == name] or [
        b for b in _manager().bookmarks() if b.name().lower() == name.lower()
    ]
    if len(hits) > 1:
        raise ToolError(
            f"{len(hits)} bookmarks are named '{name}'.",
            code="ambiguous",
            hint="Remove the duplicates with bookmarks.remove.",
        )
    return hits[0] if hits else None


def named_extent(name: str, dest: Any) -> Any:
    """The extent of a layer or bookmark called ``name``, in ``dest`` CRS.

    Raises:
        ToolError: ``not_found`` listing layers and bookmarks.
    """
    from qgis.core import QgsCoordinateTransform, QgsProject

    project = QgsProject.instance()
    try:
        layer = resolve_layer(name)
        rect, crs = layer.extent(), layer.crs()
    except ToolError as exc:
        if exc.code != "not_found":
            raise
        bookmark = find_bookmark(name)
        if bookmark is None:
            raise ToolError(
                f"No layer or bookmark named '{name}'.",
                code="not_found",
                hint=f"{exc.hint or ''} Bookmarks: {_bookmark_names() or 'none'}.".strip(),
            ) from exc
        ref = bookmark.extent()
        rect, crs = ref, ref.crs()
    if crs.isValid() and dest.isValid() and crs != dest:
        rect = QgsCoordinateTransform(crs, dest, project).transformBoundingBox(rect)
    from qgis.core import QgsRectangle

    return QgsRectangle(rect)


def check_theme(name: str) -> None:
    """Raise ``not_found`` (listing the themes) unless the project has theme ``name``."""
    from qgis.core import QgsProject

    themes = QgsProject.instance().mapThemeCollection()
    if not themes.hasMapTheme(name):
        raise ToolError(
            f"No map theme named '{name}'.",
            code="not_found",
            hint=f"Themes: {', '.join(themes.mapThemes()) or 'none'}",
        )


def theme_layers(name: str) -> tuple[list[Any], dict[str, str]]:
    """A theme's visible layers (layer-tree order, top first) and its style overrides."""
    from qgis.core import QgsProject

    check_theme(name)
    project = QgsProject.instance()
    themes = project.mapThemeCollection()
    visible = {lyr.id() for lyr in themes.mapThemeVisibleLayers(name)}
    ordered = [lyr for lyr in project.layerTreeRoot().layerOrder() if lyr.id() in visible]
    return ordered, dict(themes.mapThemeStyleOverrides(name))


def theme_info(name: str) -> ThemeInfo:
    """Describe theme ``name``: visible layers, pinned styles, layers no longer present."""
    from qgis.core import QgsProject

    themes = QgsProject.instance().mapThemeCollection()
    record = themes.mapThemeState(name)
    layers, _ = theme_layers(name)
    missing = [
        r.layer().name() if r.layer() else "?"
        for r in record.layerRecords()
        if r.layer() is None or QgsProject.instance().mapLayer(r.layer().id()) is None
    ]
    pinned = bool(record.layerRecords()) and all(
        r.currentStyle.startswith(PIN_PREFIX) for r in record.layerRecords()
    )
    return ThemeInfo(name, [lyr.name() for lyr in layers], pinned, missing)


def _drop_pins(name: str) -> None:
    from qgis.core import QgsProject

    pin = PIN_PREFIX + name
    for lyr in QgsProject.instance().mapLayers().values():
        manager = lyr.styleManager()
        if manager is not None and pin in manager.styles():
            if manager.currentStyle() == pin:
                manager.setCurrentStyle(next(s for s in manager.styles() if s != pin))
            manager.removeStyle(pin)


def _manager() -> Any:
    from qgis.core import QgsProject

    return QgsProject.instance().bookmarkManager()


def _bookmark_names() -> str:
    return ", ".join(b.name() for b in _manager().bookmarks())


def _bookmark_info(b: Any) -> BookmarkInfo:
    ext = b.extent()
    return BookmarkInfo(
        b.name(), b.group(), ext.crs().authid(),
        {"xmin": ext.xMinimum(), "ymin": ext.yMinimum(), "xmax": ext.xMaximum(),
         "ymax": ext.yMaximum()},
    )  # fmt: skip


def _extent_and_crs(extent: dict[str, Any] | str) -> tuple[Any, Any]:
    from qgis.core import QgsProject, QgsRectangle

    from orogen_qgis.toolsets.project import parse_crs

    if isinstance(extent, str):
        layer = resolve_layer(extent)
        return QgsRectangle(layer.extent()), layer.crs()
    try:
        rect = QgsRectangle(
            float(extent["xmin"]),
            float(extent["ymin"]),
            float(extent["xmax"]),
            float(extent["ymax"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ToolError(
            "extent needs numeric xmin, ymin, xmax and ymax.", code="invalid_arguments"
        ) from exc
    if rect.isEmpty():
        raise ToolError(
            "The extent is empty (xmax <= xmin or ymax <= ymin).", code="invalid_arguments"
        )
    crs = parse_crs(str(extent["crs"])) if extent.get("crs") else QgsProject.instance().crs()
    if not crs.isValid():
        raise ToolError("Give the extent's crs (the project has none).", code="invalid_arguments")
    return rect, crs


def _dirty() -> None:
    from qgis.core import QgsProject

    QgsProject.instance().setDirty(True)
