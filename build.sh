#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
set -eo pipefail

usage='Usage: [PENGUIN_BUILD_VARIANT=eng|userdebug|user] bash .repo/local_manifests/build.sh [coral|flame] [rom-build options]'
# The device is optional and defaults to coral, like the other Coral manifests.
case "${1:-}" in
    coral|flame) device=$1; shift ;;
    ''|-*) device=coral ;;
    *) echo "$usage" >&2; exit 2 ;;
esac

# PENGUIN_BUILD_VARIANT=eng|userdebug|user picks the lunch variant, as VOLTAGE_BUILD_VARIANT does on
# the other ROMs. An explicit -t/--build-type on the command line still wins. eng gives root adb
# without authorization and keeps a failed boot up for adb instead of rebooting (see
# CORAL_ENG_BUILD.md). Never publish an eng build.
variant_args=()
case "${PENGUIN_BUILD_VARIANT:-}" in
    '') ;;
    eng|userdebug|user) variant_args=(-t "$PENGUIN_BUILD_VARIANT") ;;
    *) echo "PENGUIN_BUILD_VARIANT must be eng, userdebug or user. $usage" >&2; exit 2 ;;
esac

if [[ -n "${PENGUIN_CORAL_ADB_PUBKEY:-}" ]]; then
    if [[ "$device" != "coral" ]]; then
        echo 'PENGUIN_CORAL_ADB_PUBKEY is only supported for Coral.' >&2
        exit 2
    fi
    python3 - "$PENGUIN_CORAL_ADB_PUBKEY" <<'PY'
import base64
from pathlib import Path
import sys

try:
    line, = Path(sys.argv[1]).read_bytes().splitlines()
    key = base64.b64decode(line.split(maxsplit=1)[0], validate=True)
    if len(key) != 524 or int.from_bytes(key[:4], "little") != 64:
        raise ValueError
except (IndexError, OSError, ValueError):
    sys.exit("PENGUIN_CORAL_ADB_PUBKEY must point to the host's Android adbkey.pub.")
PY
fi

# PENGUIN_BUILD_DRY_RUN=1 prints the rom-build.sh command this script would run and stops.
if [[ "${PENGUIN_BUILD_DRY_RUN:-}" == 1 ]]; then
    printf 'bash ./rom-build.sh'
    printf ' %q' "$device" "${variant_args[@]}" "$@"
    printf '\n'
    exit 0
fi

if [[ ! -f "device/google/coral/aospa_$device.mk" || ! -f rom-build.sh ]]; then
    echo "Run repo sync with the $device manifest, then run this script from the ROM source root." >&2
    exit 1
fi

setup_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

# Fail fast if the pinned kernel compiler is missing. PenguinOS does not
# populate the LineageOS LLVM_AOSP_PREBUILTS_VERSION environment default.
kernel_clang_version=$(sed -nE 's/^[[:space:]]*TARGET_KERNEL_CLANG_VERSION[[:space:]]*:?=[[:space:]]*([^[:space:]#]+).*/\1/p' device/google/coral/BoardConfig-common.mk | head -n 1)
kernel_clang="prebuilts/clang/host/linux-x86/clang-${kernel_clang_version}/bin/clang"
if [[ -z "$kernel_clang_version" || ! -x "$kernel_clang" ]] || ! "$kernel_clang" --version >/dev/null 2>&1; then
    echo "Floral kernel Clang prebuilt missing or unusable: $kernel_clang" >&2
    echo "Sync prebuilts/clang/host/linux-x86 or verify TARGET_KERNEL_CLANG_VERSION." >&2
    exit 1
fi

git -C "vendor/google/$device" lfs pull
git -C kernel/google/msm-4.14 submodule update --init --recursive
python3 "$setup_dir/tools/prepare.py" "$device"
# Source changes that remove VINTF modules do not always delete previously
# installed fragments in an incremental output tree. If remnants of the old
# Coral radio/QTI power providers remain, discard them and repackage target-files.
# The build must still fail if either HAL is selected again by the current sources.
if [[ "$device" == "coral" ]]; then
    product_out="out/target/product/coral"
    target_files="$product_out/obj/PACKAGING/target_files_intermediates/aospa_coral-target_files"
    radio_fragment="etc/vintf/manifest/vendor.qti.hardware.radio.atcmdfwd@1.0.xml"
    power_fragment="etc/vintf/manifest/power-v6.xml"
    if [[ -e "$product_out/system_ext/$radio_fragment" \
       || -e "$product_out/vendor/$power_fragment" \
       || -e "$target_files/SYSTEM_EXT/$radio_fragment" \
       || -e "$target_files/VENDOR/$power_fragment" ]]; then
        echo "Cleaning stale Coral radio/Power HAL VINTF fragments from incremental output"
        rm -f "$product_out/system_ext/$radio_fragment" "$product_out/vendor/$power_fragment"
        rm -rf "$target_files"
        rm -f "$product_out/aospa_coral-ota.zip" "$product_out/ota_metadata"
    fi
fi

# Kernel headers_install is required for qti_kernel_headers when Soong only
# has the generator dummy dependency. Verify the real headers before compiling.
if [[ "$device" == "coral" ]]; then
    python3 "$setup_dir/tools/kernel_uapi.py"
fi

exec bash ./rom-build.sh "$device" "${variant_args[@]}" "$@"
