# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""A protocol-correct host with no QGIS, for server tests. Run as a script."""

from __future__ import annotations

import os
import sys
import time
import uuid
from dataclasses import dataclass
from typing import Any, ClassVar, Literal

from mcp_for_qgis_protocol import (
    CallContext,
    Severity,
    ToolError,
    ToolRegistry,
    ToolResult,
    Toolset,
    tool,
)
from mcp_for_qgis_protocol.dispatcher import HostDispatcher, serve_stream


@dataclass
class Point:
    """A point.

    Args:
        x: Easting.
        y: Northing.
    """

    x: float
    y: float


class Demo(Toolset):
    name = "demo"
    description = "Demo tools for tests."

    @tool(read_only=True)
    def picture(self, path: str | None = None, overwrite: bool = False) -> dict[str, Any]:
        """A read-only tool that writes a file when given a path (like map.render).

        Args:
            path: Where to save the picture.
            overwrite: Replace an existing file.
        """
        return {"saved": path, "overwrite": overwrite}

    @tool(read_only=True, idempotent=True)
    def info(self) -> dict[str, int]:
        """Project info stand-in."""
        return {"layer_count": 0}

    @tool(read_only=True)
    def slope(self, units: Literal["degrees", "meters"] = "meters") -> ToolResult[dict[str, float]]:
        """Compute slope (fake).

        Args:
            units: CRS units of the input.
        """
        result: ToolResult[dict[str, float]] = ToolResult(data={"max_slope": 89.9})
        if units == "degrees":
            result.warn("geographic_crs", "Slope on degrees is wrong.", Severity.CRITICAL)
        return result

    @tool(destructive=True)
    def erase(self, name: str) -> dict[str, str]:
        """Pretend to delete something (a harmless destructive tool for permission tests).

        Args:
            name: What to delete.
        """
        return {"erased": name}

    @tool(read_only=True, open_world=True)
    def fetch(self, url: str) -> dict[str, str]:
        """Pretend to download (a harmless open-world tool).

        Args:
            url: Address.
        """
        return {"fetched": url}

    @tool(destructive=True)
    def crash(self) -> None:
        """Kill the host process."""
        sys.stdout.flush()
        os._exit(3)

    @tool(read_only=True)
    def sleep(self, seconds: float, ctx: CallContext) -> dict[str, float]:
        """Sleep, reporting progress.

        Args:
            seconds: How long.
        """
        ctx.report_progress(0, seconds, "sleeping")
        time.sleep(seconds)
        return {"slept": seconds}

    @tool(read_only=True)
    def fail(self) -> None:
        """Raise a tool error."""
        raise ToolError("Layer missing.", code="not_found", hint="Load it first.")

    @tool(read_only=True, idempotent=True)
    def point(self, lie: bool = False) -> Point:
        """A dataclass result (it has an output schema).

        Args:
            lie: Return a key the schema does not allow.
        """
        if lie:
            return {"x": 1.0, "y": 2.0, "z": 3.0}  # type: ignore[return-value]
        return Point(1.0, 2.0)

    @tool(read_only=True)
    def noisy(self) -> dict[str, bool]:
        """Write garbage to stderr."""
        print("some library chatter", file=sys.stderr, flush=True)
        return {"ok": True}


class Layers(Toolset):
    name = "layers"
    description = "Layer tools."

    loaded: ClassVar[list[str]] = ["dem"]

    @tool(read_only=True)
    def list(self) -> list[str]:
        """List layers."""
        return list(self.loaded)

    @tool(destructive=False)
    def add(self, source: str, name: str | None = None) -> dict[str, str]:
        """Add a layer from a file.

        Args:
            source: Absolute path.
            name: Layer name.
        """
        stem = os.path.splitext(os.path.basename(source))[0]
        if (name or stem) not in self.loaded:
            self.loaded.append(name or stem)
        if name is None:
            return {"added": source}
        with open(os.environ.get("FAKE_HOST_LOG", os.devnull), "a") as log:
            log.write(f"layers.add {name} {source}\n")
        return {"added": source, "id": f"{name}_id", "name": name}


class Project(Toolset):
    name = "project"
    description = "Project tools."

    @tool(destructive=False)
    def set_crs(self, crs: str, ellipsoid: str | None = None) -> dict[str, str | None]:
        """Set the project CRS.

        Args:
            crs: CRS id.
            ellipsoid: Ellipsoid acronym.
        """
        return {"crs": crs, "ellipsoid": ellipsoid}


class Processing(Toolset):
    """Mimics processing.plan / processing.run closely enough to drive the job engine.

    ``parameters``: ``SECONDS`` (run time), ``FAIL`` (raise), ``MEMORY`` (not portable),
    ``OUTPUT`` (absolute path; default: <output_dir>/OUTPUT.txt), ``BAD`` (invalid).
    """

    name = "processing"
    description = "Fake processing."

    @tool(read_only=True)
    def plan(
        self,
        algorithm: str,
        parameters: dict[str, Any],
        *,
        output_dir: str | None = None,
        output_names: dict[str, str] | None = None,
        overwrite: bool = False,
    ) -> ToolResult[dict[str, Any]]:
        """Plan a fake run.

        Args:
            algorithm: Algorithm id.
            parameters: Parameters.
            output_dir: Folder for temporary outputs.
            output_names: Layer names.
            overwrite: Allow replacing files.
        """
        if "BAD" in parameters:
            raise ToolError("Invalid parameters: BAD is not a parameter.", code="invalid_arguments")
        final = parameters.get("OUTPUT") or os.path.join(output_dir or "/tmp", "OUTPUT.txt")
        if os.path.exists(final) and not overwrite:
            raise ToolError(f"'{final}' already exists.", code="already_exists")
        staging = os.path.join(os.path.dirname(final), ".mcp-for-qgis-" + uuid.uuid4().hex[:8])
        staged = os.path.join(staging, os.path.basename(final))
        result: ToolResult[dict[str, Any]] = ToolResult(
            data={
                "algorithm": algorithm,
                "parameters": {**parameters, "OUTPUT": staged},
                "outputs": [
                    {
                        "name": "OUTPUT",
                        "final": final,
                        "staged": staged,
                        "layer_name": (output_names or {}).get("OUTPUT", "result"),
                        "temporary": "OUTPUT" not in parameters,
                    }
                ],
                "staging_dirs": [staging],
                "project_crs": "EPSG:32644",
                "ellipsoid": "EPSG:7030",
                "portable": "MEMORY" not in parameters,
                "reason": "INPUT is an in-memory layer" if "MEMORY" in parameters else None,
                "token": "plan-" + uuid.uuid4().hex[:8] if "OUTPUT" in parameters else None,
            }
        )
        result.warn("distance_in_degrees", "Planned in degrees.", Severity.CRITICAL)
        return result

    @tool(destructive=False)
    def finish(self, token: str, *, job_id: str | None = None) -> dict[str, Any]:
        """Log a finished plan's files.

        Args:
            token: Plan token.
            job_id: Job id.
        """
        if not token.startswith("plan-"):
            raise ToolError("No plan with this token.", code="not_found")
        return {"files": [], "job_id": job_id}

    @tool(destructive=False)
    def run(
        self,
        algorithm: str,
        parameters: dict[str, Any],
        ctx: CallContext,
        *,
        add_to_project: bool = True,
        output_names: dict[str, str] | None = None,
        overwrite: bool = False,
    ) -> ToolResult[dict[str, Any]]:
        """Run a fake algorithm.

        Args:
            algorithm: Algorithm id.
            parameters: Parameters.
            add_to_project: Add outputs.
            output_names: Layer names.
            overwrite: Allow replacing files.
        """
        if parameters.get("CHILD"):  # like GRASS: the real work happens in a subprocess
            import subprocess
            import tempfile

            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            marker = os.path.join(tempfile.gettempdir(), "scratch.txt")
            with open(marker, "w") as fh:
                fh.write(str(child.pid))
            with open(str(parameters["CHILD"]), "w") as fh:
                fh.write(f"{child.pid} {marker}")
        seconds = float(parameters.get("SECONDS", 0))
        steps = 10
        for i in range(steps):
            ctx.report_progress(100.0 * i / steps, 100.0, "working")
            time.sleep(seconds / steps)
        if parameters.get("FAIL"):
            raise ToolError(f"{algorithm} failed.", code="algorithm_failed")
        out = str(parameters.get("OUTPUT", ""))
        if out and not out.startswith("memory"):
            with open(out, "w") as fh:
                fh.write("data")
            with open(out + ".aux.xml", "w") as fh:
                fh.write("<aux/>")
        result: ToolResult[dict[str, Any]] = ToolResult(
            data={
                "algorithm": algorithm,
                "outputs": [{"name": "OUTPUT", "kind": "vector", "value": out}],
                "foreground": "MEMORY" in parameters,
            }
        )
        result.warn("empty_output", "Output has 0 features.", Severity.WARNING)
        return result


def _journal() -> Any:
    """Like the real changes log: every non-read-only call gets this host's next change id."""
    seq = iter(range(1, 1_000_000))

    def middleware(spec: Any, arguments: dict[str, Any], call_next: Any) -> dict[str, Any]:
        result = call_next()
        if not spec.read_only and not result.get("is_error"):
            name = os.environ.get("FAKE_HOST_ROLE", "host")
            result["change"] = {"id": f"c{next(seq)}", "revertable": True,
                                "changes": [f"{name}: {spec.qualified_name}"]}  # fmt: skip
        return result

    return middleware


def main() -> None:
    if os.environ.get("FAKE_HOST_FAIL_START"):
        print("cannot import qgis.core", file=sys.stderr)
        sys.exit(1)
    reg = ToolRegistry()
    reg.register(Demo())
    reg.register(Layers())
    reg.register(Project())
    reg.register(Processing())
    if os.environ.get("FAKE_HOST_JOURNAL"):
        reg.add_middleware(_journal())
    disp = HostDispatcher(reg, {"name": "fake-host", "mode": "test", "qgis_version": "0"})
    serve_stream(disp, sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    main()
