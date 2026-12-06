#!/usr/bin/env bash
# Build dist/cap-power_<version>_arm64.deb.
# Needs: dpkg-deb, cmake, ninja, aarch64-linux-gnu-gcc/g++ (Debian/Ubuntu: gcc-aarch64-linux-gnu g++-aarch64-linux-gnu)
#   LVGL_DIR=/path/to/lvgl-v9.5.0   use a local LVGL checkout instead of downloading it
#   APP_BIN=/path/to/cap-power-app  use a prebuilt app binary (e.g. built natively on the device)
set -euo pipefail
cd "$(dirname "$0")"
VER=$(sed -n 's/^Version: //p' DEBIAN/control)
if [[ -z ${APP_BIN:-} ]]; then
  cmake -S app -B build/arm64 -G Ninja -DCMAKE_BUILD_TYPE=Release \
        -DCMAKE_TOOLCHAIN_FILE="$PWD/app/aarch64.cmake" ${LVGL_DIR:+-DLVGL_DIR="$LVGL_DIR"} >/dev/null
  ninja -C build/arm64 cap-power-app
  aarch64-linux-gnu-strip build/arm64/cap-power-app
  APP_BIN=build/arm64/cap-power-app
fi
STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT
cp -a pkg/. "$STAGE/"
cp -a DEBIAN "$STAGE/DEBIAN"
install -m 755 "$APP_BIN" "$STAGE/usr/bin/cap-power-app"
find "$STAGE" -name __pycache__ -prune -exec rm -rf {} +
find "$STAGE" -type d -exec chmod 755 {} +
find "$STAGE" -type f ! -path '*/usr/bin/cap-power-app' -exec chmod 644 {} +
chmod 755 "$STAGE"/DEBIAN/{postinst,prerm,postrm} "$STAGE"/usr/bin/cap-power \
          "$STAGE"/usr/lib/cap-power/capd.py "$STAGE"/usr/lib/cap-power/gpsd-device-hook
mkdir -p dist
dpkg-deb --root-owner-group -Zxz --build "$STAGE" "dist/cap-power_${VER}_arm64.deb"
echo "built dist/cap-power_${VER}_arm64.deb"
