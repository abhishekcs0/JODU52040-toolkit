#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
===========================================================================
 WARNING — HARDWARE & SOFTWARE COMPATIBILITY
---------------------------------------------------------------------------
 Tested ONLY on:
   * Device   : JIO JODU52040 (Askey RTL030x / Qualcomm SDXPRAIRIE / SDX55)
   * Hardware : HW_V1.3
   * Firmware : JODU52040_REL_07_27_00_S

 Do NOT run blindly on other models, hardware revisions, or firmware
 builds. Modifying boot scripts, firewall rules, and update daemons carries
 risk of soft-brick or loss of connectivity. Proceed at your own risk.
===========================================================================

 Copyright (C) 2026 abhishekcs0
 SPDX-License-Identifier: GPL-3.0-or-later
 Licensed under the GNU General Public License v3.0 (see LICENSE).
 Forks and contributions are welcome; derivative works must keep copyright
 notices and be distributed under the same GPL-3.0 license.

 JIO JODU52040 (sdxprairie) — ALL-IN-ONE SETUP SCRIPT
===========================================================================
 Enables & verifies in one automated run:
   1. Persistent USB ADB      (/userdb/data/adbd=1 + 90DB + usb_enable=1)
   2. Auto-boot Telnet root   (busybox telnetd + tel_auth.pl on :23 + :8023)
   3. Custom root password    (/data/data_persist/shadow.custom)
   4. Root SSH over ADB       (/data/data_persist/sshd when run via ADB)
   5. ACS / TR-069 / FOTA / Heartbeat disable (app_sys.cfg + uci_restful +
      fotaClient + jdhb.conf + /systemrw/data/hosts + /etc/hosts + tr69c + fw)
   6. Auto-boot root guard     (lighttpd include_shell -> boot_guard.sh as uid=0)
   7. Lighttpd CGI hooks      (/cgi-bin/tel.sh [root via CAP_SETUID] & /cgi-bin/status.sh)
   8. Recovery script         (/data/data_persist/boot_restore.sh, survives reset)

 Usage:
   python3 JODU52040_SETUP.py                      # Full one-shot setup
   python3 JODU52040_SETUP.py --password MyPass    # Custom root password
   python3 JODU52040_SETUP.py --reboot-test        # Setup + reboot + verify auto-boot
   python3 JODU52040_SETUP.py --restore-after-reboot
       # Full runtime re-apply over ADB (also enables /etc/shadow & password SSH)
   python3 JODU52040_SETUP.py --force              # Skip firmware version prompt if different

 Persistence summary across normal reboots (NO USB ADB needed after reboot):
   - Auto-restored at every boot by lighttpd -> boot_guard.sh (CAP_SETUID -> uid=0):
       * USB ADB shell (/userdb/data/adbd=1 + 90DB)
       * Telnet (:23 root/password via tel_auth.pl, plus :8023 backup shell)
       * Lighttpd CGI (/cgi-bin/tel.sh & /cgi-bin/status.sh on :443)
       * ACS / TR-069 / FOTA / Heartbeat blocks + watchdog loop + /systemrw/data/hosts
       * /data/data_persist/* (preserved across factory reset)
===========================================================================
"""

import argparse
import base64
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

TESTED_FW_VERSION = "JODU52040_REL_07_27_00_S"
DEFAULT_PASS = "Oelinux123"
HOST_ACS_DOMAINS = (
    "acs.oss.jio.com",
    "jiodeviceheartbeat-v6.jio.com",
    "dev.jiodeviceheartbeat.jio.com",
    "wfr.dinj.jfdca.net",
    "snsv.askeycloud.com",
)

# --------------------------------------------------------------------------- UI
def ok(msg):
    print(f"\033[92m[+]\033[0m {msg}", flush=True)


def warn(msg):
    print(f"\033[93m[!]\033[0m {msg}", flush=True)


def bad(msg):
    print(f"\033[91m[x]\033[0m {msg}", flush=True)


def head(title):
    print(f"\n\033[96m===== {title} =====\033[0m", flush=True)


# ---------------------------------------------------------------------- ADB API
class AdbClient:
    def __init__(self, serial=None):
        self.serial = serial

    def _cmd(self, args, timeout=30):
        base = ["adb"]
        if self.serial:
            base.extend(["-s", self.serial])
        try:
            proc = subprocess.run(
                base + list(args),
                capture_output=True,
                text=True,
                timeout=timeout,
                encoding="utf-8",
                errors="replace",
            )
            return proc.returncode, proc.stdout, proc.stderr
        except subprocess.TimeoutExpired:
            return 124, "", "adb timeout"
        except Exception as exc:
            return 1, "", str(exc)

    def connected_devices(self):
        rc, out, _ = self._cmd(["devices"], timeout=10)
        if rc != 0:
            return []
        devs = []
        for line in out.splitlines()[1:]:
            parts = line.strip().split()
            if len(parts) >= 2 and parts[1] == "device":
                devs.append(parts[0])
        return devs

    def wait_for_device(self, timeout=180, prompt_reset=True):
        devs = self.connected_devices()
        if devs:
            if not self.serial:
                self.serial = devs[0]
            if self.serial in devs:
                return True

        if prompt_reset:
            warn("No ADB device detected yet.")
            warn("If this is a fresh device: hold the RESET button for 3-5s (or power-cycle).")
        else:
            warn("Waiting for ADB device to come back online...")

        t0 = time.time()
        printed_dot = False
        while time.time() - t0 < timeout:
            devs = self.connected_devices()
            target_ready = (self.serial in devs) if self.serial else bool(devs)
            if target_ready:
                if printed_dot:
                    print("", flush=True)
                if not self.serial:
                    self.serial = devs[0]
                return True
            print(".", end="", flush=True)
            printed_dot = True
            time.sleep(2)

        if printed_dot:
            print("", flush=True)
        return False

    def shell(self, cmd, timeout=30):
        rc, out, err = self._cmd(["shell", cmd], timeout=timeout)
        combined = out.strip()
        if err.strip() and not combined:
            combined = err.strip()
        return rc, combined

    def push_file(self, remote_path, content, mode="0644"):
        raw_b64 = base64.b64encode(content.encode("utf-8")).decode("ascii")
        tmp_b64 = f"{remote_path}.tmp.b64"
        parent = os.path.dirname(remote_path) or "/"
        self.shell(f"mkdir -p '{parent}' && : > '{tmp_b64}'")
        chunk_size = 1400
        for idx in range(0, len(raw_b64), chunk_size):
            chunk = raw_b64[idx : idx + chunk_size]
            rc, err = self.shell(f"printf '%s' '{chunk}' >> '{tmp_b64}'")
            if rc != 0:
                raise RuntimeError(f"Failed writing chunk to {tmp_b64}: {err}")
        rc, out = self.shell(
            f"base64 -d '{tmp_b64}' > '{remote_path}' && rm -f '{tmp_b64}' && chmod {mode} '{remote_path}'"
        )
        if rc != 0:
            raise RuntimeError(f"Failed decoding {remote_path}: {out}")

    def forward(self, local_port, remote_port):
        rc, _, err = self._cmd(["forward", f"tcp:{local_port}", f"tcp:{remote_port}"], timeout=10)
        if rc != 0:
            raise RuntimeError(f"adb forward failed ({local_port}->{remote_port}): {err.strip()}")

    def remove_forward(self, local_port):
        self._cmd(["forward", "--remove", f"tcp:{local_port}"], timeout=5)


# ----------------------------------------------------------- Device payloads
def build_boot_restore_script(pw_b64):
    """Build /data/data_persist/boot_restore.sh (runtime & factory-reset recovery)."""
    domains_spaced = " ".join(HOST_ACS_DOMAINS)
    return f"""#!/bin/sh
# JIO JODU52040 reset-proof recovery & runtime setup
# Auto-elevate via systemd-run when invoked without CAP_SYS_ADMIN (e.g. lighttpd_hook / tel.sh)
CAP_CHECK=$(awk '/^CapEff:/{{print $2}}' /proc/self/status 2>/dev/null)
SYSRUN=$(command -v systemd-run 2>/dev/null)
if [ -n "$CAP_CHECK" ] && [ "${{JM_BOOT_ELEVATED:-0}}" != "1" ] && [ -n "$SYSRUN" ]; then
  if ! perl -e 'exit((hex($ARGV[0]) & 0x200000) ? 0 : 1)' "$CAP_CHECK" 2>/dev/null; then
    exec "$SYSRUN" --unit="jodu-boot-restore-$$" --wait --setenv=JM_BOOT_ELEVATED=1 /bin/sh "$0" "$@"
  fi
fi
LK=/tmp/boot_restore.lock
NWAIT=0
while ! mkdir "$LK" 2>/dev/null; do
  NWAIT=$((NWAIT + 1))
  [ "$NWAIT" -ge 15 ] && break
  sleep 1
done
trap 'rmdir "$LK" 2>/dev/null' EXIT

PW_B64="{pw_b64}"
PW=$(printf '%s' "$PW_B64" | base64 -d 2>/dev/null)

mkdir -p /data/data_persist /data/data_persist/sshd /data/lighttpd/cgi-bin /var/run/sshd
mkdir -p /var/empty 2>/dev/null || true

# 1. Persistent ADB & USB composition 90DB
mkdir -p /userdb/data
if [ "$(cat /userdb/data/adbd 2>/dev/null)" != "1" ]; then
  printf '1' > /userdb/data/adbd
  chmod 644 /userdb/data/adbd
fi
if [ "$(cat /systemrw/boot_hsusb_comp 2>/dev/null)" != "90DB" ]; then
  chattr -i /systemrw/boot_hsusb_comp 2>/dev/null
  printf '90DB' > /systemrw/boot_hsusb_comp
  chattr +i /systemrw/boot_hsusb_comp 2>/dev/null
fi

# Check whether current process has CAP_SYS_ADMIN (bit 21 = 0x200000)
HAS_SYSADMIN=0
CAP_HEX=$(awk '/^CapEff:/{{print $2}}' /proc/self/status 2>/dev/null)
if [ -n "$CAP_HEX" ]; then
  if perl -e 'exit((hex($ARGV[0]) & 0x200000) ? 0 : 1)' "$CAP_HEX" 2>/dev/null; then
    HAS_SYSADMIN=1
  fi
fi

# 2. Custom root /etc/shadow (bind-mount when CAP_SYS_ADMIN is present)
if [ ! -s /data/data_persist/shadow.custom ] && [ -n "$PW" ]; then
  while umount /etc/shadow 2>/dev/null; do :; done
  PH=$(cryptpw -m sha512 "$PW")
  awk -v h="$PH" 'BEGIN{{FS=":"; OFS=":"}} {{if ($1=="root") {{$2=h; $3="20010"}} print}}' /etc/shadow > /data/data_persist/shadow.custom.tmp
  if [ -s /data/data_persist/shadow.custom.tmp ]; then
    chmod 600 /data/data_persist/shadow.custom.tmp
    mv -f /data/data_persist/shadow.custom.tmp /data/data_persist/shadow.custom
  fi
fi
if [ "$HAS_SYSADMIN" -eq 1 ] && [ -s /data/data_persist/shadow.custom ]; then
  if ! grep -q '^root:\\$6\\$' /etc/shadow 2>/dev/null || ! grep -q ' /etc/shadow ' /proc/mounts 2>/dev/null; then
    while umount /etc/shadow 2>/dev/null; do :; done
    mount --bind /data/data_persist/shadow.custom /etc/shadow 2>/dev/null
  fi
fi

# 3. ACS / TR-069 & FOTA static config + REST block
AF=/userdb/data/cwmp_path/nv/tr69_conf/app_sys.cfg
if [ -f "$AF" ]; then
  [ -f "${{AF}}.bak" ] || cp -f "$AF" "${{AF}}.bak"
  if ! grep -q '^acsURL=https://127\\.0\\.0\\.1:1/ACS$' "$AF" || ! grep -q '^cwmpEnable=0$' "$AF"; then
    sed -i -e 's|^acsURL=.*|acsURL=https://127.0.0.1:1/ACS|' \\
           -e 's|^cwmpEnable=.*|cwmpEnable=0|' \\
           -e 's|^periodicInformEnable=.*|periodicInformEnable=0|' "$AF"
  fi
fi

# Disarm any pending FOTA staging triggers
rm -f /data/update.zip /data/update.md5 /cache/recovery/command /data/mbimd/update.zip /userdb/data/fota/AskeyFota_Active /userdb/data/fota/otaimg.lock 2>/dev/null
if [ -f /data/reboot-cookie ] && [ "$(cat /data/reboot-cookie 2>/dev/null)" != "0" ]; then
  echo 0 > /data/reboot-cookie 2>/dev/null
fi

# Re-assert uci_restful state if xmap_core is already accepting requests
# Note: keep stock xinetd telnet_enb=0 so busybox telnetd + tel_auth.pl owns port 23 cleanly
if uci_restful -r /restful/engtool/ssh_enb GET 2>/dev/null | grep -q '"Status":"ok"'; then
  uci_restful -r /restful/DEVS/usb_enable PUT '{{"enable":"1"}}' >/dev/null 2>&1
  uci_restful -r /restful/engtool/telnet_enb PUT '{{"enable":"0"}}' >/dev/null 2>&1
  uci_restful -r /restful/engtool/ssh_enb PUT '{{"enable":"1"}}' >/dev/null 2>&1
  uci_restful -r /restful/tr069/enable PUT '{{"enable":"0"}}' >/dev/null 2>&1
  uci_restful -r /restful/tr069/other_info PUT '{{"dataQuota":"2000","runOnStart":"0","syncTimer":"60","deadCnt":"0"}}' >/dev/null 2>&1
  uci_restful -r /restful/tr069/period_info PUT '{{"enable":"0","Interval":"86400","time":"0001-01-01T00:00:00Z"}}' >/dev/null 2>&1
  uci_restful -r /restful/tr069/acs_info PUT '{{"url":"https://127.0.0.1:1/ACS","id":"","pwd":"","connUrl":"http://127.0.0.1:7547","connId":"","connPwd":"","ipprotoVersion":"1"}}' >/dev/null 2>&1
  uci_restful -r /restful/fotaClient/enable PUT '{{"enable":"0"}}' >/dev/null 2>&1
  uci_restful -r /restful/fotaClient/mode PUT '{{"mode":"0","value":"0","time_mode":"0","time1_hh":"0","time1_mm":"0","time2_hh":"5","time2_mm":"0"}}' >/dev/null 2>&1
  uci_restful -r /restful/fotaClient/url PUT '{{"url":"https://127.0.0.1:1/fota","need_cert_key":"0"}}' >/dev/null 2>&1
fi

# 4. Jio Heartbeat persistent config (/data/jio_heartbeat/jdhb.conf)
if [ -f /data/data_persist/jdhb.conf.dead ]; then
  if [ -L /data/jio_heartbeat/jdhb.conf ] || ! grep -q "127.0.0.1" /data/jio_heartbeat/jdhb.conf 2>/dev/null; then
    mkdir -p /data/jio_heartbeat
    rm -f /data/jio_heartbeat/jdhb.conf
    cp -f /data/data_persist/jdhb.conf.dead /data/jio_heartbeat/jdhb.conf
    chmod 644 /data/jio_heartbeat/jdhb.conf
  fi
fi

# 5. Hosts block on /systemrw/data/hosts (write via gid=1001 radio so it works without CAP_DAC_OVERRIDE)
HF=/systemrw/data/hosts
if [ -f "$HF" ]; then
  /usr/bin/perl -e '
    my $hf = shift;
    my @doms = @ARGV;
    $( = "1001 1001"; $) = "1001 1001";
    open(my $in, "<", $hf) or exit 0;
    local $/; my $txt = <$in>; close($in);
    my $add = "";
    for my $d (@doms) {{
      $add .= "127.0.0.1 $d\\n" unless $txt =~ /^127\\.0\\.0\\.1\\s+\\Q$d\\E$/m;
      $add .= "::1 $d\\n" unless $txt =~ /^::1\\s+\\Q$d\\E$/m;
    }}
    if ($add ne "") {{
      open(my $out, ">>", $hf) or exit 0;
      print $out "\\n" if $txt ne "" && $txt !~ /\\n$/;
      print $out $add;
      close($out);
      my $p = fork();
      if (defined($p) && $p == 0) {{ $< = 65534; $> = 65534; exec("killall", "-HUP", "dnsmasq"); exit 0; }}
      waitpid($p, 0) if defined($p);
    }}
  ' "$HF" {domains_spaced} 2>/dev/null
fi

if [ "$HAS_SYSADMIN" -eq 1 ]; then
  if ! grep -q " /etc/hosts " /proc/mounts 2>/dev/null || ! grep -q "acs.oss.jio.com" /etc/hosts 2>/dev/null; then
    while umount /etc/hosts 2>/dev/null; do :; done
    cp -f /etc/hosts /data/data_persist/etc_hosts.blocked
    for DOM in {domains_spaced}; do
      printf '127.0.0.1 %s\\n::1 %s\\n' "$DOM" "$DOM" >> /data/data_persist/etc_hosts.blocked
    done
    chmod 644 /data/data_persist/etc_hosts.blocked
    mount --bind /data/data_persist/etc_hosts.blocked /etc/hosts 2>/dev/null
  fi
fi

# 6. Stop CWMP daemon + kill tr69c (as uid=1000 system) + null-bind & iptables (when permitted)
if systemctl is-active wdl-cwmp.service >/dev/null 2>&1; then
  systemctl stop wdl-cwmp.service 2>/dev/null
fi
/usr/bin/perl -e 'my $p=fork(); if(defined($p)&&$p==0){{ $<=1000;$>=1000; exec("killall","tr69c","tr69_ctrl"); exit 0; }} waitpid($p,0) if defined($p);' 2>/dev/null
if [ "$HAS_SYSADMIN" -eq 1 ]; then
  for BIN in /usr/sbin/tr69c /usr/bin/tr69c; do
    if [ -f "$BIN" ] && ! grep -q " $BIN " /proc/mounts 2>/dev/null; then
      mount --bind /dev/null "$BIN" 2>/dev/null
    fi
  done
  for PORT in 7547 8443; do
    iptables -C OUTPUT -p tcp --dport "$PORT" -j DROP 2>/dev/null || iptables -I OUTPUT 1 -p tcp --dport "$PORT" -j DROP 2>/dev/null
    ip6tables -C OUTPUT -p tcp --dport "$PORT" -j DROP 2>/dev/null || ip6tables -I OUTPUT 1 -p tcp --dport "$PORT" -j DROP 2>/dev/null
  done
fi

# 7. Root Telnet on port 23 (via busybox telnetd + tel_auth.pl) & backup :8023
if netstat -tlnp 2>/dev/null | grep ':23 ' | grep -q 'xinetd'; then
  uci_restful -r /restful/engtool/telnet_enb PUT '{{"enable":"0"}}' >/dev/null 2>&1
  sleep 1
fi
SYSRUN=${{SYSRUN:-$(command -v systemd-run 2>/dev/null)}}
if ! netstat -tlnp 2>/dev/null | grep ':23 ' | grep -q 'busybox'; then
  if [ -x /data/data_persist/tel_auth.pl ]; then
    if [ -n "$SYSRUN" ] && [ "$HAS_SYSADMIN" -eq 1 ]; then
      systemctl reset-failed custom-telnetd23 2>/dev/null || true
      systemctl stop custom-telnetd23 2>/dev/null || true
      "$SYSRUN" --unit=custom-telnetd23 --property=Restart=always --property=RestartSec=5 --property=KillMode=process /bin/busybox telnetd -F -l /data/data_persist/tel_auth.pl -p 23 >/dev/null 2>&1
    else
      busybox telnetd -l /data/data_persist/tel_auth.pl -p 23 2>/dev/null
    fi
  fi
fi
if ! netstat -tlnp 2>/dev/null | grep ':8023 ' | grep -q 'busybox'; then
  if [ -n "$SYSRUN" ] && [ "$HAS_SYSADMIN" -eq 1 ]; then
    systemctl reset-failed custom-telnetd8023 2>/dev/null || true
    systemctl stop custom-telnetd8023 2>/dev/null || true
    "$SYSRUN" --unit=custom-telnetd8023 --property=Restart=always --property=RestartSec=5 --property=KillMode=process /bin/busybox telnetd -F -l /bin/sh -p 8023 >/dev/null 2>&1
  else
    busybox telnetd -l /bin/sh -p 8023 2>/dev/null
  fi
fi

# 8. Custom root SSH server on port 22 (supervised via systemd-run when CAP_SYS_ADMIN is present)
if [ "$HAS_SYSADMIN" -eq 1 ]; then
  if [ ! -f /data/data_persist/sshd/ssh_host_rsa_key ]; then
    ssh-keygen -t rsa -b 2048 -f /data/data_persist/sshd/ssh_host_rsa_key -N '' -q
  fi
  if [ ! -f /data/data_persist/sshd/sshd_config ]; then
    cat > /data/data_persist/sshd/sshd_config <<'EOFSSHD'
Port 22
HostKey /data/data_persist/sshd/ssh_host_rsa_key
PermitRootLogin yes
PasswordAuthentication yes
UsePAM no
StrictModes no
EOFSSHD
  fi
  if ! ps w | grep -q "[d]ata_persist/sshd/sshd_config"; then
    systemctl stop sshd.socket 2>/dev/null
    pkill -f "/usr/sbin/sshd" 2>/dev/null
    sleep 1
    if [ -n "$SYSRUN" ]; then
      systemctl reset-failed custom-sshd 2>/dev/null || true
      systemctl stop custom-sshd 2>/dev/null || true
      "$SYSRUN" --unit=custom-sshd --property=Restart=always --property=RestartSec=5 /usr/sbin/sshd -D -f /data/data_persist/sshd/sshd_config >/dev/null 2>&1
    else
      /usr/sbin/sshd -f /data/data_persist/sshd/sshd_config
    fi
  fi
fi

# 9. Ensure lighttpd CGI + auto-boot hook stay active if factory reset cleared /data/lighttpd
CF=/data/lighttpd/lighttpd_RTL030x.conf
if [ ! -f "$CF" ] && [ -f /etc/lighttpd/lighttpd_RTL030x.conf ]; then
  cp -f /etc/lighttpd/lighttpd_RTL030x.conf "$CF"
fi
if [ -f "$CF" ] && ( ! grep -q "tel|status" "$CF" || ! grep -q "lighttpd_hook.pl" "$CF" ); then
  chattr -i "$CF" 2>/dev/null
  cp -f "$CF" "${{CF}}.new"
  if ! grep -q "tel|status" "${{CF}}.new"; then
    awk '!/alias\\.url/ && /\\/cgi-bin\\/\\|\\/ecne\\// && !done {{print "$HTTP[\\"url\\"] =~ \\"^/cgi-bin/(tel|status)\\\\.sh\\" {{"; print "  alias.url = ( \\"/cgi-bin/\\" => \\"/data/lighttpd/cgi-bin/\\" )"; print "}}"; done=1}} {{print}}' "${{CF}}.new" > "${{CF}}.tmp"
    mv -f "${{CF}}.tmp" "${{CF}}.new"
  fi
  if ! grep -q "lighttpd_hook.pl" "${{CF}}.new"; then
    printf '\\ninclude_shell "/usr/bin/perl /data/data_persist/lighttpd_hook.pl 2>/dev/null || true"\\n' >> "${{CF}}.new"
  fi
  if /usr/sbin/lighttpd -t -f "${{CF}}.new" >/dev/null 2>&1; then
    mv -f "${{CF}}.new" "$CF"
    chown root:root "$CF"
    chmod 644 "$CF"
    chattr +i "$CF" 2>/dev/null
  else
    rm -f "${{CF}}.new"
    chattr +i "$CF" 2>/dev/null
  fi
fi

touch /tmp/boot_restore_done
echo "boot_restore OK ($(date))"
"""


def build_tel_auth_pl():
    """Build /data/data_persist/tel_auth.pl (Telnet :23 auth verified against shadow.custom)."""
    return r"""#!/usr/bin/perl
$| = 1;
while (1) {
    print "\rsdxprairie login: ";
    my $user = <STDIN>;
    exit 1 unless defined $user;
    $user =~ s/[\r\n]+$//;
    next if $user eq "";
    print "Password: ";
    system("stty -echo 2>/dev/null");
    my $pw = <STDIN>;
    system("stty echo 2>/dev/null");
    print "\r\n";
    exit 1 unless defined $pw;
    $pw =~ s/[\r\n]+$//;
    my $ok = 0;
    if ($user eq "root" && open(my $fh, "<", "/data/data_persist/shadow.custom")) {
        while (<$fh>) {
            if (/^root:([^:]+):/) {
                $ok = (crypt($pw, $1) eq $1) ? 1 : 0;
                last;
            }
        }
        close($fh);
    }
    if ($ok) {
        $ENV{HOME} = "/home/root";
        $ENV{PATH} = "/sbin:/bin:/usr/sbin:/usr/bin";
        exec("/bin/sh", "-l");
        exit 0;
    }
    sleep 1;
    print "Login incorrect\r\n";
}
"""


def build_lighttpd_hook_pl():
    """Build /data/data_persist/lighttpd_hook.pl (uses lighttpd CAP_SETUID -> uid=0 on every boot)."""
    return r"""#!/usr/bin/perl
$< = 0;
$> = 0;
$( = 0;
$) = 0;
if (-x "/data/data_persist/boot_guard.sh") {
    my $pid = fork();
    if (defined($pid) && $pid == 0) {
        close(STDIN);
        close(STDOUT);
        close(STDERR);
        open(STDIN, "</dev/null");
        open(STDOUT, ">/dev/null");
        open(STDERR, ">&STDOUT");
        exec("/usr/bin/setsid", "/bin/sh", "/data/data_persist/boot_guard.sh");
        exit(0);
    }
}
exit(0);
"""


def build_boot_guard_script():
    """Build /data/data_persist/boot_guard.sh (persistent root watchdog launched at boot via lighttpd)."""
    return r"""#!/bin/sh
trap '' HUP PIPE

PIDF=/tmp/boot_guard.pid
if [ -f "$PIDF" ]; then
  OLDPID=$(cat "$PIDF" 2>/dev/null)
  if [ -n "$OLDPID" ] && [ "$OLDPID" != "$$" ] && kill -0 "$OLDPID" 2>/dev/null; then
    exit 0
  fi
fi

# Self-elevate into an independent systemd unit so lighttpd httpd_t caps never restrict watchdog checks
CAP_CHECK=$(awk '/^CapEff:/{print $2}' /proc/self/status 2>/dev/null)
SYSRUN=$(command -v systemd-run 2>/dev/null)
if [ -n "$CAP_CHECK" ] && [ "${JM_GUARD_ELEVATED:-0}" != "1" ] && [ -n "$SYSRUN" ]; then
  if ! perl -e 'exit((hex($ARGV[0]) & 0x200000) ? 0 : 1)' "$CAP_CHECK" 2>/dev/null; then
    if ! systemctl is-active jodu-boot-guard >/dev/null 2>&1; then
      systemctl reset-failed jodu-boot-guard 2>/dev/null || true
      exec "$SYSRUN" --unit=jodu-boot-guard --property=Restart=always --property=RestartSec=10 --setenv=JM_GUARD_ELEVATED=1 /bin/sh "$0" "$@"
    fi
    exit 0
  fi
fi

echo $$ > "$PIDF"

sh /data/data_persist/boot_restore.sh >/tmp/boot_guard.log 2>&1

TICK=0
V4_STUCK_CNT=0
LAST_CLAT_HEAL_UP=0
CLAT_HEAL_TRIES=0
while true; do
  NEED_RESTORE=0
  NS=$(netstat -tln 2>/dev/null)
  PSW=$(ps w 2>/dev/null)
  if ! printf '%s\n' "$NS" | grep -q ':23 ' || ! printf '%s\n' "$PSW" | grep -q '[b]usybox.*telnetd.*-p 23'; then
    NEED_RESTORE=1
  elif ! printf '%s\n' "$NS" | grep -q ':8023 '; then
    NEED_RESTORE=1
  elif ! grep -q 'acs.oss.jio.com' /systemrw/data/hosts 2>/dev/null; then
    NEED_RESTORE=1
  elif printf '%s\n' "$PSW" | grep -qE '[t]r69c|[t]r69_ctrl'; then
    NEED_RESTORE=1
  elif [ -f /data/update.zip ] || [ -f /cache/recovery/command ] || [ -f /userdb/data/fota/AskeyFota_Active ]; then
    NEED_RESTORE=1
  elif ! printf '%s\n' "$PSW" | grep -q "[d]ata_persist/sshd/sshd_config"; then
    NEED_RESTORE=1
  fi

  if [ "$NEED_RESTORE" -eq 1 ]; then
    sh /data/data_persist/boot_restore.sh >/tmp/boot_guard.log 2>&1
  fi

  # Check uci_restful every ~60s (and fast ip route CLAT check every ~30s) once xmap_core is running
  if [ $((TICK % 2)) -eq 0 ]; then
    if [ $((TICK % 4)) -eq 0 ] || [ ! -f /tmp/boot_guard_ready ]; then
      T_STAT=$(uci_restful -r /restful/tr069/enable GET 2>/dev/null)
      if echo "$T_STAT" | grep -q '"Status":"ok"'; then
        touch /tmp/boot_guard_ready
        if echo "$T_STAT" | grep -q '"enable":"1"'; then
          sh /data/data_persist/boot_restore.sh >/tmp/boot_guard.log 2>&1
        elif uci_restful -r /restful/fotaClient/enable GET 2>/dev/null | grep -q '"enable":"1"'; then
          sh /data/data_persist/boot_restore.sh >/tmp/boot_guard.log 2>&1
        elif uci_restful -r /restful/engtool/telnet_enb GET 2>/dev/null | grep -q '"enable":"1"'; then
          sh /data/data_persist/boot_restore.sh >/tmp/boot_guard.log 2>&1
        elif uci_restful -r /restful/engtool/ssh_enb GET 2>/dev/null | grep -q '"enable":"0"'; then
          uci_restful -r /restful/engtool/ssh_enb PUT '{"enable":"1"}' >/dev/null 2>&1
        fi
      fi
    fi

    if [ -f /tmp/boot_guard_ready ]; then
      # CLAT_HEAL: Auto-recover post-powercut stuck IPv6-only PDN (router mode, no default IPv4 route / CLAT)
      if ip route 2>/dev/null | grep -q '^default '; then
        V4_STUCK_CNT=0
        CLAT_HEAL_TRIES=0
      else
        CLAT_COND=0
        if uci_restful -r /restful/CoreM/opmode GET 2>/dev/null | grep -q '"mode":"1"'; then
          if uci_restful -r /restful/lte/airplane_mode GET 2>/dev/null | grep -q '"enable":"0"'; then
            if uci_restful -r /restful/qcmap/v6_internet_info GET 2>/dev/null | grep -q '"connect_status":"0"'; then
              V4_STAT=$(uci_restful -r /restful/qcmap/v4_internet_info GET 2>/dev/null)
              if echo "$V4_STAT" | grep -q '"connect_status":"3"' && echo "$V4_STAT" | grep -q '"clat_capable":"0"'; then
                CLAT_COND=1
              fi
            fi
          fi
        fi
        if [ "$CLAT_COND" -eq 1 ]; then
          V4_STUCK_CNT=$((V4_STUCK_CNT + 1))
          NOW_UP=$(cut -d. -f1 /proc/uptime 2>/dev/null || echo 0)
          [ "$NOW_UP" -eq "$NOW_UP" ] 2>/dev/null || NOW_UP=0
          UP_DIFF=$((NOW_UP - LAST_CLAT_HEAL_UP))
          CAN_HEAL=0
          [ "$LAST_CLAT_HEAL_UP" -eq 0 ] && CAN_HEAL=1
          [ "$UP_DIFF" -ge 600 ] && CAN_HEAL=1
          if [ "$V4_STUCK_CNT" -ge 3 ] && [ "$CLAT_HEAL_TRIES" -lt 3 ] && [ "$CAN_HEAL" -eq 1 ]; then
            echo "$(date) [up=${NOW_UP}s try=$((CLAT_HEAL_TRIES + 1))] Stuck IPv6-only/no-CLAT detected; cycling airplane_mode" >> /tmp/clat_heal.log
            uci_restful -r /restful/lte/airplane_mode PUT '{"enable":"1"}' >/dev/null 2>&1
            sleep 4
            uci_restful -r /restful/lte/airplane_mode PUT '{"enable":"0"}' >/dev/null 2>&1
            LAST_CLAT_HEAL_UP="$NOW_UP"
            CLAT_HEAL_TRIES=$((CLAT_HEAL_TRIES + 1))
            V4_STUCK_CNT=0
          fi
        else
          V4_STUCK_CNT=0
        fi
      fi
    fi
  fi

  TICK=$((TICK + 1))
  sleep 15
done
"""


def build_tel_cgi():
    """CGI /cgi-bin/tel.sh (elevates to uid=0 via lighttpd CAP_SETUID + Perl)."""
    return r"""#!/bin/sh
echo "Content-Type: text/plain"
echo ""
echo "cgi-uid=$(id -u)"
if [ "$(id -u)" -eq 0 ] && [ -x /data/data_persist/boot_restore.sh ]; then
  sh /data/data_persist/boot_restore.sh
elif [ -x /usr/bin/perl ] && [ -x /data/data_persist/boot_restore.sh ]; then
  /usr/bin/perl -e '$<=0;$>=0;$(=0;$)=0; exec("/bin/sh","/data/data_persist/boot_restore.sh");' 2>&1
else
  echo "tr069_disable:  $(uci_restful -r /restful/tr069/enable PUT '{"enable":"0"}' 2>&1)"
fi
"""


def build_status_cgi():
    """CGI /cgi-bin/status.sh (read-only status overview via HTTPS)."""
    return r"""#!/bin/sh
echo "Content-Type: text/plain"
echo ""
echo "cgi-uid=$(id -u)"
echo "adbd_flag=$(cat /userdb/data/adbd 2>/dev/null)"
echo "usb_comp=$(cat /systemrw/boot_hsusb_comp 2>/dev/null)"
echo "telnet_enb=$(uci_restful -r /restful/engtool/telnet_enb GET 2>&1)"
echo "ssh_enb=$(uci_restful -r /restful/engtool/ssh_enb GET 2>&1)"
echo "tr069_enable=$(uci_restful -r /restful/tr069/enable GET 2>&1)"
echo "fota_enable=$(uci_restful -r /restful/fotaClient/enable GET 2>&1)"
echo "boot_restore_done=$( [ -f /tmp/boot_restore_done ] && echo yes || echo no )"
echo "boot_guard_alive=$( [ -f /tmp/boot_guard.pid ] && kill -0 $(cat /tmp/boot_guard.pid) 2>/dev/null && echo yes || echo no )"
echo "shadow_mounted=$( grep -q ' /etc/shadow ' /proc/mounts 2>/dev/null && echo yes || echo no )"
"""


# --------------------------------------------------------------- Device helpers
def configure_shadow(adb, pw_b64):
    cmd = f"""
set -e
while umount /etc/shadow 2>/dev/null; do :; done
PW=$(printf '%s' '{pw_b64}' | base64 -d)
PH=$(cryptpw -m sha512 "$PW")
mkdir -p /data/data_persist
awk -v h="$PH" 'BEGIN{{FS=":"; OFS=":"}} {{if ($1=="root") {{$2=h; $3="20010"}} print}}' /etc/shadow > /data/data_persist/shadow.custom.tmp
[ -s /data/data_persist/shadow.custom.tmp ]
chmod 600 /data/data_persist/shadow.custom.tmp
mv -f /data/data_persist/shadow.custom.tmp /data/data_persist/shadow.custom
mount --bind /data/data_persist/shadow.custom /etc/shadow
grep -c '^root:\\$6\\$' /etc/shadow
"""
    rc, out = adb.shell(cmd, timeout=20)
    if rc != 0 or not out.endswith("1"):
        raise RuntimeError(f"Failed setting /etc/shadow root password: {out}")


def configure_heartbeat_and_hosts(adb):
    domains_spaced = " ".join(HOST_ACS_DOMAINS)
    cmd = f"""
set -e
SRC=/etc/jdhb.conf
if [ ! -f "$SRC" ] && [ -f /data/jio_heartbeat/jdhb.conf ] && [ ! -L /data/jio_heartbeat/jdhb.conf ]; then
  SRC=/data/jio_heartbeat/jdhb.conf
fi
mkdir -p /data/data_persist /data/jio_heartbeat
sed -e 's|"url":"https://[^"]*"|"url":"https://127.0.0.1"|g' \\
    -e 's|"additional_server_config":"[^"]*"|"additional_server_config":"127.0.0.1"|' "$SRC" > /data/data_persist/jdhb.conf.dead
chmod 644 /data/data_persist/jdhb.conf.dead
rm -f /data/jio_heartbeat/jdhb.conf
cp -f /data/data_persist/jdhb.conf.dead /data/jio_heartbeat/jdhb.conf
chmod 644 /data/jio_heartbeat/jdhb.conf

HF=/systemrw/data/hosts
if [ -f "$HF" ]; then
  for DOM in {domains_spaced}; do
    if ! grep -q "^127\\.0\\.0\\.1[[:space:]]\\+$DOM$" "$HF"; then
      printf '127.0.0.1 %s\\n' "$DOM" >> "$HF"
    fi
    if ! grep -q "^::1[[:space:]]\\+$DOM$" "$HF"; then
      printf '::1 %s\\n' "$DOM" >> "$HF"
    fi
  done
  killall -HUP dnsmasq 2>/dev/null || true
fi

while umount /etc/hosts 2>/dev/null; do :; done
cp -f /etc/hosts /data/data_persist/etc_hosts.blocked
for DOM in {domains_spaced}; do
  printf '127.0.0.1 %s\\n::1 %s\\n' "$DOM" "$DOM" >> /data/data_persist/etc_hosts.blocked
done
chmod 644 /data/data_persist/etc_hosts.blocked
mount --bind /data/data_persist/etc_hosts.blocked /etc/hosts
echo OK
"""
    rc, out = adb.shell(cmd, timeout=20)
    if rc != 0 or "OK" not in out:
        raise RuntimeError(f"Failed configuring heartbeat/hosts: {out}")


def patch_lighttpd(adb):
    cmd = """
set -e
mkdir -p /data/lighttpd /data/lighttpd/cgi-bin
CF=/data/lighttpd/lighttpd_RTL030x.conf
if [ ! -f "$CF" ] && [ -f /etc/lighttpd/lighttpd_RTL030x.conf ]; then
  cp -f /etc/lighttpd/lighttpd_RTL030x.conf "$CF"
fi
if [ ! -f "$CF" ]; then
  echo "NO_CONF"
  exit 1
fi
if grep -q "tel|status" "$CF" && grep -q "lighttpd_hook.pl" "$CF"; then
  /usr/sbin/lighttpd -t -f "$CF" >/dev/null 2>&1
  chattr -i "$CF" 2>/dev/null || true
  chown root:root "$CF"
  chmod 644 "$CF"
  chattr +i "$CF" 2>/dev/null || true
  if ! netstat -tln 2>/dev/null | grep -q ":443 "; then
    systemctl restart lighttpd 2>/dev/null || true
  fi
  echo "ALREADY_PATCHED"
  exit 0
fi

chattr -i "$CF" 2>/dev/null || true
cp -f "$CF" "${CF}.new"
if ! grep -q "tel|status" "${CF}.new"; then
  awk '!/alias\\.url/ && /\\/cgi-bin\\/\\|\\/ecne\\// && !done {print "$HTTP[\\"url\\"] =~ \\"^/cgi-bin/(tel|status)\\\\.sh\\" {"; print "  alias.url = ( \\"/cgi-bin/\\" => \\"/data/lighttpd/cgi-bin/\\" )"; print "}"; done=1} {print}' "${CF}.new" > "${CF}.tmp"
  mv -f "${CF}.tmp" "${CF}.new"
fi
if ! grep -q "lighttpd_hook.pl" "${CF}.new"; then
  printf '\\ninclude_shell "/usr/bin/perl /data/data_persist/lighttpd_hook.pl 2>/dev/null || true"\\n' >> "${CF}.new"
fi
if ! /usr/sbin/lighttpd -t -f "${CF}.new"; then
  rm -f "${CF}.new"
  chattr +i "$CF" 2>/dev/null || true
  echo "SYNTAX_FAIL"
  exit 1
fi
mv -f "${CF}.new" "$CF"
chown root:root "$CF"
chmod 644 "$CF"
chattr +i "$CF" 2>/dev/null || true
systemctl restart lighttpd 2>/dev/null || true
echo "PATCHED_OK"
"""
    rc, out = adb.shell(cmd, timeout=25)
    if rc != 0 or ("PATCHED_OK" not in out and "ALREADY_PATCHED" not in out):
        raise RuntimeError(f"Lighttpd patch failed: {out}")
    return "ALREADY_PATCHED" if "ALREADY_PATCHED" in out else "PATCHED_OK"


def wait_for_uci_restful(adb, timeout=180):
    warn("Waiting for xmap_core (uci_restful modules) to become ready...")
    t0 = time.time()
    cmd = (
        "uci_restful -r /restful/DEVS/usb_enable GET; "
        "uci_restful -r /restful/engtool/telnet_enb GET; "
        "uci_restful -r /restful/tr069/enable GET"
    )
    while time.time() - t0 < timeout:
        _, out = adb.shell(cmd, timeout=15)
        if (
            '"ModuleCommand":"/DEVS/usb_enable"' in out
            and '"ModuleCommand":"/engtool/telnet_enb"' in out
            and '"ModuleCommand":"/tr069/enable"' in out
            and out.count('"Status":"ok"') >= 3
        ):
            return int(time.time() - t0)
        time.sleep(3)
    return None


def wait_for_web_and_ports(adb, require_telnet=False, timeout=90):
    warn("Waiting for network services (lighttpd :443" + (", telnet :23" if require_telnet else "") + ") to settle...")
    t0 = time.time()
    while time.time() - t0 < timeout:
        _, out = adb.shell("netstat -tln 2>/dev/null | grep -E ':22 |:23 |:443 '", timeout=10)
        if ":443 " in out and (not require_telnet or ":23 " in out):
            return int(time.time() - t0)
        time.sleep(3)
    return None


def apply_uci_restful_settings(adb):
    calls = [
        ("usb_enable", "uci_restful -r /restful/DEVS/usb_enable PUT '{\"enable\":\"1\"}'"),
        # Disable stock xinetd on :23 so boot_guard/boot_restore serves busybox telnetd + tel_auth.pl
        ("telnet_enb", "uci_restful -r /restful/engtool/telnet_enb PUT '{\"enable\":\"0\"}'"),
        ("ssh_enb", "uci_restful -r /restful/engtool/ssh_enb PUT '{\"enable\":\"1\"}'"),
        ("tr069_enable", "uci_restful -r /restful/tr069/enable PUT '{\"enable\":\"0\"}'"),
        (
            "tr069_other",
            "uci_restful -r /restful/tr069/other_info PUT "
            "'{\"dataQuota\":\"2000\",\"runOnStart\":\"0\",\"syncTimer\":\"60\",\"deadCnt\":\"0\"}'",
        ),
        (
            "tr069_period",
            "uci_restful -r /restful/tr069/period_info PUT "
            "'{\"enable\":\"0\",\"Interval\":\"86400\",\"time\":\"0001-01-01T00:00:00Z\"}'",
        ),
        (
            "tr069_acs_info",
            "uci_restful -r /restful/tr069/acs_info PUT "
            "'{\"url\":\"https://127.0.0.1:1/ACS\",\"id\":\"\",\"pwd\":\"\","
            "\"connUrl\":\"http://127.0.0.1:7547\",\"connId\":\"\",\"connPwd\":\"\","
            "\"ipprotoVersion\":\"1\"}'",
        ),
        ("fota_enable", "uci_restful -r /restful/fotaClient/enable PUT '{\"enable\":\"0\"}'"),
        (
            "fota_mode",
            "uci_restful -r /restful/fotaClient/mode PUT "
            "'{\"mode\":\"0\",\"value\":\"0\",\"time_mode\":\"0\",\"time1_hh\":\"0\",\"time1_mm\":\"0\",\"time2_hh\":\"5\",\"time2_mm\":\"0\"}'",
        ),
        (
            "fota_url",
            "uci_restful -r /restful/fotaClient/url PUT '{\"url\":\"https://127.0.0.1:1/fota\",\"need_cert_key\":\"0\"}'",
        ),
    ]
    results = {}
    for name, cmd in calls:
        _, out = adb.shell(cmd, timeout=15)
        results[name] = out
        if '"Status":"success"' not in out and '"Status":"ok"' not in out.lower():
            # Keep detailed error so caller can inspect, though some endpoints return Status:success
            if '"Status":"fail"' in out:
                raise RuntimeError(f"uci_restful {name} failed: {out}")
    return results


# ------------------------------------------------------- Live socket checks
def _drain_telnet(sock, secs=1.2):
    sock.settimeout(0.25)
    t0 = time.time()
    buf = b""
    while time.time() - t0 < secs:
        try:
            chunk = sock.recv(4096)
            if not chunk:
                break
            # Answer DO/DONT with WONT and WILL/WONT with DONT minimally
            reply = bytearray()
            i = 0
            while i < len(chunk):
                if chunk[i] == 255 and i + 2 < len(chunk):
                    cmd, opt = chunk[i + 1], chunk[i + 2]
                    if cmd == 253:  # DO -> WONT
                        reply.extend((255, 252, opt))
                    elif cmd == 251:  # WILL -> DO (or DONT)
                        reply.extend((255, 253, opt))
                    i += 3
                else:
                    buf += bytes((chunk[i],))
                    i += 1
            if reply:
                sock.sendall(bytes(reply))
        except socket.timeout:
            continue
        except OSError:
            break
    return buf.decode("utf-8", "replace")


def check_telnet_login_23(adb, password):
    local_port = 23230
    adb.forward(local_port, 23)
    try:
        with socket.create_connection(("127.0.0.1", local_port), timeout=8) as s:
            banner = _drain_telnet(s, 2.0)
            if "login:" not in banner.lower():
                s.sendall(b"\n")
                banner += _drain_telnet(s, 1.5)
            s.sendall(b"root\n")
            prompt = _drain_telnet(s, 1.5)
            if "password" in prompt.lower():
                s.sendall((password + "\n").encode("utf-8"))
                after_pw = _drain_telnet(s, 2.0)
            else:
                after_pw = prompt
            s.sendall(b"id\n")
            out = _drain_telnet(s, 1.2)
            s.sendall(b"exit\n")
            full = banner + prompt + after_pw + out
            return "uid=0(root)" in full, full.strip()
    except Exception as exc:
        return False, str(exc)
    finally:
        adb.remove_forward(local_port)


def check_telnet_8023(adb):
    local_port = 23802
    adb.forward(local_port, 8023)
    try:
        with socket.create_connection(("127.0.0.1", local_port), timeout=6) as s:
            _ = _drain_telnet(s, 1.0)
            s.sendall(b"id\n")
            out = _drain_telnet(s, 1.2)
            s.sendall(b"exit\n")
            return "uid=0(root)" in out, out.strip()
    except Exception as exc:
        return False, str(exc)
    finally:
        adb.remove_forward(local_port)


def check_ssh_22(adb):
    local_port = 22220
    adb.forward(local_port, 22)
    try:
        with socket.create_connection(("127.0.0.1", local_port), timeout=6) as s:
            s.settimeout(4)
            banner = s.recv(256).decode("utf-8", "replace").strip()
            return banner.startswith("SSH-2.0-"), banner
    except Exception as exc:
        return False, str(exc)
    finally:
        adb.remove_forward(local_port)


def check_cgi_https(adb, path, retries=3):
    local_port = 24443
    ctx = ssl._create_unverified_context()
    last_err = "unknown"
    for attempt in range(retries):
        adb.forward(local_port, 443)
        try:
            req = urllib.request.Request(f"https://127.0.0.1:{local_port}{path}")
            with urllib.request.urlopen(req, timeout=20, context=ctx) as resp:
                body = resp.read().decode("utf-8", "replace").strip()
                if "tel.sh" in path and "boot_restore OK" not in body:
                    return False, f"HTTP {resp.status} without root boot_restore OK: {body[:120]}"
                return resp.status == 200, f"HTTP {resp.status} ({len(body)} bytes)"
        except urllib.error.HTTPError as exc:
            return False, f"HTTP {exc.code}: {exc.reason}"
        except Exception as exc:
            last_err = str(exc)
            if attempt + 1 < retries:
                time.sleep(3)
        finally:
            adb.remove_forward(local_port)
    return False, last_err


# --------------------------------------------------------------- Verification
def wait_for_boot_guard(adb, timeout=60):
    warn("Waiting for lighttpd auto-boot root guard (boot_guard.sh) to settle...")
    t0 = time.time()
    cmd = (
        "[ -f /tmp/boot_guard.pid ] && kill -0 $(cat /tmp/boot_guard.pid) 2>/dev/null && "
        "[ -f /tmp/boot_restore_done ] && "
        "netstat -tlnp 2>/dev/null | grep ':23 ' | grep -q 'busybox' && "
        "grep -q 'acs.oss.jio.com' /systemrw/data/hosts 2>/dev/null && echo GUARD_READY"
    )
    while time.time() - t0 < timeout:
        _, out = adb.shell(cmd, timeout=10)
        if "GUARD_READY" in out:
            return int(time.time() - t0)
        time.sleep(3)
    return None


def run_verification(adb, password, check_runtime=True, after_reboot_auto=False):
    head("VERIFICATION")
    all_ok = True

    def record(label, passed, detail=""):
        nonlocal all_ok
        if passed:
            ok(f"{label}: OK" + (f" ({detail})" if detail else ""))
        else:
            bad(f"{label}: FAIL" + (f" ({detail})" if detail else ""))
            all_ok = False

    _, out = adb.shell("cat /userdb/data/adbd 2>/dev/null")
    record("Persistent ADB (/userdb/data/adbd)", out == "1", out or "missing")

    _, out = adb.shell("cat /systemrw/boot_hsusb_comp 2>/dev/null")
    record("USB comp (/systemrw/boot_hsusb_comp)", out == "90DB", out or "missing")

    _, out = adb.shell("cat /sys/kernel/config/usb_gadget/g1/idProduct 2>/dev/null")
    record("Live USB gadget", "90db" in out.lower(), out or "missing")

    for label, ep, needle in (
        ("REST /DEVS/usb_enable", "/restful/DEVS/usb_enable", '"enable":"1"'),
        ("REST /engtool/telnet_enb (stock off)", "/restful/engtool/telnet_enb", '"enable":"0"'),
        ("REST /engtool/ssh_enb", "/restful/engtool/ssh_enb", '"enable":"1"'),
        ("REST /tr069/enable", "/restful/tr069/enable", '"enable":"0"'),
        ("REST /tr069/acs_info", "/restful/tr069/acs_info", "127.0.0.1"),
        ("REST /fotaClient/enable", "/restful/fotaClient/enable", '"enable":"0"'),
    ):
        _, out = adb.shell(f"uci_restful -r {ep} GET", timeout=10)
        record(label, needle in out, out[:90])

    _, cfg = adb.shell("grep -E '^(acsURL|cwmpEnable|periodicInformEnable)=' /userdb/data/cwmp_path/nv/tr69_conf/app_sys.cfg 2>/dev/null")
    cfg_ok = (
        "acsURL=https://127.0.0.1:1/ACS" in cfg
        and "cwmpEnable=0" in cfg
        and "periodicInformEnable=0" in cfg
    )
    record("TR-069 app_sys.cfg blocked", cfg_ok, cfg.replace("\n", " | "))

    _, hb = adb.shell(
        "[ ! -L /data/jio_heartbeat/jdhb.conf ] && grep -q '127.0.0.1' /data/jio_heartbeat/jdhb.conf && echo FILE_BLOCKED"
    )
    record("Jio heartbeat jdhb.conf", "FILE_BLOCKED" in hb, hb or "symlink or live URL")

    _, cwmp_state = adb.shell("systemctl is-active wdl-cwmp.service 2>/dev/null || echo inactive")
    _, tr69_ps = adb.shell("ps w | grep -E '[t]r69c|[t]r69_ctrl' || echo NONE")
    record("CWMP service inactive", "inactive" in cwmp_state and tr69_ps == "NONE", f"{cwmp_state}/{tr69_ps}")

    _, light_chk = adb.shell(
        "grep -q 'tel|status' /data/lighttpd/lighttpd_RTL030x.conf && "
        "grep -q 'lighttpd_hook.pl' /data/lighttpd/lighttpd_RTL030x.conf && "
        "ls -l /data/lighttpd/cgi-bin/tel.sh"
    )
    record("Lighttpd CGI + boot hook", "tel.sh" in light_chk, "alias.url + include_shell + tel.sh" if "tel.sh" in light_chk else "missing")

    for cgi_path in ("/cgi-bin/status.sh", "/cgi-bin/tel.sh"):
        passed, detail = check_cgi_https(adb, cgi_path)
        record(f"HTTPS {cgi_path}", passed, detail)

    if check_runtime:
        _, guard_chk = adb.shell("[ -f /tmp/boot_guard.pid ] && kill -0 $(cat /tmp/boot_guard.pid) 2>/dev/null && echo ALIVE")
        record("Auto-boot guard daemon", "ALIVE" in guard_chk, guard_chk or "not running")

        _, hosts_cnt = adb.shell("grep -c 'acs.oss.jio.com' /systemrw/data/hosts 2>/dev/null")
        record("DNS hosts (/systemrw/data/hosts)", hosts_cnt.isdigit() and int(hosts_cnt) >= 2, f"{hosts_cnt} entries")

        if not after_reboot_auto:
            _, etc_hosts_cnt = adb.shell("grep -c 'acs.oss.jio.com' /etc/hosts 2>/dev/null")
            record("Local /etc/hosts block", etc_hosts_cnt.isdigit() and int(etc_hosts_cnt) >= 2, f"{etc_hosts_cnt} entries")

        _, t23_proc = adb.shell("netstat -tlnp 2>/dev/null | grep ':23 '")
        record("Port :23 busybox telnetd", "busybox" in t23_proc, t23_proc.strip())

        t23_ok, t23_detail = check_telnet_login_23(adb, password)
        record("Telnet :23 root login", t23_ok, "uid=0(root)" if t23_ok else t23_detail.splitlines()[-1] if t23_detail else "failed")

        t8023_ok, t8023_detail = check_telnet_8023(adb)
        record("Telnet :8023 backup shell", t8023_ok, "uid=0(root)" if t8023_ok else t8023_detail)

        ssh_ok, ssh_detail = check_ssh_22(adb)
        record("SSH :22 listener", ssh_ok, ssh_detail)
    else:
        _, ports = adb.shell("netstat -tln 2>/dev/null | grep -E ':22 |:23 '")
        record("Persistent :23 listener", ":23 " in ports)
        record("Persistent :22 socket", ":22 " in ports)

    return all_ok


# ------------------------------------------------------------------ Flows
def do_restore_after_reboot(adb, password):
    head("RESTORE AFTER REBOOT")
    _, exists = adb.shell("[ -x /data/data_persist/boot_restore.sh ] && echo OK")
    if "OK" not in exists:
        bad("/data/data_persist/boot_restore.sh not found. Run full setup first.")
        return 1

    ready_s = wait_for_uci_restful(adb, timeout=180)
    if ready_s is None:
        warn("uci_restful still not responding after 180s; continuing runtime restore anyway.")
    else:
        ok(f"uci_restful ready (waited {ready_s}s)")

    ports_s = wait_for_web_and_ports(adb, require_telnet=False, timeout=90)
    if ports_s is not None:
        ok(f"Network services ready (waited {ports_s}s)")

    rc, out = adb.shell("sh /data/data_persist/boot_restore.sh", timeout=40)
    print(out)
    if rc != 0:
        bad(f"boot_restore.sh exited with rc={rc}")
        return 1

    adb.shell("[ -f /tmp/boot_guard.pid ] && kill -0 $(cat /tmp/boot_guard.pid) 2>/dev/null || /usr/bin/setsid /bin/sh /data/data_persist/boot_guard.sh </dev/null >/dev/null 2>&1 &", timeout=10)
    time.sleep(1)

    all_ok = run_verification(adb, password, check_runtime=True)
    return 0 if all_ok else 1


def do_full_setup(adb, password, reboot_test=False):
    pw_b64 = base64.b64encode(password.encode("utf-8")).decode("ascii")

    head("STEP 1 — Immediate persistent ADB, shadow, heartbeat, hosts, guard & CGI")
    rc, out = adb.shell(
        "mkdir -p /userdb/data && printf '1' > /userdb/data/adbd && chmod 644 /userdb/data/adbd && "
        "chattr -i /systemrw/boot_hsusb_comp 2>/dev/null; printf '90DB' > /systemrw/boot_hsusb_comp && "
        "chattr +i /systemrw/boot_hsusb_comp 2>/dev/null; "
        "cat /userdb/data/adbd; echo ''; cat /systemrw/boot_hsusb_comp"
    )
    if rc != 0 or "1" not in out or "90DB" not in out:
        bad(f"Failed enabling persistent ADB: {out}")
        return 1
    ok("Persistent ADB enabled (/userdb/data/adbd=1, boot_hsusb_comp=90DB locked)")

    configure_shadow(adb, pw_b64)
    ok("Root /etc/shadow password configured & bind-mounted (/data/data_persist/shadow.custom)")

    configure_heartbeat_and_hosts(adb)
    ok("Jio Heartbeat jdhb.conf, /etc/hosts & /systemrw/data/hosts blocked")

    adb.push_file("/data/data_persist/tel_auth.pl", build_tel_auth_pl(), mode="0755")
    adb.push_file("/data/data_persist/boot_restore.sh", build_boot_restore_script(pw_b64), mode="0755")
    adb.push_file("/data/data_persist/boot_guard.sh", build_boot_guard_script(), mode="0755")
    adb.push_file("/data/data_persist/lighttpd_hook.pl", build_lighttpd_hook_pl(), mode="0755")
    ok("Deployed tel_auth.pl, boot_restore.sh, boot_guard.sh & lighttpd_hook.pl (factory-reset-proof)")

    adb.push_file("/data/lighttpd/cgi-bin/tel.sh", build_tel_cgi(), mode="0755")
    adb.push_file("/data/lighttpd/cgi-bin/status.sh", build_status_cgi(), mode="0755")
    patch_status = patch_lighttpd(adb)
    ok(f"Lighttpd CGI & auto-boot hook validated ({patch_status}, /data/lighttpd/lighttpd_RTL030x.conf)")

    head("STEP 2 — Waiting for xmap_core & applying native persistent settings")
    waited = wait_for_uci_restful(adb, timeout=180)
    if waited is None:
        bad("Timed out waiting for xmap_core (uci_restful). Is the device booting normally?")
        return 1
    ok(f"xmap_core ready (waited {waited}s)")

    apply_uci_restful_settings(adb)
    ok("uci_restful persistent flags applied (usb_enable=1, stock telnet_enb=0, ssh_enb=1, tr069=0, fota=0)")

    ports_s = wait_for_web_and_ports(adb, require_telnet=False, timeout=90)
    if ports_s is not None:
        ok(f"Network services ready (waited {ports_s}s)")

    head("STEP 3 — Ensuring boot_restore.sh + boot_guard.sh active & verifying")
    rc, out = adb.shell("sh /data/data_persist/boot_restore.sh", timeout=40)
    print(out)
    if rc != 0:
        bad(f"boot_restore.sh failed (rc={rc})")
        return 1

    adb.shell("[ -f /tmp/boot_guard.pid ] && kill -0 $(cat /tmp/boot_guard.pid) 2>/dev/null || /usr/bin/setsid /bin/sh /data/data_persist/boot_guard.sh </dev/null >/dev/null 2>&1 &", timeout=10)
    time.sleep(2)
    initial_ok = run_verification(adb, password, check_runtime=True, after_reboot_auto=False)
    if not initial_ok:
        bad("One or more pre-reboot checks failed.")
        return 1

    if reboot_test:
        head("STEP 4 — Reboot test (/sbin/sys_reboot — ZERO manual restore)")
        warn("Triggering clean reboot via /sbin/sys_reboot ...")
        adb.shell("sync; sync; /sbin/sys_reboot", timeout=15)
        time.sleep(8)

        if not adb.wait_for_device(timeout=180, prompt_reset=False):
            bad("ADB did not come back automatically within 180s after reboot!")
            return 1
        ok("ADB reconnected automatically after reboot without pressing RESET!")

        ready_s = wait_for_uci_restful(adb, timeout=180)
        if ready_s is None:
            bad("xmap_core did not become ready within 180s after reboot!")
            return 1
        ok(f"xmap_core ready after reboot (waited {ready_s}s)")

        ports_s = wait_for_web_and_ports(adb, require_telnet=False, timeout=90)
        if ports_s is not None:
            ok(f"Network services settled after reboot (waited {ports_s}s)")

        guard_s = wait_for_boot_guard(adb, timeout=60)
        if guard_s is None:
            warn("boot_guard.sh not yet ready within 60s; running verification anyway.")
        else:
            ok(f"Auto-boot root guard active automatically after reboot (waited {guard_s}s)")

        # Verify ALL features (including Telnet root password, :8023, hosts, ACS/FOTA kill) WITHOUT manual restore!
        post_ok = run_verification(adb, password, check_runtime=True, after_reboot_auto=True)
        if not post_ok:
            bad("One or more post-reboot automatic checks failed!")
            return 1
        ok("ALL features (Telnet :23 root login, :8023, hosts & ACS/FOTA block) auto-restored on reboot without ADB!")

    head("SETUP COMPLETE")
    print(
        f"""
===========================================================================
 JIO JODU52040 SETUP COMPLETE (ZERO-ADB ETHERNET AUTO-BOOT READY)
---------------------------------------------------------------------------
 Root password      : {password}
 Auto-enabled on every boot (no USB ADB or manual trigger needed):
   * Telnet root    : telnet 192.168.225.1 (port 23, user root / {password})
   * Telnet backup  : telnet 192.168.225.1 8023 (passwordless root shell)
   * Root SSH       : ssh root@192.168.225.1 (port 22, auto-supervised via systemd)
   * USB ADB        : adb shell (root, no RESET button needed)
   * ACS / FOTA     : DISABLED + active guard daemon (/data/data_persist/boot_guard.sh)
   * Powercut heal  : Auto-recovers stuck IPv6-only/no-CLAT WAN state in Router mode
   * Web CGI hooks  : https://192.168.225.1/cgi-bin/status.sh & tel.sh (uid=0)
   * Reset recovery : /data/data_persist/boot_restore.sh (survives factory reset)
 Tip: Run --restore-after-reboot anytime over USB ADB if manual recovery is needed.
===========================================================================
""",
        flush=True,
    )
    return 0


def print_compatibility_warning():
    warn(f"WARNING: Tested ONLY on JIO JODU52040 (HW_V1.3) running firmware {TESTED_FW_VERSION}.")
    warn("Use on other hardware revisions or firmware builds at your own risk.")


def check_device_compatibility(adb, force=False):
    _, fw_ver = adb.shell("cat /etc/version 2>/dev/null || echo unknown", timeout=10)
    _, machine = adb.shell("cat /sys/devices/soc0/machine 2>/dev/null || uname -m", timeout=10)
    fw_ver = fw_ver.strip() or "unknown"
    machine = machine.strip() or "unknown"
    if TESTED_FW_VERSION in fw_ver:
        ok(f"Detected firmware: {fw_ver} (SoC: {machine}) — matches tested baseline.")
        return True

    warn(f"Detected firmware '{fw_ver}' (SoC: '{machine}') != tested '{TESTED_FW_VERSION}'.")
    if force:
        warn("--force supplied; continuing despite firmware mismatch.")
        return True
    try:
        ans = input("Continue anyway? [y/N]: ").strip().lower()
    except EOFError:
        ans = ""
    if ans in ("y", "yes"):
        return True
    bad("Aborted due to firmware mismatch (pass --force to override).")
    return False


def main():
    parser = argparse.ArgumentParser(description="Jio JODU52040 all-in-one persistent setup")
    parser.add_argument("--password", default=DEFAULT_PASS, help=f"Root password (default: {DEFAULT_PASS})")
    parser.add_argument("--serial", default=None, help="Optional ADB serial if multiple devices attached")
    parser.add_argument("--reboot-test", action="store_true", help="Reboot after setup and verify persistence + restore")
    parser.add_argument(
        "--restore-after-reboot",
        action="store_true",
        help="Re-apply runtime /etc/shadow, root sshd, :8023 telnetd, and tr69c null-bind",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help=f"Skip prompt if device firmware does not match {TESTED_FW_VERSION}",
    )
    args = parser.parse_args()

    print_compatibility_warning()

    if not shutil.which("adb"):
        bad("'adb' command not found in PATH.")
        warn("Install Android Platform Tools (Windows: https://developer.android.com/tools/releases/platform-tools,")
        warn("Linux: 'sudo apt install android-tools-adb' or 'sudo apt install adb', macOS: 'brew install android-platform-tools').")
        return 1

    head("STEP 0 — ADB device check")
    adb = AdbClient(serial=args.serial)
    if not adb.wait_for_device(timeout=180, prompt_reset=True):
        bad("Timed out waiting for ADB device.")
        return 1
    ok(f"ADB connected (serial={adb.serial})")

    if not check_device_compatibility(adb, force=args.force):
        return 1

    try:
        if args.restore_after_reboot:
            return do_restore_after_reboot(adb, args.password)
        return do_full_setup(adb, args.password, reboot_test=args.reboot_test)
    except Exception as exc:
        bad(f"Setup error: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
