[app]

# (str) Title of the application (shown under the icon)
title = OBD2 Scanner Polo

# (str) Package name (one word) + reverse-DNS domain.
# NOTE: keep in sync with the log-location hint in main.py.
package.name = polotdi
package.domain = com.obdscanner

# Required by Buildozer when producing an Android package.
version = 1.0.0

# (str) Source directory: must contain main.py.
# The shared parsing package (obd_shared/) is copied here by
# ../tools/sync_shared.py - build.sh runs that automatically.
source.dir = .

# Only our sources: python modules + the shared definitions JSON
# (obd_shared/data/*.json arrives via the sync step) + the launcher icon.
source.include_exts = py,json,png

# Launcher icon (generated artwork, also used for the adaptive icon).
icon.filename = %(source.dir)s/icon.png

# (str) Supported ABIs (arm64 for modern phones, v7a for older ones)
android.archs = arm64-v8a, armeabi-v7a

# (int) Target SDK. 33 keeps BLUETOOTH_CONNECT/SCAN runtime permissions
# enforced on Android 12+ devices (declared below for the manifest).
android.api = 33
android.minapi = 21
# Pin a published build-tools release; Buildozer's prerelease default may
# not exist in Google's SDK repository at build time.
android.build_tools_version = 35.0.0
# Use the SDK image provisioned by GitHub Actions (SDK components are pinned
# in the workflow); bypass Buildozer's broken prerelease auto-selection.
android.sdk_path = /usr/local/lib/android/sdk
android.skip_update = 1

# Manifest permissions: Bluetooth + location (Android needs location for
# Bluetooth discovery on every version; runtime requests happen in
# permissions.py at connect time).
android.permissions = BLUETOOTH, BLUETOOTH_ADMIN, BLUETOOTH_CONNECT, BLUETOOTH_SCAN, ACCESS_FINE_LOCATION, ACCESS_COARSE_LOCATION

# (str) Application requires portrait orientation - dashboard is phone-first
android.orientation = portrait

# Dependencies. python-OBD (obd), pyserial, pint and pyjnius are pure
# Python and are installed by python-for-android automatically.
# If a build ever fails with "No module named termios" (pyserial on very
# old p4a versions), add:
#   android.p4a_whitelist = lib-dynload/termios.so
requirements = python3,kivy,pyjnius,pyserial,pint,obd
# Pin python-for-android before its Python 3.14 bootstrap change; the current
# upstream bootstrap is incompatible with pip on the GitHub runner.
p4a.commit = 3762c88c56e3443efb8eba2a02a2604b680240fd

# (bool) Explicitly set to 0 for release builds
android.debuggable = 0

# (bool) Set to 1 if you want to enable adaptive icon / splash defaults
# (leave commented to use buildozer defaults)
# android.adb_args = -a

[buildozer]
log_level = 2
