# Docker

`Dockerfile.dev` builds a development and CI image on the official `qgis/qgis` image.
Pick the QGIS version with `--build-arg QGIS_TAG=3.40|3.44|latest`. The CI integration
matrix uses the same images directly.
