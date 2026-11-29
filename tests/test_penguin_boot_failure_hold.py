#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the private engineering boot-failure hold and eng build entry point.

Run from the synced ROM root:
  python3 -m unittest discover -s .repo/local_manifests/tests -p 'test_penguin_boot_failure_hold.py' -v
"""
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import verify_coral_boot  # noqa: E402

DEVICE = Path("device/google/coral")
FRAGMENT = DEVICE / "debugging/boot_failure_hold.mk"
HOLD_RC = DEVICE / "debugging/boot_failure_hold.rc"
CORAL = DEVICE / "aospa_coral.mk"
PRODUCTS = DEVICE / "AndroidProducts.mk"
LOCAL = Path(".repo/local_manifests")
BUILD = LOCAL / "build.sh"
PREPARE = LOCAL / "tools/prepare.py"
PATCH = LOCAL / "patches/penguin-init-boot-failure-hold.patch"
HOLD_PROP = "ro.penguinos.hold_boot_failure"
RC_TARGET = "system/etc/init/penguin-boot-failure-hold.rc"


class BootFailureHoldMakefileTest(unittest.TestCase):
    def evaluate(self, variant, mode=None, inherited=()):
        source = "PRODUCT_PRODUCT_PROPERTIES := " + " ".join(inherited) + "\n"
        source += "include " + str(FRAGMENT) + "\n"
        source += ('all:\n\t@printf "P %s\\n" $(PRODUCT_PRODUCT_PROPERTIES)\n'
                   '\t@printf "C %s\\n" $(PRODUCT_COPY_FILES)\n'
                   '\t@printf "A %s\\n" $(PRODUCT_ARTIFACT_PATH_REQUIREMENT_ALLOWED_LIST)\n')
        env = os.environ.copy()
        env.pop("PENGUIN_HOLD_BOOT_FAILURE", None)
        if mode is not None:
            env["PENGUIN_HOLD_BOOT_FAILURE"] = mode
        return subprocess.run(
            ["make", "--no-print-directory", "-f", "-", "TARGET_BUILD_VARIANT=" + variant,
             "TARGET_COPY_OUT_SYSTEM=system"],
            input=source, env=env, text=True, capture_output=True,
        )

    def parse(self, variant, mode=None, inherited=()):
        result = self.evaluate(variant, mode, inherited)
        self.assertEqual(result.returncode, 0, result.stderr)
        groups = {"P": [], "C": [], "A": []}
        for line in result.stdout.splitlines():
            kind, _, value = line.partition(" ")
            # printf prints its format once with an empty argument when a list is empty.
            if value:
                groups[kind].append(value)
        props = dict(item.split("=", 1) for item in groups["P"])
        self.assertEqual(len(groups["P"]), len(props), "Duplicate property assignments")
        return props, groups["C"], groups["A"]

    def assertArmed(self, props, copies, allowed):
        self.assertEqual(props[HOLD_PROP], "1")
        self.assertEqual(props["ro.logd.size"], "4M")
        self.assertTrue(any(c.endswith(":" + RC_TARGET) and "boot_failure_hold.rc" in c for c in copies))
        self.assertIn(RC_TARGET, allowed)

    def assertDisarmed(self, props, copies, allowed):
        self.assertNotIn(HOLD_PROP, props)
        self.assertNotIn("ro.logd.size", props)
        self.assertEqual(copies, [])
        self.assertEqual(allowed, [])

    def test_eng_arms_the_hold_by_default(self):
        self.assertArmed(*self.parse("eng"))

    def test_userdebug_and_user_are_off_by_default(self):
        for variant in ("userdebug", "user"):
            with self.subTest(variant=variant):
                self.assertDisarmed(*self.parse(variant))

    def test_userdebug_can_opt_in_and_eng_can_opt_out(self):
        self.assertArmed(*self.parse("userdebug", "true"))
        self.assertDisarmed(*self.parse("eng", "false"))

    def test_user_builds_reject_the_hold(self):
        result = self.evaluate("user", "true")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("requires a userdebug or eng build", result.stderr)

    def test_invalid_flags_are_rejected(self):
        for flag in ("1", "TRUE", "", "true false", "secure"):
            with self.subTest(flag=flag):
                result = self.evaluate("eng", flag)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("must be true or false", result.stderr)

    def test_inherited_properties_do_not_create_duplicates(self):
        props, _, _ = self.parse("eng", None, (
            HOLD_PROP + "=0", HOLD_PROP + "?=0", "ro.logd.size=256K", "ro.logd.size?=64K",
            "other.prop=keep"))
        self.assertEqual(props[HOLD_PROP], "1")
        self.assertEqual(props["ro.logd.size"], "4M")
        self.assertEqual(props["other.prop"], "keep")

    def test_opt_out_removes_inherited_hold_properties(self):
        props, _, _ = self.parse("eng", "false", (HOLD_PROP + "=1", "other.prop=keep"))
        self.assertNotIn(HOLD_PROP, props)
        self.assertEqual(props["other.prop"], "keep")


class BootFailureHoldFilesTest(unittest.TestCase):
    def test_rc_is_gated_on_debuggable_and_the_hold_property(self):
        rc = HOLD_RC.read_text()
        self.assertRegex(rc, r"(?m)^on early-init && property:ro\.debuggable=1 && "
                             r"property:ro\.penguinos\.hold_boot_failure=1$")
        self.assertIn("PENGUIN_BOOT_STAGE: boot-failure hold armed", rc)
        self.assertIn("setprop init.svc_debug.no_fatal.lmkd true", rc)

    def test_coral_product_includes_the_hold_once_after_development_adb(self):
        if not CORAL.is_file():
            self.skipTest(f"Needs synced device tree: {CORAL}")
        source = CORAL.read_text()
        includes = [line for line in source.splitlines()
                    if re.match(r"\s*include\s+\S*debugging/boot_failure_hold\.mk\s*$", line)]
        self.assertEqual(len(includes), 1, includes)
        self.assertGreater(source.index(includes[0]), source.index("debugging/development_adb.mk"))

    def test_eng_is_a_lunch_choice(self):
        text = PRODUCTS.read_text()
        self.assertIn("aospa_coral-cp2a-userdebug", text)
        self.assertIn("aospa_coral-cp2a-eng", text)


class InitPatchTest(unittest.TestCase):
    def setUp(self):
        self.patch = PATCH.read_text()

    def files(self):
        return re.findall(r"(?m)^diff --git a/(\S+) b/", self.patch)

    def test_patch_touches_only_the_three_init_files(self):
        self.assertEqual(sorted(self.files()),
                         ["init/builtins.cpp", "init/reboot.cpp", "init/reboot.h"])

    def test_both_automatic_reboot_paths_are_hooked(self):
        self.assertIn("+bool HoldBootFailureReboot(const std::string& reason);", self.patch)
        self.assertIn("+    if (!IsRequestedReboot(cmd_params) && HoldBootFailureReboot(command)) {",
                      self.patch)
        self.assertIn('+    if (HoldBootFailureReboot("reboot,recovery " + '
                      "android::base::Join(options, ' '))) {", self.patch)

    def test_hold_needs_debuggable_the_property_and_an_unfinished_boot(self):
        guard = re.search(r"\+bool HoldBootFailureReboot\(const std::string& reason\) \{\n"
                          r"\+    if \((.*?)\) \{\n\+        return false;", self.patch, re.S)
        self.assertIsNotNone(guard)
        condition = guard.group(1)
        self.assertIn('!GetBoolProperty("ro.debuggable", false)', condition)
        self.assertIn('!GetBoolProperty("ro.penguinos.hold_boot_failure", false)', condition)
        self.assertIn('GetBoolProperty("sys.boot_completed", false)', condition)
        self.assertNotIn('!GetBoolProperty("sys.boot_completed"', condition)

    def test_requested_reboots_still_work(self):
        block = re.search(r"kRequested\[\] = \{(.*?)\};", self.patch, re.S).group(1)
        reasons = set(re.findall(r'"([^"]*)"', block))
        self.assertTrue({"", "bootloader", "recovery", "fastboot", "sideload", "shell", "adb",
                         "userrequested"} <= reasons)
        for automatic in ("bpfloader-failed", "netbpfload-missing", "apexd-failed"):
            self.assertNotIn(automatic, reasons)

    def test_prepare_applies_the_patch_to_system_core_for_coral(self):
        text = PREPARE.read_text()
        self.assertRegex(text, r'\(Path\("system/core"\), PATCHES / '
                               r'"penguin-init-boot-failure-hold\.patch"\)')

    def test_patch_applies_to_the_synced_system_core(self):
        core = Path("system/core")
        if not (core / "init/reboot.cpp").is_file():
            self.skipTest("Needs synced system/core")
        git = ["git", "-C", str(core), "apply"]
        already = subprocess.run([*git, "--reverse", "--check", str(PATCH.resolve())],
                                 capture_output=True).returncode == 0
        if not already:
            subprocess.run([*git, "--check", str(PATCH.resolve())], check=True)


class BuildEntryPointTest(unittest.TestCase):
    def dry_run(self, *arguments, variant=None):
        env = os.environ.copy()
        env.pop("PENGUIN_BUILD_VARIANT", None)
        env.pop("PENGUIN_CORAL_ADB_PUBKEY", None)
        env["PENGUIN_BUILD_DRY_RUN"] = "1"
        if variant is not None:
            env["PENGUIN_BUILD_VARIANT"] = variant
        return subprocess.run(["bash", str(BUILD), *arguments], env=env, text=True,
                              capture_output=True)

    def command(self, *arguments, variant=None):
        result = self.dry_run(*arguments, variant=variant)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_existing_invocations_are_unchanged(self):
        self.assertEqual(self.command("coral", "-t", "userdebug", "-i", "-l"),
                         "bash ./rom-build.sh coral -t userdebug -i -l")
        self.assertEqual(self.command("flame", "-l"), "bash ./rom-build.sh flame -l")

    def test_device_defaults_to_coral(self):
        self.assertEqual(self.command(), "bash ./rom-build.sh coral")
        self.assertEqual(self.command("-i", "-l"), "bash ./rom-build.sh coral -i -l")

    def test_variant_variable_selects_the_lunch_variant(self):
        for variant in ("eng", "userdebug", "user"):
            with self.subTest(variant=variant):
                self.assertEqual(self.command("coral", "-i", "-l", variant=variant),
                                 f"bash ./rom-build.sh coral -t {variant} -i -l")

    def test_explicit_build_type_wins_over_the_variable(self):
        # rom-build.sh keeps the last -t it sees.
        self.assertEqual(self.command("coral", "-t", "userdebug", variant="eng"),
                         "bash ./rom-build.sh coral -t eng -t userdebug")

    def test_bad_input_is_rejected(self):
        result = self.dry_run("coral", variant="debug")
        self.assertEqual(result.returncode, 2)
        self.assertIn("PENGUIN_BUILD_VARIANT must be eng, userdebug or user", result.stderr)
        result = self.dry_run("banana")
        self.assertEqual(result.returncode, 2)
        self.assertIn("Usage:", result.stderr)

    def test_dry_run_stops_before_any_source_tree_work(self):
        text = BUILD.read_text()
        self.assertLess(text.index("PENGUIN_BUILD_DRY_RUN"), text.index("lfs pull"))
        self.assertTrue(text.rstrip().endswith('"${variant_args[@]}" "$@"'))


class VerifierTest(unittest.TestCase):
    """verify_coral_boot.py --boot-hold against a synthetic target-files tree."""

    PRODUCT = {HOLD_PROP: "1", "ro.logd.size": "4M"}

    def setUp(self):
        if not HOLD_RC.is_file():
            self.skipTest(f"Needs synced device tree: {HOLD_RC}")

    def target(self, build_type="eng", build_prop=None, init=b"\x7fELF PENGUIN_BOOT_HOLD: not",
               rc=None):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        (root / "SYSTEM/etc/init").mkdir(parents=True)
        (root / "SYSTEM/bin").mkdir()
        (root / "SYSTEM/build.prop").write_text(
            build_prop if build_prop is not None else f"ro.system.build.type={build_type}\n")
        (root / "SYSTEM/bin/init").write_bytes(init)
        (root / "SYSTEM/etc/init/penguin-boot-failure-hold.rc").write_text(
            HOLD_RC.read_text() if rc is None else rc)
        return root

    def test_the_real_hold_script_satisfies_the_verifier(self):
        for build_type in ("eng", "userdebug"):
            with self.subTest(build_type=build_type):
                self.assertEqual(verify_coral_boot.verify_boot_hold(
                    self.target(build_type), self.PRODUCT), build_type)

    def test_legacy_build_type_property_is_accepted(self):
        target = self.target(build_prop="ro.build.type=eng\n")
        self.assertEqual(verify_coral_boot.verify_boot_hold(target, self.PRODUCT), "eng")

    def test_user_builds_fail(self):
        for build_prop in ("ro.system.build.type=user\n", "ro.other=1\n"):
            with self.subTest(build_prop=build_prop), self.assertRaisesRegex(
                    ValueError, "needs an eng or userdebug build"):
                verify_coral_boot.verify_boot_hold(self.target(build_prop=build_prop), self.PRODUCT)

    def test_missing_product_properties_fail(self):
        target = self.target()
        for missing in (HOLD_PROP, "ro.logd.size"):
            with self.subTest(missing=missing), self.assertRaises(ValueError):
                verify_coral_boot.verify_boot_hold(
                    target, {k: v for k, v in self.PRODUCT.items() if k != missing})
        with self.assertRaises(ValueError):
            verify_coral_boot.verify_boot_hold(target, {HOLD_PROP: "0", "ro.logd.size": "4M"})

    def test_init_without_the_patch_fails(self):
        with self.assertRaisesRegex(ValueError, "without the boot-failure hold patch"):
            verify_coral_boot.verify_boot_hold(
                self.target(init=b"\x7fELF Rebooting into recovery"), self.PRODUCT)

    def test_incomplete_or_missing_rc_fails(self):
        with self.assertRaisesRegex(ValueError, "script is incomplete"):
            verify_coral_boot.verify_boot_hold(self.target(rc="on early-init\n"), self.PRODUCT)
        target = self.target()
        (target / "SYSTEM/etc/init/penguin-boot-failure-hold.rc").unlink()
        with self.assertRaisesRegex(ValueError, "Missing boot-failure hold init script"):
            verify_coral_boot.verify_boot_hold(target, self.PRODUCT)

    def test_command_line_flag_exists(self):
        text = (LOCAL / "tools/verify_coral_boot.py").read_text()
        self.assertIn('"--boot-hold"', text)
        self.assertIn("verify(args.product_out, args.debug_adb, args.boot_hold)", text)


class EngBuildGuideTest(unittest.TestCase):
    def test_windows_log_steps_need_only_cmd_and_adb(self):
        text = (LOCAL / "CORAL_ENG_BUILD.md").read_text()
        section = text.split("## Read the log", 1)[1].split("\n## ", 1)[0]
        blocks = re.findall(r"```bat\n(.*?)```", section, re.S)
        self.assertEqual(len(blocks), 2)
        for block in blocks:
            self.assertNotRegex(block, r"(?i)python|grep|powershell|\.sh\b")
        self.assertIn("adb shell getprop sys.penguinos.held_reboot", blocks[0])
        self.assertIn("findstr /n PENGUIN_BOOT_HOLD dmesg.txt logcat.txt", blocks[0])
        self.assertIn("for /l %i in (1,1,1000) do (", blocks[1])
        self.assertIn("dmesg-%i.txt", blocks[1])


if __name__ == "__main__":
    unittest.main()
