#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Check the Coral boot files and partition metadata before flashing."""

import argparse
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import struct
import sys
from zipfile import BadZipFile, Path as ZipPath, ZipFile


SLOT_BYTES = 4873781248
DYNAMIC_PARTITIONS = ("system", "system_ext", "vendor", "product")
FACEID_LOCK = Path("vendor/hecker/floral/faceid/prebuilts.lock.json")
KEYMASTER_FILES = {
    "bin/hw/android.hardware.keymaster@4.1-service.citadel":
        "proprietary/vendor/bin/hw/android.hardware.keymaster@4.1-service.citadel",
    "lib64/android.hardware.keymaster@4.1-impl.nos.so":
        "proprietary/vendor/lib64/android.hardware.keymaster@4.1-impl.nos.so",
    "lib64/libcrypto-v33.so": "proprietary/compat/libcrypto-v33.so",
}


def properties(entry):
    lines = entry.read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line and not line.startswith("#"))


def check(condition, reason):
    if not condition:
        raise ValueError(reason)


def file_size(entry):
    if isinstance(entry, Path):
        return entry.stat().st_size
    return entry.root.getinfo(entry.at).file_size


def partition_image_size(target, name):
    entry = target / f"IMAGES/{name}.img"
    with entry.open("rb") as image:
        header = image.read(28)
    check(header, f"Empty {name} image")
    if header[:4] != b"\x3a\xff\x26\xed":
        return file_size(entry)
    check(len(header) == 28, f"Truncated sparse {name} image")
    block_size, blocks = struct.unpack_from("<II", header, 12)
    check(block_size > 0 and blocks > 0, f"Invalid sparse size for {name}")
    return block_size * blocks


def verify_keymaster(target):
    lock = json.loads(FACEID_LOCK.read_text())
    hashes = {entry["destination"]: entry["sha256"] for entry in lock["artifacts"]}
    for path, reference in KEYMASTER_FILES.items():
        digest = hashlib.sha256((target / f"VENDOR/{path}").read_bytes()).hexdigest()
        check(digest == hashes[reference], f"Vendor {path} differs from the pinned Citadel build")
    service = (target / "VENDOR/etc/init/floral-faceid-citadel.rc").read_text(encoding="utf-8").splitlines()
    check("    override" in service and "    user hsm" in service and "    group hsm drmrpc" in service,
          "Missing Citadel init service settings")


def verify_boot_images(target):
    entry = target / "IMAGES/boot.img"
    boot_size = file_size(entry)
    check(boot_size <= 64 * 1024 * 1024, "Boot image exceeds 64 MiB")
    with entry.open("rb") as boot:
        header = boot.read(1660)
        check(len(header) == 1660 and header[:8] == b"ANDROID!", "Invalid boot image header")
        page_size, version = struct.unpack_from("<II", header, 36)
        check((page_size, version) == (4096, 2), "Coral boot image needs v2 and 4096-byte pages")
        kernel, ramdisk, second = struct.unpack_from("<I4xI4xI", header, 8)
        recovery_dtbo = struct.unpack_from("<I", header, 1632)[0]
        dtb = struct.unpack_from("<I", header, 1648)[0]
        check(kernel and ramdisk and dtb, "Boot image is missing its kernel, ramdisk or DTB")
        dtb_offset = page_size + sum((size + page_size - 1) // page_size * page_size
                                     for size in (kernel, ramdisk, second, recovery_dtbo))
        check(dtb_offset + dtb <= boot_size, "Truncated boot image DTB")
        boot.seek(dtb_offset)
        check(boot.read(4) == b"\xd0\x0d\xfe\xed", "Boot image has an invalid DTB")
    dtbo = target / "IMAGES/dtbo.img"
    with dtbo.open("rb") as image:
        check(file_size(dtbo) <= 8 * 1024 * 1024 and
              image.read(4) == b"\xd7\xb7\xab\x1e", "Invalid Coral DTBO image")
    for image in ("vbmeta", "vbmeta_system"):
        with (target / f"IMAGES/{image}.img").open("rb") as vbmeta:
            check(vbmeta.read(4) == b"AVB0", f"Invalid {image} image")


def verify_boot_hold(target, product_props):
    """Check the private engineering boot-failure hold (PENGUIN_HOLD_BOOT_FAILURE)."""
    system_props = properties(target / "SYSTEM/build.prop")
    # Partitioned build props only carry ro.system.build.type; older trees also set ro.build.type.
    build_type = system_props.get("ro.system.build.type") or system_props.get("ro.build.type")
    check(build_type in ("eng", "userdebug"),
          f"The boot-failure hold needs an eng or userdebug build, this one is {build_type!r}")
    check(product_props.get("ro.penguinos.hold_boot_failure") == "1",
          "Missing ro.penguinos.hold_boot_failure=1 in the product properties")
    check(product_props.get("ro.logd.size") == "4M", "Missing the 4M logd buffer")
    hold = target / "SYSTEM/etc/init/penguin-boot-failure-hold.rc"
    check(hold.is_file(), "Missing boot-failure hold init script")
    hold_rc = hold.read_text(encoding="utf-8")
    check("on early-init && property:ro.debuggable=1 && "
          "property:ro.penguinos.hold_boot_failure=1" in hold_rc and
          "PENGUIN_BOOT_STAGE: boot-failure hold armed" in hold_rc and
          "setprop init.svc_debug.no_fatal.lmkd true" in hold_rc,
          "Boot-failure hold init script is incomplete")
    init = target / "SYSTEM/bin/init"
    check(init.is_file() and b"PENGUIN_BOOT_HOLD" in init.read_bytes(),
          "init was built without the boot-failure hold patch (system/core)")
    check(b"giving up waiting for property" in init.read_bytes(),
          "init was built without the boot-stall breaker patch (system/core)")
    return build_type


def verify(product_out, debug_adb, boot_hold=False):
    target_files = product_out / "obj/PACKAGING/target_files_intermediates/aospa_coral-target_files"
    with ExitStack() as stack:
        # otapackage consumes the directory. target-files-package also creates a zip.
        target = target_files
        if not target_files.is_dir():
            target = ZipPath(stack.enter_context(ZipFile(target_files.with_suffix(".zip"))))
        partitions = properties(target / "META/dynamic_partitions_info.txt")
        misc = properties(target / "META/misc_info.txt")
        timestamp = properties(target / "SYSTEM/build.prop")["ro.build.date.utc"]
        check(misc.get("ab_update") == "true", "Build must use A/B updates")
        check(partitions.get("virtual_ab") != "true", "Virtual A/B is enabled")
        check(partitions.get("super_partition_size") == "9755951104", "Unexpected Coral super size")
        check(partitions.get("super_google_dynamic_partitions_group_size") == str(SLOT_BYTES),
              "Unexpected Coral slot size")
        check(set(partitions.get("dynamic_partition_list", "").split()) ==
              set(DYNAMIC_PARTITIONS), "Unexpected dynamic partition list")
        check(int(misc.get("product_reserved_size") or 0) == 0,
              "Legacy /product reserve is enabled")
        sizes = {name: partition_image_size(target, name) for name in DYNAMIC_PARTITIONS}
        total = sum(sizes.values())
        check(total <= SLOT_BYTES, f"Images need {total:,} bytes, slot holds {SLOT_BYTES:,}: {sizes}")
        product_props = properties(target / "PRODUCT/etc/build.prop")
        check(product_props.get("ro.bpf.kver_override") == "5.10.239",
              "Missing Coral BPF compatibility property")
        if debug_adb:
            vendor_props = properties(target / "VENDOR/build.prop")
            check(product_props.get("ro.adb.secure") == "0" and
                  vendor_props.get("ro.vendor.penguinos.coral_early_adb") == "true",
                  "Expected the private development ADB properties")
            check((target / "SYSTEM/etc/init/pixelos-boot-capture.rc").is_file(),
                  "Missing Coral boot capture service")
            hold = target / "SYSTEM/etc/init/penguin-bootloop-hold.rc"
            check(hold.is_file(), "Missing debug userspace bootloop hold service")
            hold_rc = hold.read_text(encoding="utf-8")
            check("init.svc_debug.no_fatal.zygote true" in hold_rc and
                  "persist.sys.disable_rescue true" in hold_rc,
                  "Bootloop hold service is incomplete")
            check("setprop service.adb.root 1" in hold_rc and
                  "setprop sys.usb.config adb" in hold_rc,
                  "Private diagnostic ADB is not configured for root and USB")
            capture_rc = (target / "SYSTEM/etc/init/pixelos-boot-capture.rc").read_text(
                encoding="utf-8")
            check("PENGUIN_BOOT_STAGE: second-stage early-init" in capture_rc and
                  "PENGUIN_BOOT_STAGE: post-fs" in capture_rc,
                  "Missing early diagnostic stage breadcrumbs")
            capture_script = target / "SYSTEM/etc/pixelos/boot_capture.sh"
            check(capture_script.is_file() and
                  "previous-$name" in capture_script.read_text(encoding="utf-8"),
                  "Missing previous-attempt boot capture preservation")
            usb_rc = (target / "VENDOR/etc/init/hw/init.msmnile.usb.rc").read_text(
                encoding="utf-8")
            check("setprop sys.usb.configfs 2" not in usb_rc and
                  "setprop sys.usb.configfs 1" in usb_rc and
                  "setprop sys.usb.config adb" in usb_rc and
                  "on post-fs && property:ro.vendor.penguinos.coral_early_adb=true" in usb_rc,
                  "Coral USB ADB startup is not the fixed diagnostic version")

        if boot_hold:
            held_build_type = verify_boot_hold(target, product_props)
            print(f"Boot-failure hold is armed in this {held_build_type} build")

        fstab = (target / "BOOT/RAMDISK/first_stage_ramdisk/fstab.sm8150").read_text(encoding="utf-8")
        mounts = {fields[1] for line in fstab.splitlines() if (fields := line.split()) and
                  not fields[0].startswith("#") and len(fields) >= 5 and
                  "first_stage_mount" in fields[4].split(",")}
        check({"/system", "/system_ext", "/vendor", "/product", "/metadata"} <= mounts,
              "Incomplete first-stage ramdisk fstab")

        # Check AVB's actual first-stage descriptor ownership. Product is listed
        # in BOARD_AVB_VBMETA_SYSTEM alongside system and system_ext; the
        # unqualified 'avb' flag incorrectly resolves via the top-level vbmeta.
        mount_flags = {
            parts[1]: set(parts[4].split(","))
            for line in fstab.splitlines()
            if (parts := line.split()) and not parts[0].startswith("#") and len(parts) >= 5
        }
        for partition in ("/system", "/system_ext", "/product"):
            check("avb=vbmeta_system" in mount_flags.get(partition, set()),
                  f"Invalid AVB descriptor source for {partition}")
        check("avb=vbmeta" in mount_flags.get("/vendor", set()),
              "Invalid vendor AVB descriptor source")

        verify_boot_images(target)
        verify_keymaster(target)

    with ZipFile(product_out / "aospa_coral-ota.zip") as ota:
        metadata = properties(ZipPath(ota) / "META-INF/com/android/metadata")
        check(metadata.get("ota-type") == "AB" and metadata.get("pre-device") == "coral",
              "OTA must target Coral and use A/B")
        check(metadata.get("post-timestamp") == timestamp, "OTA and target-files builds differ")
        check("pre-build" not in metadata, "OTA must have a full payload")
        with ota.open("payload.bin") as payload:
            header = payload.read(24)
            check(len(header) == 24 and header[:4] == b"CrAU", "Invalid OTA payload header")
            version, manifest_size, signature_size = struct.unpack_from(">QQI", header, 4)
            check(version == 2 and manifest_size > 0 and
                  24 + manifest_size + signature_size < ota.getinfo("payload.bin").file_size,
                  "Invalid OTA payload version or size")
    print(f"Coral dynamic images occupy {total:,} of {SLOT_BYTES:,} bytes in one slot")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("product_out", type=Path)
    parser.add_argument("--debug-adb", action="store_true", help="Require private USB ADB settings")
    parser.add_argument("--boot-hold", action="store_true",
                        help="Require the private eng boot-failure hold (no automatic reboot)")
    args = parser.parse_args()
    try:
        verify(args.product_out, args.debug_adb, args.boot_hold)
    except (BadZipFile, KeyError, OSError, ValueError) as error:
        sys.exit(f"Coral boot files: {error}")
    print(f"Checked Coral boot images and full A/B OTA in {args.product_out}")
