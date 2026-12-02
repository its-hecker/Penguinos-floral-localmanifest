# PenguinOS Coral engineering (`eng`) build

PRIVATE test build. Never publish it: adbd is root and trusts every USB computer
without an authorization prompt.

It sits on the `debug/coral-selinux-isolation-20261121` branch, so the kernel command line
still carries `androidboot.selinux=permissive` from that diagnostic. `avc: denied` lines in
the log are logged, not enforced.

An `eng` build is the userdebug diagnostic build plus two things:

1. Root adbd from the start (`ro.secure=0`), Rescue Party off.
2. **Boot-failure hold.** While the boot is unfinished (`sys.boot_completed` is not 1), init
   does not reboot on its own, and a step that blocks init for too long is released (see
   "If adb never appears"). The failure stays on screen and adb comes up as soon as init lets
   it start, so the log can be read instead of racing a restart.

## Build

```bash
env -u PENGUIN_CORAL_ADB_PUBKEY OUT_DIR=out PENGUIN_DEV_USB_ADB=true PENGUIN_BUILD_VARIANT=eng \
  bash .repo/local_manifests/build.sh coral -i -l
```

This is the same as `build.sh coral -t eng -i -l`. `-l` is the vanilla (no GMS) product the
first-boot test uses to fit the stock slot, and `-i` is `installclean`: keep it when you switch
between `eng`, `userdebug` and `user`. An explicit `-t` after the device wins over
`PENGUIN_BUILD_VARIANT`. `lunch aospa_coral-cp2a-eng` also works.

Check the images on the build machine before flashing (the build already needs Python there):

```bash
product_out=out/target/product/coral
python3 .repo/local_manifests/tools/verify_coral_boot.py "$product_out" --debug-adb --boot-hold
```

`--boot-hold` fails if the build is not eng/userdebug, if the hold property, init script or
patched `init` is missing. Flash it exactly like the userdebug diagnostic build (see
`README.md`, "Coral boot diagnostics").

## Read the log (Windows CMD, only adb needed)

Nothing here needs Python on the PC. With the phone plugged in, run this in CMD (from the
platform-tools folder, or with `adb` on PATH) once the phone sits on the logo:

```bat
adb wait-for-device
adb shell getprop sys.penguinos.held_reboot
adb shell dmesg > dmesg.txt
adb logcat -b all -d -v threadtime > logcat.txt
findstr /n PENGUIN_BOOT_HOLD dmesg.txt logcat.txt
```

- `sys.penguinos.held_reboot` is set: init skipped a reboot, and the value is the reason, for
  example `reboot,bpfloader-failed`. Send `dmesg.txt` and `logcat.txt`. The **first**
  `PENGUIN_BOOT_HOLD` line is the cause. Later crashes (netd, system_server) can be follow-ups
  of the skipped reboot.
- The phone still restarts and the property never appears: it is not an init reboot. See below.

If the phone restarts too fast even for that, loop the capture. It saves one `dmesg-N.txt` per
boot attempt and a running `loop.log`. Stop it with Ctrl+C:

```bat
for /l %i in (1,1,1000) do (adb wait-for-device & adb shell dmesg > dmesg-%i.txt & adb logcat -b all -v threadtime >> loop.log)
```

In a `.bat` file write `%%i` instead of `%i`.

`tools/collect_penguin_boot.py` (also `.ps1` and `.sh`) records the same and also pulls
`/metadata/pixelos-boot-debug` and pstore when the phone shows up in recovery. It needs Python,
PowerShell or a shell on the PC, so it is optional.

## If adb never appears

adbd lives in the `com.android.adbd` APEX, and init does not start it until `post-fs-data` has
run, apexd has activated the APEXes and keystore has sent its module hash. A boot that blocks
earlier therefore shows the logo with no adb at all: the hold stops the reboot but cannot start
adbd. The usual suspects are `exec_start wait_for_strongbox` (it waits forever for the TEE and
StrongBox Keymaster HALs, and it runs in `late-fs` with the boot animation already on screen), a
`wait_for_prop`, or a `vdc` call such as the `/data` key setup.

Two things cover that:

1. The build gives up on a blocked step and names it with `PENGUIN_BOOT_HOLD`:
   `penguin-init-stall-breaker.patch` (init) releases any one `wait_for_prop` or exec'd service
   after 90 s, and `wait_for_strongbox` stops after 60 s. Every blocked step costs up to that
   long, so leave the phone on the logo for five to ten minutes, then run the
   `adb wait-for-device` steps above. If the missing piece is
   Keymaster itself, `/data` still cannot be unlocked, but adbd starts and the log is readable.
2. The capture in `/metadata` does not need adb. Leave the phone on the logo for a few minutes
   (the capture runs for 30 minutes on this build), force a restart (hold Power) and enter
   recovery from the bootloader (Power + Volume Down, then Recovery mode). In CMD:

```bat
adb devices
adb pull /metadata/pixelos-boot-debug boot-debug
findstr /n /c:"Still waiting" /c:PENGUIN_BOOT boot-debug\logcat.txt*
type boot-debug\status.txt
```

Read it in this order:

- `kernel.txt`: the last `PENGUIN_BOOT_STAGE` line (`late-fs`, `post-fs-data`, `apexd activated`,
  `keystore module hash sent`, `zygote-start`, `boot`, `adbd running`) is how far init got. The
  `Command '...' action=...` line after it is the step that blocked.
- `logcat.txt*`: `Still waiting for StrongBox Keymaster` or `Still waiting for TEE Keymaster` from
  `wait_for_strongbox` names the missing HAL.
- `status.txt`: `adb=` is the state of `init.svc.adbd`; `udc_state=` is `configured` once a PC
  has enumerated the phone and `not attached` or `default` when it has not.
- `usb.txt`: the gadget setup (`gadget UDC=[a600000.dwc3]` means bound), the adb endpoints in
  `/dev/usb-ffs/adb` and the Type-C data role.
- `initstate.txt`: what init and the processes it started are doing, and every
  `PENGUIN_BOOT_HOLD` line.

## What the hold does and does not do

Skipped, only before boot completes: automatic `reboot,<reason>` requests (a service marked
`reboot_on_failure` such as bpfloader, apexd) and the automatic reboot into recovery to wipe
data after a failed data mount.

Released after 90 s (60 s for `wait_for_strongbox`), only before boot completes: a single
`wait_for_prop` or exec'd service that blocks init. Without this, one missing HAL keeps init
from ever reaching adbd.

Never affected: `adb reboot`, `adb reboot bootloader|recovery|fastboot|sideload`, the power
menu, every shutdown, recovery, and any build where `ro.debuggable` is not 1. After boot
completes the device behaves normally. `adb reboot` ends a hold.

Cannot be stopped, because the kernel or init is already gone: kernel panics, watchdog
resets, bootloader/AVB failures, first-stage init failures and an init crash (which goes to
the bootloader). For those, send the first and the last `dmesg-N.txt` and `loop.log`.
Pixel 4 pstore is encrypted and only readable after a working vendor init, so a panic log may need a
known-good ROM to read it.

## Switches

`PENGUIN_HOLD_BOOT_FAILURE=true|false` overrides the default: on for `eng`, off for
`userdebug` and `user`. `true` on a `user` build is a build error, and any other value is
rejected.
