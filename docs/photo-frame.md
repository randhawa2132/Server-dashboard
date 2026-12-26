# Put the dashboard on a digital photo frame

Many digital photo frames, such as Frameo ones, are small Android tablets inside. This guide makes the frame open your dashboard by itself, even after a restart.

<img src="photo-frame.jpg" width="420" alt="The dashboard on a real 10-inch Frameo photo frame, in light mode">

A real Frameo frame in light mode. The numbers and names on the screen were swapped for made-up ones.

It was tested on a 10.1" Frameo frame with Android 6. Other frames can behave differently, so check the [device list](https://github.com/wesbos/photo-frame-dashboard/blob/main/docs/devices.md) for yours first.

## Before you start

- **This is at your own risk.** You only install one normal app, but frames are cheap devices and some are fragile.
- **Never remove or disable the photo app** that came with the frame (Frameo, for example). It is your way back if something goes wrong.
- **Don't turn on "Kiosk Mode" in kiosk browser apps.** On some frames it has locked people out.
- You need the dashboard already running, the frame on the same Wi-Fi, a computer, and a USB **data** cable. Many cables only charge. If the frame doesn't show up, try a different cable first, ideally USB-A on the computer side.

`adb` is Google's free tool for sending commands to Android devices over USB. All commands below run **on your computer**, not on the server.

## 1. Get adb

**Windows:** download [Platform Tools](https://developer.android.com/tools/releases/platform-tools), unzip it to `C:\platform-tools`, and open PowerShell there:

```powershell
cd C:\platform-tools
```

In PowerShell, type `.\adb` wherever this guide says `adb`.

**Ubuntu:** `sudo apt install adb`

**Mac:** `brew install android-platform-tools`

## 2. Turn on ADB on the frame

- **Frameo:** go to **Settings > About**, turn on **Beta Program**, then turn on **ADB access**. On some models that switch never appears, but USB works anyway.
- **Other frames:** open Android **Settings > About**, tap **Build number** 7 times, then turn on **USB debugging** in **Developer options**.

## 3. Connect the frame

The order matters, because some frames only notice the cable while they are starting:

1. Unplug the frame's power.
2. Connect the USB cable from the frame straight to the computer, not through a hub.
3. Plug the frame's power back in and wait until it has started.
4. Check the connection:

```bash
adb devices
```

You want one line that ends in `device`. If it says `unauthorized`, tap **Allow** on the frame.

## 4. Build and install the frame app

The app is **Home HQ** from [wesbos/photo-frame-dashboard](https://github.com/wesbos/photo-frame-dashboard) (MIT license, by Wes Bos). It is a small full-screen browser that can start with the frame. There is no ready-made download, so you build it once. It needs JDK 17 and the Android 34 build tools.

**Ubuntu 24.04:**

```bash
sudo apt install git zip openjdk-17-jdk-headless google-android-build-tools-34.0.0-installer google-android-platform-34-installer
git clone https://github.com/wesbos/photo-frame-dashboard.git
cd photo-frame-dashboard/dashboard
ANDROID_HOME=/usr/lib/android-sdk bash kiosk/build.sh
adb install -r kiosk/build/homehq.apk
```

**Windows:** install JDK 17 and [Android Studio](https://developer.android.com/studio). In its SDK Manager, add **Android 14 (API 34)** and **Build-Tools 34.0.0**. Then follow `dashboard/kiosk/build.ps1` in that repo, and install the result with `.\adb install -r PATH\TO\homehq.apk`.

Keep the `debug.keystore` file that the build creates in the `.android` folder of your home folder. You need the same one to update the app later.

## 5. Open your dashboard

Change the address to your server's:

```bash
adb shell am start -n com.wesbos.homehq/.MainActivity --es url http://192.168.1.50:3002
```

The dashboard appears within a few seconds. The app remembers the address, so you can run this again any time to show a different page.

If it doesn't load, open the same address on your phone, using the same Wi-Fi. If the phone can't open it either, check the firewall step in the [main guide](../README.md#setup).

## 6. Start it with the frame

First, let the app act as the frame's home screen:

```bash
adb shell am start -n com.wesbos.homehq/.MainActivity --ez home true
```

Wait 10 seconds, then use the one for your Android version. `adb shell getprop ro.build.version.release` shows it.

**Android 7 or newer:**

```bash
adb shell cmd package set-home-activity com.wesbos.homehq/.Home
```

If it says it failed, wait a few seconds and run it again.

**Android 6:**

```bash
adb shell am start -a android.intent.action.MAIN -c android.intent.category.HOME
```

On the frame, tap **Home HQ**, then **Always**. If you see **Use a different app**, tap Home HQ there first, then **Always**.

**Then test it.** Wait 30 seconds so Android can save the change, and restart:

```bash
adb reboot
```

The dashboard should open by itself. You can unplug the USB cable now.

## 7. Turn it to portrait

On the frame, tap **Control**, scroll to **Screen**, and tap **Rotate** until it is the right way up. The frame remembers it. **Light or dark** is in the same place.

## Useful to know

**Menu:** hold two fingers still on the screen for about 2 seconds to reload the page, or to open Wi-Fi and Android settings.

**Commands over Wi-Fi:** with USB connected, run these to unplug the cable and keep sending commands. Use your frame's IP address:

```bash
adb tcpip 5555
adb connect 192.168.1.60:5555
```

While this is on, other devices on your network may be able to control the frame too. It turns off when the frame restarts.

**Wrong clock:** old Android versions can have outdated time zones. Set the zone in Android's date settings. If the time is still wrong, choose another city that has the same time as you.

## If something is wrong

| Problem | Try this |
|---|---|
| `adb devices` is empty | Start the frame again with the cable already connected. Then try another cable or USB port. |
| `connection refused` over Wi-Fi | Normal after a restart. Connect USB and run `adb tcpip 5555` again. |
| `more than one device` | Unplug USB, or add `-s` and the device name from `adb devices` after `adb`. |
| The photo app opens after a restart | Do step 6 again and make sure you tap **Always**. |
| Stuck on a settings page | `adb shell input keyevent 4` presses Back. |
| Black or frozen screen after plugging in USB | Unplug everything, then connect the USB cable before the power. |

## Go back to photos

Choose your photo app as the home screen in **Android Settings > Apps > Default apps**, then:

```bash
adb shell am start -n com.wesbos.homehq/.MainActivity --ez home false
adb uninstall com.wesbos.homehq
```

If the frame asks which home app to use, pick the photo app and tap **Always**.

## Old tablets

You don't need any of this on a normal tablet. Open the dashboard in its browser, use **Add to Home screen**, and set the screen to stay on while charging.
