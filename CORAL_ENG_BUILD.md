# PenguinOS Coral engineering (`eng`) build

PRIVATE test build. Never publish it: adbd is root and trusts every USB computer
without an authorization prompt.

It sits on the `debug/coral-selinux-isolation-20261121` branch, so the kernel command line
still carries `androidboot.selinux=permissive` from that diagnostic. `avc: denied` lines in
the log are logged, not enforced.

An `eng` build is the userdebug diagnostic build plus two things:

1. Root adbd from the start (`ro.secure=0`), Rescue Party off.
2. **Boot-failure hold.** While the boot is unfinished (`sys.boot_completed` is not 1), init
   does not reboot on its own. The failure stays on screen and adb stays up, so the log can
   be read instead of racing a restart.

## Build

```bash
env -u PENGUIN_CORAL_ADB_PUBKEY OUT_DIR=out PENGUIN_DEV_USB_ADB=true PENGUIN_BUILD_VARIANT=eng \
  bash .repo/local_manifests/build.sh coral -i -l
```

This is the same as `build.sh coral -t eng -i -l`. `-l` is the vanilla (no GMS) product the
first-boot test uses to fit the stock slot, and `-i` is `installclean`: keep it when you switch
between `eng`, `userdebug` and `user`. An explicit `-t` after the device wins over
`PENGUIN_BUILD_VARIANT`. `lunch aospa_coral-cp2a-eng` also works.

Check the images before flashing:

```bash
product_out=out/target/product/coral
python3 .repo/local_manifests/tools/verify_coral_boot.py "$product_out" --debug-adb --boot-hold
```

`--boot-hold` fails if the build is not eng/userdebug, if the hold property, init script or
patched `init` is missing. Flash it exactly like the userdebug diagnostic build (see
`README.md`, "Coral boot diagnostics").

## Read the log

Start the recorder on the PC before the first boot (it never reboots or flashes the phone):

```bash
python3 .repo/local_manifests/tools/collect_penguin_boot.py
```

Or by hand, once the phone sits on the logo:

```bash
adb wait-for-device
adb shell getprop sys.penguinos.held_reboot
adb shell dmesg > dmesg.txt
adb logcat -b all -d -v threadtime > logcat.txt
grep -n 'PENGUIN_BOOT_HOLD' dmesg.txt logcat.txt
```

- `sys.penguinos.held_reboot` is set: init skipped a reboot, and the value is the reason, for
  example `reboot,bpfloader-failed`. Send `dmesg.txt` and `logcat.txt`. The **first**
  `PENGUIN_BOOT_HOLD` line is the cause. Later crashes (netd, system_server) can be follow-ups
  of the skipped reboot.
- The phone still restarts and the property never appears: it is not an init reboot. See below.

If the phone restarts too fast even for that, loop the capture on the PC:

```bash
while true; do adb wait-for-device; adb logcat -b all -v threadtime >> loop.log; done
```

## What the hold does and does not do

Skipped, only before boot completes: automatic `reboot,<reason>` requests (a service marked
`reboot_on_failure` such as bpfloader, apexd) and the automatic reboot into recovery to wipe
data after a failed data mount.

Never affected: `adb reboot`, `adb reboot bootloader|recovery|fastboot|sideload`, the power
menu, every shutdown, recovery, and any build where `ro.debuggable` is not 1. After boot
completes the device behaves normally. `adb reboot` ends a hold.

Cannot be stopped, because the kernel or init is already gone: kernel panics, watchdog
resets, bootloader/AVB failures, first-stage init failures and an init crash (which goes to
the bootloader). For those, upload what `collect_penguin_boot.py` saved. Pixel 4 pstore
is encrypted and only readable after a working vendor init, so a panic log may need a
known-good ROM to read it.

## Switches

`PENGUIN_HOLD_BOOT_FAILURE=true|false` overrides the default: on for `eng`, off for
`userdebug` and `user`. `true` on a `user` build is a build error, and any other value is
rejected.
