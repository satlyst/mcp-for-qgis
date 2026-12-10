#!/usr/bin/env bash
# Install the current QGIS LTR from the official qgis.org apt repository (Ubuntu/Debian).
#
# Usage:  sudo scripts/dev/install-qgis-ubuntu.sh [ltr|latest]
#   ltr     (default) https://qgis.org/ubuntu-ltr  - long-term release
#   latest            https://qgis.org/ubuntu      - latest release
#
# Follows https://qgis.org/resources/installation-guide/#debian--ubuntu
set -euo pipefail

CHANNEL="${1:-ltr}"
case "$CHANNEL" in
  ltr)    REPO_URL="https://qgis.org/ubuntu-ltr" ;;
  latest) REPO_URL="https://qgis.org/ubuntu" ;;
  *) echo "unknown channel: $CHANNEL (use ltr|latest)" >&2; exit 2 ;;
esac

if [[ $EUID -ne 0 ]]; then
  echo "run as root: sudo $0 $*" >&2
  exit 1
fi

. /etc/os-release
CODENAME="${VERSION_CODENAME:?cannot detect distro codename}"
ARCH="$(dpkg --print-architecture)"
KEYRING=/etc/apt/keyrings/qgis-archive-keyring.gpg

echo ">> Installing prerequisites"
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq gnupg software-properties-common ca-certificates wget

echo ">> Installing qgis.org signing key -> $KEYRING"
install -d -m 0755 /etc/apt/keyrings
wget -qO "$KEYRING" https://download.qgis.org/downloads/qgis-archive-keyring.gpg

echo ">> Writing /etc/apt/sources.list.d/qgis.sources ($REPO_URL, $CODENAME)"
cat > /etc/apt/sources.list.d/qgis.sources <<EOF
Types: deb deb-src
URIs: ${REPO_URL}
Suites: ${CODENAME}
Architectures: ${ARCH}
Components: main
Signed-By: ${KEYRING}
EOF

echo ">> Installing QGIS"
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y qgis python3-qgis qgis-plugin-grass

echo ">> Installed:"
dpkg-query -W -f='${Package} ${Version}\n' qgis python3-qgis qgis-plugin-grass
