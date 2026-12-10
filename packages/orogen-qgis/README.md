# orogen-qgis

The Orogen QGIS host: tools implemented on PyQGIS, served over the Orogen Host Protocol.
GPL-2.0-or-later, like QGIS. Runs inside QGIS's own Python with no third-party dependencies.

- `python -m orogen_qgis.headless`: headless host on stdin/stdout (started by `orogen serve`).
- `orogen_qgis.toolsets`: `project`, `layers` (more to come).
- `qgis_plugin/`: QGIS Desktop plugin (live mode, Phase 9).
