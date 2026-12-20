<p align="center">
  <img src="assets/stormcast-banner.svg" alt="StormCast" width="480">
</p>

<p align="center"><b>Share your screen, with sound, between your PC, Android phone and Android TV over Wi-Fi.</b><br>
Up to 4K and HDR10. You choose the quality. No cables, no cloud, no account.</p>

---

## What it does

| From → To | What you need | Delay |
|---|---|---|
| **PC → TV** | Windows app on the PC. StormCast on the TV, or any Google Cast / Chromecast TV | under 1 s with the StormCast app, 3–5 s with Google Cast |
| **Phone → TV** | `StormCast.apk` on the phone and on the TV | under 1 s |
| **Phone → PC** | `StormCast.apk` on the phone, Windows app on the PC | under 1 s |
| **PC → phone** | Windows app on the PC; the phone chooses *Receive on this device* | under 1 s |

- **Picture and sound together.** Sound plays **only on the receiving device**: the phone or PC you cast from is muted while casting and gets its volume back when you stop. You can turn this off.
- **You choose the quality:** presets from *Data saver* (720p) up to *Maximum* (4K HDR10 on PC), or set resolution, frame rate, HEVC/H.264 and bitrate (2–120 Mbps) yourself.
- **Hardware encoding and decoding:** Intel Quick Sync on the PC (tested), NVIDIA NVENC and AMD AMF (supported, not yet tested), and MediaCodec on Android.
- **Everything stays on your network.** Devices find each other automatically, even on routers that block broadcasts.

<p align="center">
  <img src="docs/screenshots/windows-app.png" alt="StormCast for Windows" width="720"><br>
  <img src="docs/screenshots/android-tv-home.png" alt="StormCast on Android TV" width="720">
</p>

## Download

- **Android (phone, tablet, Android TV / Google TV):** [`StormCast.apk`](StormCast.apk)
- **Windows:** download or clone this repository (green **Code** button → *Download ZIP*).

## Install

### Windows PC
1. Install [Python 3.10+](https://www.python.org/downloads/) and tick *Add python.exe to PATH*.
2. In the StormCast folder, right-click **setup.ps1** → *Run with PowerShell*. It installs the two Python packages and FFmpeg (via `winget`).
3. Double-click **StormCast.bat**.

The first time, allow StormCast through Windows Firewall on **private** networks.

### Android phone or tablet
1. Copy `StormCast.apk` to the phone (or open this page on the phone and download it).
2. Open it and allow *Install unknown apps* when Android asks.
3. Needs Android 7 or newer. Sending sound needs Android 10 or newer.

### Android TV / Google TV
Copy `StormCast.apk` with a USB stick and a file manager, or with an app like *Send Files to TV*, or with `adb install StormCast.apk` over Wi-Fi debugging. Opening StormCast on a TV goes straight to *Ready to receive*.

## Use

**PC → TV:** open StormCast on the TV. On the PC, pick the TV (it is listed as *StormCast app* and, if it supports it, *Google Cast*), choose a preset and press **Start casting**.

**Phone → TV or PC:** open StormCast on the TV, or press **Start receiving** in the *Phone → PC* tab on the PC. On the phone, tap the device under *Cast this screen to…*, pick the quality and press **Start casting**. Allow screen capture when Android asks. A notification lets you stop.

If a device isn't listed, type its IP address. The TV shows its address on the *Ready to receive* screen.

## Good to know

- All devices must be on the **same Wi-Fi network**. 5 GHz Wi-Fi works best for 4K. Above ~40 Mbps needs a strong signal.
- **HDR10** (Windows): turn on *Use HDR* in Windows display settings. HDR colour conversion runs on the CPU, so 4K HDR is limited to 30 fps.
- **Phone sound:** Android only lets apps capture sound from apps that allow it. Most video and music apps do. Apps that protect their content (some streaming services) show black and send no sound. This is an Android rule.
- **Delay:** the StormCast app path is typically around half a second, good for videos, slides and browsing, though not ideal for fast games. Google Cast adds 3–5 s.
- **Ports used:** UDP 47800 (finding devices), TCP 47801 (stream), TCP 8765 (Google Cast).

## Build from source

- **Windows app:** plain Python (`stormcast.py`, `fastcast.py`, `winmute.py`), with Tkinter for the window and FFmpeg for capture and encoding.
- **Android app:** `android/` is a small Java project with no extra libraries. With JDK 17 and the Android SDK installed, run `build-apk.ps1` (or `android/gradlew assembleRelease`). The included APK is signed with a debug key.
- **Icons:** every icon and the TV banner are generated from one drawing by `python tools/make_icons.py`.

## Project layout

```
stormcast.py        Windows app (window, capture, Google Cast, direct streaming)
fastcast.py         StormCast network protocol for the PC (finding devices, sending, receiving)
winmute.py          mutes / restores the PC speakers while casting
StormCast.bat       starts the Windows app
setup.ps1           one-time setup on Windows
StormCast.apk       ready-to-install Android app
android/            Android app source (sender + receiver)
assets/             logo, banner, Windows icon
tools/make_icons.py builds all icons from one drawing
```

## License

[MIT](LICENSE): free to use, change and share, including in other projects.
