#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Only eng builds may include the logger_app sepolicy directory.

hardware/google/pixel adds wifi_diagnostic, wifi_sniffer and wifi_perf_diag to the vendor
sepolicy on eng builds of non-aosp products. wifi_diagnostic/logger_app.te extends the
logger_app domain from a directory that Coral has to include itself, or vendor sepolicy fails
with "unknown type logger_app". userdebug and user must not get it: logger_app also uses
vendor_wifi_perf_diag_prop, which only exists while wifi_perf_diag is included.

Run from the synced ROM root:
  python3 -m unittest discover -s .repo/local_manifests/tests -p 'test_penguin_eng_sepolicy.py' -v
"""
from pathlib import Path
import re
import subprocess
import unittest

MK = Path("device/google/coral/sepolicy/coral-sepolicy.mk")
PIXEL_COMMON = Path("hardware/google/pixel/common/pixel-common-device.mk")
LOGGER_APP = "hardware/google/pixel-sepolicy/logger_app"
PIXEL_WIDE = (
    "hardware/google/pixel-sepolicy/confirmationui_hal",
    "hardware/google/pixel-sepolicy/powerstats",
    "hardware/google/pixel-sepolicy/ramdump/common",
)


class LoggerAppSePolicyTest(unittest.TestCase):
    def vendor_dirs(self, variant, product):
        # Evaluate the makefile as the build does, minus the includes of other repositories.
        lines = [line for line in MK.read_text().splitlines() if not line.startswith("include ")]
        source = "\n".join(lines) + "\nall:\n\t@printf '%s\\n' $(BOARD_VENDOR_SEPOLICY_DIRS)\n"
        result = subprocess.run(
            ["make", "--no-print-directory", "-f", "-",
             f"TARGET_BUILD_VARIANT={variant}", f"TARGET_PRODUCT={product}"],
            input=source, text=True, capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.split()

    def test_eng_on_a_non_aosp_product_includes_logger_app_once(self):
        dirs = self.vendor_dirs("eng", "aospa_coral")
        self.assertEqual(dirs.count(LOGGER_APP), 1)

    def test_userdebug_and_user_do_not_include_it(self):
        for variant in ("userdebug", "user"):
            with self.subTest(variant=variant):
                self.assertNotIn(LOGGER_APP, self.vendor_dirs(variant, "aospa_coral"))

    def test_aosp_products_do_not_include_it(self):
        # hardware/google/pixel adds none of the wifi directories for aosp_* products.
        self.assertNotIn(LOGGER_APP, self.vendor_dirs("eng", "aosp_coral"))

    def test_the_other_pixel_wide_directories_stay_in_every_variant(self):
        for variant in ("eng", "userdebug", "user"):
            dirs = self.vendor_dirs(variant, "aospa_coral")
            for directory in PIXEL_WIDE:
                with self.subTest(variant=variant, directory=directory):
                    self.assertEqual(dirs.count(directory), 1)

    def test_condition_mirrors_pixel_common_when_the_tree_is_synced(self):
        if not PIXEL_COMMON.is_file():
            self.skipTest(f"Needs synced {PIXEL_COMMON}")
        text = re.sub(r"\s+", "", PIXEL_COMMON.read_text())
        wifi = text.index("hardware/google/pixel-sepolicy/wifi_diagnostic")
        eng = text.rindex("ifneq(,$(filtereng,$(TARGET_BUILD_VARIANT)))", 0, wifi)
        self.assertIn("ifeq(,$(filteraosp_%,$(TARGET_PRODUCT)))", text[eng:wifi])
        # No endif closes either condition between them and the wifi directories.
        self.assertNotIn("endif", text[eng:wifi])


if __name__ == "__main__":
    unittest.main()
