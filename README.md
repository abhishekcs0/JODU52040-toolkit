> [!CAUTION]
> **COMPATIBILITY & RISK WARNING**
>
> This toolkit has **ONLY** been tested on:
> - **Device:** **JIO JODU52040** (`Askey RTL030x` / Qualcomm `SDXPRAIRIE` / `SDX55`)
> - **Hardware Revision:** **`HW_V1.3`**
> - **Software / Firmware Version:** **`JODU52040_REL_07_27_00_S`**
>
> Do **not** assume it is safe on other Jio ODU/IDU models, other hardware revisions, or different firmware builds. Modifying boot scripts, firewall rules, or update mechanisms can soft-brick your device or break connectivity. **Proceed only if you understand the risks — you are responsible for anything you run on your hardware.**

# JIO JODU52040 Persistent Access & Update-Blocker Toolkit

A **beginner-friendly, one-click Python script** (`JODU52040_SETUP.py`) that unlocks persistent local root access on the **JIO JODU52040** and blocks remote ACS / TR-069 / FOTA auto-updates — so you do not have to press the hardware `RESET` button or reconnect USB every time the router reboots.

---

## What the One-Click Script Does

Running [`JODU52040_SETUP.py`](JODU52040_SETUP.py) once over USB ADB sets up and verifies all of the following:

1. **Persistent USB ADB**
   - Sets `/userdb/data/adbd` to `1`, configures USB composition `90DB` in `/systemrw/boot_hsusb_comp` (`chattr +i`), and sets `usb_enable=1` via `uci_restful`.
   - You only need the `RESET`-button temporary ADB window **once** for initial setup.
2. **Auto-Boot Root Telnet & SSH (Zero-ADB Ethernet Ready)**
   - `boot_restore.sh` self-elevates via `systemd-run` (`JM_BOOT_ELEVATED`) and supervises daemons as independent transient systemd services (`Restart=always`), so Telnet/SSH stay up cleanly after initialization:
     - **Telnet port `23` (`custom-telnetd23`):** Interactive `root` login authenticated against `/data/data_persist/shadow.custom` (`tel_auth.pl`, default password `Oelinux123` unless changed with `--password`).
     - **Telnet port `8023` (`custom-telnetd8023`):** Backup passwordless root shell on LAN (see security note below).
     - **OpenSSH port `22` (`custom-sshd`):** Auto-starts on boot with `PermitRootLogin yes`.
3. **Custom Root Password (`/etc/shadow` Bind-Mount)**
   - Generates a SHA-512 root password hash into `/data/data_persist/shadow.custom` and bind-mounts `/etc/shadow` on every boot via `systemd-run` elevation.
4. **ACS / TR-069 / FOTA / Telemetry Blocking + Powercut Recovery**
   - Points `acsURL`, `connUrl`, and `/data/jio_heartbeat/jdhb.conf` to loopback (`127.0.0.1`), sets `cwmpEnable=0` and `periodicInformEnable=0` in `/userdb/data/cwmp_path/nv/tr69_conf/app_sys.cfg` and `uci_restful`.
   - Disables `/restful/fotaClient/enable` and clears staged update triggers.
   - Blocks Jio management/heartbeat hostnames in `/systemrw/data/hosts` (preserved via `boot_guard.sh` even when `QCMAP` rewrites the file on boot) and `/etc/hosts`.
   - Runs a lightweight `boot_guard.sh` watchdog loop (`15–30s`) that stops `wdl-cwmp.service` / `tr69c`, re-asserts disabled TR-069 / FOTA flags if anything tries to re-enable them after cellular WAN comes up, and **auto-heals post-powercut stuck IPv6-only / missing-CLAT IPv4 states** in Router mode (cycles airplane mode after ~90s sustained IPv6-only attachment with missing default IPv4 route, 10m cooldown, max 3 retries).
5. **Web HTTPS CGI Hooks & Factory-Reset Recovery**
   - Patches `/data/lighttpd/lighttpd_RTL030x.conf` (and locks with `chattr +i`) to expose:
     - `https://192.168.225.1/cgi-bin/status.sh` — read-only live status page
     - `https://192.168.225.1/cgi-bin/tel.sh` — on-demand `uid=0` re-apply of `boot_restore.sh` over Ethernet
   - Stores everything inside `/data/data_persist/boot_restore.sh` so recovery scripts remain on `/data` across a factory reset.

---

## Requirements (Before You Start)

1. **Python 3** installed on your PC:
   - **Windows:** Download from [python.org](https://www.python.org/downloads/). During installation, make sure to tick **"Add python.exe to PATH"**.
   - **Linux (Debian/Ubuntu):** `sudo apt install python3` (usually pre-installed).
   - **macOS:** `brew install python3` or download from [python.org](https://www.python.org/downloads/).
   *(No extra `pip` packages are required — the script uses only Python's standard library.)*
2. **Android Platform Tools (`adb`)**:
   - **Windows:** Download [Android SDK Platform-Tools](https://developer.android.com/tools/releases/platform-tools), extract the ZIP, and either add the folder to your Windows `PATH` or put `adb.exe` + its `.dll` files into an `adb/` subfolder next to `run.bat`.
   - **Linux (Debian/Ubuntu):** `sudo apt install android-tools-adb` (or `adb`).
   - **macOS:** `brew install android-platform-tools`.
3. **A USB data cable** connecting the ODU to your PC (for the initial one-time setup).

---

## Step-by-Step Guide (Beginners)

### Step 1 — Download this toolkit
Clone or download ZIP and extract it:
```bash
git clone https://github.com/abhishekcs0/jodu52040-toolkit.git
cd jodu52040-toolkit
```

### Step 2 — Open the temporary ADB boot window on your ODU
On a stock **JIO JODU52040**, USB ADB only stays open for a short window right after pressing `RESET`:
1. Power on the ODU and connect it to your PC via USB.
2. Press and hold the **`RESET`** button for **3–5 seconds** until the LEDs flicker/blink, then release.
3. Open a terminal / Command Prompt and verify your PC sees the device:
   ```bash
   adb devices
   ```
   You should see a serial number followed by `device` (not `unauthorized` or empty).
   > **Tip:** The script automatically waits up to 180 seconds for ADB to appear, so you can also launch the script first and press `RESET` right after!

### Step 3 — Run the one-click setup script

**Linux / macOS:**
```bash
# Recommended: set your own root password instead of the default "Oelinux123"
python3 JODU52040_SETUP.py --password YourStrongPassword --reboot-test
```
*(Or omit `--reboot-test` if you want to test rebooting manually later.)*

**Windows:**
- Double-click **`run.bat`**, or open Command Prompt in the folder and run:
  ```bat
  python JODU52040_SETUP.py --password YourStrongPassword --reboot-test
  ```

Wait for every check in `VERIFICATION` to show `[+] ...: OK`. If you passed `--reboot-test`, the ODU will reboot once (`~80–100s`), automatically reconnect over ADB without pressing `RESET`, and verify that Telnet `:23`, `:8023`, `boot_guard.sh`, hosts blocking, and ACS/FOTA disable all come back up automatically.

---

## How to Connect & Verify Afterwards

Once setup finishes, you can unplug USB and connect the ODU outdoors via Ethernet (`192.168.225.1`).

> **Wait ~90–120 seconds after powering on the ODU** for `xmap_core` and `lighttpd` to finish booting before connecting.

### 1. Check Status in Your Browser (or `curl`)
Open or fetch:
```text
https://192.168.225.1/cgi-bin/status.sh
```
*(Accept the router's self-signed HTTPS certificate warning.)*

Healthy output shows `boot_restore_done=yes`, `boot_guard_alive=yes`, `"enable":"0"` for `tr069_enable` and `fota_enable`, and `usb_comp=90DB`.

### 2. Connect via Telnet (Root)
```bash
telnet 192.168.225.1
```
- **Username:** `root`
- **Password:** whatever you passed to `--password` (default: `Oelinux123`)

Backup shell (LAN):
```bash
telnet 192.168.225.1 8023
```

### 3. Connect via SSH (`:22`)
OpenSSH (`custom-sshd`) now auto-starts on every boot alongside Telnet:
```bash
ssh root@192.168.225.1
```
*(If you ever plug the ODU in over USB ADB and want to manually trigger/verify recovery immediately, run `python3 JODU52040_SETUP.py --restore-after-reboot --password YourStrongPassword`.)*

---

## All CLI Options

| Flag | Description |
| :--- | :--- |
| *(no flags)* | Full one-shot setup using default root password `Oelinux123` |
| `--password MyPass` | Set a custom root password instead of `Oelinux123` |
| `--reboot-test` | Trigger a clean reboot after setup and verify zero-ADB auto-boot persistence |
| `--restore-after-reboot` | Re-apply runtime `/etc/shadow` bind-mount, OpenSSH (`:22`), and `tr69c` null-bind via ADB |
| `--serial <id>` | Target a specific ADB device serial if multiple devices are attached |
| `--force` | Skip interactive confirmation if `/etc/version` does not match `JODU52040_REL_07_27_00_S` |

---

## Important Security & Recovery Notes

* **Change the default password:** Always pass `--password <your-password>` when running on a device you deploy.
* **Port `8023` backup shell:** By default, `boot_restore.sh` leaves BusyBox `telnetd -l /bin/sh -p 8023` listening on the LAN (`192.168.225.1`). It is firewalled from WAN (`SPIIN` accepts `bridge+`), meaning anyone on your local LAN/Wi-Fi behind the ODU can reach `:8023` without a password. If you do not want a passwordless LAN fallback once `:23` works reliably, you can comment out lines starting `:8023` inside `JODU52040_SETUP.py` before running.
* **After a factory reset:** `/data/data_persist/boot_restore.sh` survives factory resets on `/data`. Connect via USB ADB once and run `adb shell "sh /data/data_persist/boot_restore.sh"` (or re-run `python3 JODU52040_SETUP.py`) to restore everything.
* **No permanent RF/modem NV lock changes:** This toolkit only sets up local ADB/Telnet/SSH access, root password, Lighttpd CGI/boot guard, and ACS/TR-069/FOTA/Heartbeat blocking.

---

## Contributing & License

Copyright (C) 2026 `abhishekcs0`.

This project is licensed under the **GNU General Public License v3.0 ([LICENSE](LICENSE))**:
- **Forks & contributions are welcome** — feel free to fork this repository, improve it, and open pull requests.
- **Attribution & copyleft required** — any redistribution or derivative work must preserve the original copyright and license notices, document changes made, and remain licensed under **GPL-3.0** (third parties cannot strip credit or turn forks proprietary/closed-source).
