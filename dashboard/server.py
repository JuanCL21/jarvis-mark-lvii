"""
dashboard/server.py — JARVIS Local HTTP Dashboard

HTTPS on port 8000 with a self-signed certificate generated on first run, plus
a second layer inside it: commands are encrypted with AES-256-GCM under a key
derived from the pairing code with PBKDF2. Both layers are required — the
server refuses to start without TLS rather than quietly serving in clear.

Install deps:  pip install fastapi "uvicorn[standard]" cryptography
"""

import asyncio
import base64
import hashlib
import re
import secrets
import socket
import string
import threading
import time
from pathlib import Path

_DEPS_OK = False
try:
    from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request
    from fastapi.responses import HTMLResponse, JSONResponse, FileResponse
    import uvicorn
    _DEPS_OK = True
except ImportError:
    pass

# python-multipart is required for file uploads — optional dependency
_UPLOAD_OK = False
try:
    from fastapi import UploadFile, File as FastAPIFile
    _UPLOAD_OK = True
except Exception:
    pass

BASE_DIR    = Path(__file__).resolve().parent.parent
STATIC_DIR  = Path(__file__).parent / "static"
# The port people TYPE, and the port the app actually runs on.
#
# They are not the same, and that is the fix for the most confusing failure
# this dashboard had. A bare `192.168.1.108:8000` typed into a phone browser is
# tried over HTTP; against a TLS listener that means the connection is accepted,
# found to carry no handshake, and closed — which Chrome reports as "refused to
# connect". The server is running perfectly and the user is told it is off.
#
# So the port people reach for answers in the protocol they reach for it with,
# and sends them one hop to the secure one. The QR code carries the secure URL
# directly, so it never takes the hop.
PORT        = 8000      # HTTP, redirects to SECURE_PORT
SECURE_PORT = 8001      # HTTPS, the dashboard itself
MAX_UPLOAD_MB = 500


def _make_uploads_dir() -> Path:
    """Return (and create) the cross-platform uploads folder."""
    for candidate in [
        Path.home() / "Downloads" / "JARVIS Uploads",
        Path.home() / "Documents" / "JARVIS Uploads",
        BASE_DIR / "uploads",
    ]:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            return candidate
        except Exception:
            pass
    return BASE_DIR / "uploads"


UPLOADS_DIR = _make_uploads_dir()

def _get_gemini_key() -> str | None:
    import os
    env_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if env_key:
        return env_key
    try:
        import json as _json
        with open(BASE_DIR / "config" / "api_keys.json", "r", encoding="utf-8") as f:
            return _json.load(f).get("gemini_api_key")
    except Exception:
        return None

_KEY_CHARS = [c for c in (string.ascii_uppercase + string.digits)
              if c not in ('O', 'I', 'L', '0', '1')]

# ── AES-256-CBC ───────────────────────────────────────────────────────────────
_AES_SALT = b'JARVIS-DASHBOARD-v1'


# Rounds for the pairing key -> AES key derivation.
#
# WHY THIS IS NOT ONE ROUND OF SHA-256, WHICH IS WHAT IT WAS
#     The pairing key is short because a person has to read it off a screen and
#     type it into a phone. Eight characters from a 31-letter alphabet is about
#     forty bits — fine against someone guessing at the login endpoint, which
#     is rate limited below, and NOT fine against someone who captured one
#     encrypted command and can guess offline as fast as their GPU allows.
#
#     At one round of SHA-256 that offline search is seconds. PBKDF2 at 200k
#     rounds makes each guess about five orders of magnitude more expensive
#     while costing this server ~80 ms once per session, at pairing time, where
#     nobody is waiting on a millisecond.
_KDF_ROUNDS = 200_000


def _derive_key(session_key: str) -> bytes:
    """Pairing key → 32-byte AES-256 key, deliberately slowly. See _KDF_ROUNDS."""
    return hashlib.pbkdf2_hmac(
        "sha256", session_key.encode("utf-8"), _AES_SALT, _KDF_ROUNDS, dklen=32
    )


def _decrypt(aes_key: bytes, enc_b64: str) -> str:
    """Decrypt base64(nonce[12] ‖ ciphertext‖tag) with AES-256-GCM.

    GCM RATHER THAN THE CBC THIS REPLACES
        CBC has no authentication. It hides a message and does nothing to stop
        one being CHANGED: an attacker on the same network can flip bits in the
        ciphertext and the server decrypts whatever falls out, with no way to
        tell. For a channel whose whole purpose is carrying commands to an
        assistant that opens applications and sends messages, "the text was
        secret" is the smaller half of what matters — "the text is the one that
        was sent" is the other half, and CBC never provided it.

        GCM authenticates as it decrypts. A single altered byte raises
        InvalidTag and the request is refused rather than obeyed.

    The old CBC path is not kept as a fallback on purpose. An attacker who can
    choose which format the server accepts can simply choose the weak one, and
    a downgrade left available is a downgrade that will be used.
    """
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    raw = base64.b64decode(enc_b64)
    if len(raw) < 13:
        raise ValueError("ciphertext too short to contain a nonce")
    nonce, payload = raw[:12], raw[12:]
    return AESGCM(aes_key).decrypt(nonce, payload, None).decode("utf-8")


_BLOCK_CACHE = None


def blocking_firewall_rules() -> list:
    """Inbound Windows BLOCK rules aimed at the interpreter running this app.

    Public, read-only and never elevated, so the interface can warn about the
    one failure that is invisible from inside the app: a block rule overrides
    every allow rule, so the server listens correctly and the phone still
    cannot reach it. Empty on every other platform and whenever nothing is
    blocked.

    -> [(rule name, program path), ...]
    """
    import sys
    if sys.platform != "win32":
        return []

    # Cached for the process. Reading every inbound rule costs about a second,
    # and this is called from the Qt thread when the Remote Control panel
    # opens — a second of frozen interface every time, for an answer that only
    # changes when somebody edits their firewall.
    global _BLOCK_CACHE
    if _BLOCK_CACHE is not None:
        return _BLOCK_CACHE
    import os
    import subprocess

    py_exe = sys.executable
    sibling = os.path.join(
        os.path.dirname(py_exe),
        "pythonw.exe" if py_exe.lower().endswith("python.exe") else "python.exe")
    wanted = {py_exe.lower()}
    if os.path.exists(sibling):
        wanted.add(sibling.lower())

    found: list = []
    try:
        import json as _json
        ps_cmd = (
            "$rules = Get-NetFirewallRule -Direction Inbound -Action Block -Enabled True -ErrorAction SilentlyContinue; "
            "$out = @(); "
            "foreach ($r in $rules) { "
            "  $af = Get-NetFirewallApplicationFilter -AssociatedNetFirewallRule $r -ErrorAction SilentlyContinue; "
            "  if ($af -and $af.Program -and $af.Program -ne 'Any') { "
            "    $out += [PSCustomObject]@{ Name = $r.DisplayName; Program = $af.Program } "
            "  } "
            "}; "
            "$out | ConvertTo-Json -Compress"
        )
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        raw = (r.stdout or "").strip()
        if r.returncode == 0 and raw:
            parsed = _json.loads(raw)
            if isinstance(parsed, dict):
                parsed = [parsed]
            for item in parsed:
                name = str(item.get("Name") or "").strip()
                prog = os.path.expandvars(str(item.get("Program") or "").strip()).lower()
                if name and prog in wanted and (name, prog) not in found:
                    found.append((name, prog))
    except Exception as exc:
        print(f"[Dashboard] could not read the firewall rules: {exc}")
    _BLOCK_CACHE = found
    return found


_ACCESS_ASKED = False


def report_network_access(*ports: int) -> bool:
    """Read-only, never elevated: can a phone reach the dashboard? Prints why
    not. Called at startup instead of fixing anything.

    WHY STARTUP NO LONGER FIXES IT
        It used to repair the firewall on every launch, and repairing it needs
        administrator rights — so the app greeted people with Windows' "allow
        this app to make changes to your device?" dialog before it had done
        anything. On a machine where a Windows firewall popup had once been
        cancelled, that block rule came back and so did the dialog, every
        single start. For an open-source app that is the worst first
        impression available: an unexplained request for admin. The repair now
        happens only when somebody opens REMOTE CONTROL — the one feature that
        needs it — where the dialog has an obvious reason.
    """
    import sys
    if sys.platform != "win32":
        return True
    try:
        blocked = blocking_firewall_rules()
    except Exception:
        return True
    if blocked:
        print("[Dashboard] Windows Firewall is blocking this Python from the "
              "network — the phone dashboard will not connect until that is "
              "fixed. Open REMOTE CONTROL to fix it (Windows will ask once).")
        return False
    return True


def fix_network_access(*ports: int) -> None:
    """Make the dashboard reachable from the phone — at most once per run,
    and only because the user asked for the phone dashboard."""
    global _ACCESS_ASKED
    if _ACCESS_ASKED:
        return
    _ACCESS_ASKED = True
    _ensure_network_access(*ports)


def _ensure_network_access(*ports: int) -> None:
    """Cross-platform, best-effort: open port in the OS firewall for LAN access.

    Runs in a background thread. Only ever reached through fix_network_access,
    i.e. from the user opening REMOTE CONTROL — never at startup.

    Windows : writes a .bat file, runs it elevated via Windows ShellExecuteW
              (native UAC dialog, guaranteed to appear). One-time setup.
    macOS   : osascript admin dialog if the Application Firewall is on.
    Linux   : pkexec GUI → sudo -n → prints manual command as fallback.
    """
    import sys, subprocess, os, tempfile, threading

    # ── Windows ──────────────────────────────────────────────────────────────
    if sys.platform == "win32":
        import ctypes, time

        # Every port in one pass. Called once per port, this asked for
        # elevation once per port — two UAC dialogs for one dashboard, and two
        # racing .bat files whose output interleaved into contradictory
        # messages on the console.
        port_rules = {pt: f"JARVIS Dashboard Port {pt}" for pt in ports}
        prog_rule  = "JARVIS Dashboard Python"

        # BOTH interpreters, because the app runs under either one.
        #
        # THIS IS THE BUG THAT MADE THE PHONE UNREACHABLE FROM THE SHORTCUT.
        #     Started from an editor the app runs under `python.exe`. The
        #     desktop shortcut targets `pythonw.exe`, so that there is no
        #     console window — a different executable, and Windows Firewall
        #     rules are per-executable. Allowing one said nothing about the
        #     other, and the symptom was a dashboard that worked when launched
        #     one way and "refused to connect" when launched the other, on the
        #     same machine and the same network.
        py_exe = sys.executable
        _sibling = os.path.join(os.path.dirname(py_exe),
                                "pythonw.exe" if py_exe.lower().endswith("python.exe")
                                else "python.exe")
        py_exes = [py_exe] + ([_sibling] if os.path.exists(_sibling) else [])

        def _netsh_rule_exists(name: str) -> bool:
            try:
                safe = name.replace("'", "''")
                r = subprocess.run(
                    ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                     f"@(Get-NetFirewallRule -DisplayName '{safe}' -ErrorAction SilentlyContinue).Count"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=6,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if r.returncode == 0 and r.stdout.strip().isdigit():
                    return int(r.stdout.strip()) > 0
            except Exception:
                pass
            try:
                r = subprocess.run(
                    ["netsh", "advfirewall", "firewall", "show", "rule", f"name={name}"],
                    capture_output=True, timeout=5,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                return r.returncode == 0
            except Exception:
                return False

        def _network_is_public() -> bool:
            try:
                r = subprocess.run(
                    ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                     "(Get-NetConnectionProfile | "
                     "Where-Object {$_.NetworkCategory -eq 'Public'} | "
                     "Measure-Object).Count"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=6,
                )
                return r.stdout.strip() not in ("", "0")
            except Exception:
                return False

        # One implementation, at module scope — see blocking_firewall_rules().
        # There were briefly two, and they disagreed about their return type,
        # which surfaced as 'too many values to unpack' in the error path.
        blocked      = blocking_firewall_rules()
        missing_ports = [pt for pt, nm in port_rules.items()
                         if not _netsh_rule_exists(nm)]
        need_prog    = not _netsh_rule_exists(prog_rule)
        if _network_is_public():
            print("[Dashboard] This network is set to Public in Windows, which "
                  "blocks phones on it. If it is your own network, set it to "
                  "Private in Settings > Network & internet. JARVIS will not "
                  "change that for you — on public Wi-Fi it would expose this "
                  "computer.")
        need_private = False

        if blocked:
            print(f"[Dashboard] Windows is BLOCKING inbound connections to "
                  f"{', '.join(sorted(set(os.path.basename(e) for e in py_exes)))} "
                  f"({len(blocked)} block rule(s)). Your phone cannot reach the "
                  f"dashboard until those are removed — asking for permission "
                  f"to do that now.")

        if not missing_ports and not need_prog and not need_private and not blocked:
            return  # already fully configured

        # Build a .bat file — netsh + powershell, runs fast when elevated
        bat_lines = ["@echo off"]
        if need_private:
            bat_lines.append(
                'powershell -NoProfile -NonInteractive -Command "'
                'Get-NetConnectionProfile | '
                "Where-Object {$_.NetworkCategory -eq 'Public'} | "
                'Set-NetConnectionProfile -NetworkCategory Private"'
            )
        for pt in missing_ports:
            bat_lines.append(
                f'netsh advfirewall firewall add rule '
                f'name="{port_rules[pt]}" protocol=TCP dir=in '
                f'localport={pt} profile=private action=allow'
            )
        # Remove the blocks FIRST. Adding an allow rule beside a block rule
        # changes nothing at all — Windows resolves the conflict in the block's
        # favour — so this is the line that actually fixes the connection.
        for rule_name in sorted({n for n, _ in blocked}):
            bat_lines.append(
                f'netsh advfirewall firewall delete rule '
                f'name="{rule_name}" dir=in'
            )

        if need_prog or blocked:
            # One allow rule per interpreter. `add rule` with an existing name
            # appends rather than replacing, so deleting first keeps this from
            # accumulating a new copy on every launch.
            bat_lines.append(
                f'netsh advfirewall firewall delete rule name="{prog_rule}" dir=in'
            )
            for exe in py_exes:
                bat_lines.append(
                    f'netsh advfirewall firewall add rule '
                    f'name="{prog_rule}" dir=in action=allow '
                    f'profile=private program="{exe}" enable=yes'
                )

        # Say what will be attempted, so a UAC prompt nobody expected has a
        # reason attached to it in the terminal.
        if blocked:
            print("[Dashboard] The Windows prompt about to appear is JARVIS "
                  "removing those block rules. Declining it leaves the phone "
                  "dashboard unreachable, and nothing else is affected.")

        bat_body = "\r\n".join(bat_lines) + "\r\n"
        fd, bat_path = tempfile.mkstemp(suffix=".bat", prefix="jarvis_fw_")
        try:
            os.write(fd, bat_body.encode("mbcs"))   # Windows cmd.exe expects ANSI
            os.close(fd)
        except Exception:
            try:
                os.close(fd)
            except Exception:
                pass
            return

        global _BLOCK_CACHE
        # ── Try running directly (succeeds when already admin) ────────────────
        try:
            r = subprocess.run(
                ["cmd", "/c", bat_path], capture_output=True, timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if r.returncode == 0:
                _BLOCK_CACHE = None
                print(f"[Dashboard] Firewall configured for {', '.join(str(pt) for pt in ports)}.")
                try:
                    os.unlink(bat_path)
                except Exception:
                    pass
                return
        except Exception:
            pass

        # ── ShellExecuteW: native UAC elevation (most reliable on Windows) ────
        # ShellExecuteW with verb "runas" always shows the UAC dialog regardless
        # of UAC level settings. Non-blocking — uvicorn is already running.
        print("[Dashboard] One-time network setup required.")
        print("[Dashboard] >>> A Windows security dialog will appear — click 'Yes' <<<")
        try:
            ret = ctypes.windll.shell32.ShellExecuteW(
                None,       # hwnd  (no parent window)
                "runas",    # verb  (request elevation)
                bat_path,   # file  (our .bat)
                None,       # params
                None,       # working dir
                0,          # SW_HIDE (run without a visible cmd window)
            )
            if int(ret) > 32:
                # ShellExecuteW returns immediately; bat finishes in ~1 second.
                # Sleep briefly so the rules are in place before the first retry.
                time.sleep(2)
                # CHECK, DO NOT ASSUME. Clear _BLOCK_CACHE before re-querying
                # Windows Firewall so we don't read the stale pre-UAC list.
                _BLOCK_CACHE = None
                still = blocking_firewall_rules()
                if still:
                    print("[Dashboard] ⚠️  Windows is STILL blocking inbound "
                          "connections to this interpreter.")
                    print("[Dashboard] ⚠️  Remove these by hand in Windows "
                          "Defender Firewall > Inbound Rules: "
                          + ", ".join(sorted({n for n, _ in still})))
                else:
                    print(f"[Dashboard] Network setup complete — "
                          f"{', '.join(str(pt) for pt in ports)} open.")
                    print("[Dashboard] Refresh your phone browser to connect.")
            else:
                print("[Dashboard] Setup was not allowed.")
                if blocked:
                    print("[Dashboard] Your phone CANNOT reach the dashboard "
                          "until this is done: Windows has block rules for "
                          + ", ".join(sorted({n for n, _ in blocked}))
                          + " which override every allow rule.")
                    print("[Dashboard] Either restart JARVIS and accept the "
                          "prompt, or delete those rules in Windows Defender "
                          "Firewall > Inbound Rules.")
                else:
                    print("[Dashboard] Phone connections may fail until JARVIS "
                          "is run as Administrator.")
        except Exception as e:
            print(f"[Dashboard] Firewall setup error: {e}")
        finally:
            # Cleanup after the bat has had time to run
            def _cleanup(path: str) -> None:
                time.sleep(5)
                try:
                    os.unlink(path)
                except Exception:
                    pass
            threading.Thread(target=_cleanup, args=(bat_path,), daemon=True).start()
        return

    # ── macOS ─────────────────────────────────────────────────────────────────
    if sys.platform == "darwin":
        fw_ctl = "/usr/libexec/ApplicationFirewall/socketfilterfw"
        try:
            r = subprocess.run(
                [fw_ctl, "--getglobalstate"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            )
            if "disabled" in r.stdout.lower():
                return  # firewall off — nothing to do

            py = sys.executable
            listed = subprocess.run(
                [fw_ctl, "--listapps"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            )
            if py in listed.stdout:
                return  # already allowed

            print("[Dashboard] One-time network setup — enter your password in the macOS dialog.")
            subprocess.run(
                ["osascript", "-e",
                 f'do shell script "{fw_ctl} --add {py} && {fw_ctl} --unblockapp {py}"'
                 f' with administrator privileges'],
                timeout=60,
            )
        except Exception:
            pass  # macOS firewall is off by default — silent failure is fine
        return

    # ── Linux ─────────────────────────────────────────────────────────────────
    def _privileged(cmd: list[str]) -> bool:
        for prefix in (["pkexec"], ["sudo", "-n"]):
            try:
                r = subprocess.run(prefix + cmd, capture_output=True, timeout=30)
                if r.returncode == 0:
                    return True
            except Exception:
                pass
        return False

    try:  # ufw
        r = subprocess.run(["ufw", "status"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
        if "active" in r.stdout.lower():
            for pt in ports:
                if _privileged(["ufw", "allow", f"{pt}/tcp"]):
                    print(f"[Dashboard] ufw: port {pt} allowed.")
                else:
                    print(f"[Dashboard] Run manually:  sudo ufw allow {pt}/tcp")
            return
    except FileNotFoundError:
        pass

    try:  # firewalld
        r = subprocess.run(
            ["firewall-cmd", "--state"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
        )
        if "running" in r.stdout.lower():
            added_all = all(
                _privileged(["firewall-cmd", "--add-port", f"{pt}/tcp", "--permanent"])
                for pt in ports
            )
            ok = added_all and _privileged(["firewall-cmd", "--reload"])
            if ok:
                print(f"[Dashboard] firewalld: port(s) {', '.join(str(pt) for pt in ports)} allowed.")
            else:
                cmds = " && ".join(
                    f"sudo firewall-cmd --add-port={pt}/tcp --permanent" for pt in ports
                )
                print(f"[Dashboard] Run manually:  {cmds} && sudo firewall-cmd --reload")
            return
    except FileNotFoundError:
        pass

    try:  # iptables (not persistent but works until reboot)
        r = subprocess.run(["iptables", "-L", "INPUT", "-n"], capture_output=True, timeout=5)
        if r.returncode == 0:
            for pt in ports:
                if _privileged(["iptables", "-A", "INPUT", "-p", "tcp", "--dport", str(pt), "-j", "ACCEPT"]):
                    print(f"[Dashboard] iptables: port {pt} opened.")
                else:
                    print(f"[Dashboard] Run manually:  sudo iptables -A INPUT -p tcp --dport {pt} -j ACCEPT")
    except FileNotFoundError:
        pass  # no iptables means firewall is probably off — nothing to do




# ── helpers ───────────────────────────────────────────────────────────────────

def _local_ip() -> str:
    """Return the best LAN-facing IPv4 address, no internet required."""
    # Method 1: route trick (fast, works when internet is available)
    for probe in ("8.8.8.8", "1.1.1.1", "192.168.1.1"):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(0.5)
            s.connect((probe, 80))
            ip = s.getsockname()[0]
            s.close()
            if not ip.startswith("127."):
                return ip
        except Exception:
            pass

    # Method 2: hostname resolution (works offline on most systems)
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if not ip.startswith("127."):
            return ip
    except Exception:
        pass

    # Method 3: enumerate all interfaces (fully offline, no external deps)
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and not ip.startswith("169.254."):
                return ip
    except Exception:
        pass

    return "127.0.0.1"


def _ensure_certs() -> bool:
    """
    Make sure config/certs holds a TLS key pair, generating a self-signed one the
    first time the dashboard runs.

    The pair is deliberately NOT shipped in the repository. A private key that
    every user downloads is the same as having no private key at all: anyone can
    present a certificate that matches it. Generating locally gives each install
    its own key, costs about a second, and happens exactly once.

    Returns True when a usable pair exists afterwards; False leaves the caller on
    plain HTTP, which still works — the QR code simply encodes http:// instead.
    """
    certs = BASE_DIR / "config" / "certs"
    key_p = certs / "jarvis.key"
    crt_p = certs / "jarvis.crt"
    if key_p.exists() and crt_p.exists():
        return True

    try:
        import datetime
        import ipaddress
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
    except ImportError:
        print("[Dashboard] cryptography not installed — serving over plain HTTP.")
        print("[Dashboard] For HTTPS run:  pip install cryptography")
        return False

    try:
        certs.mkdir(parents=True, exist_ok=True)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

        who = x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, "JARVIS Dashboard"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "JARVIS"),
        ])

        # The SAN has to cover every address the phone might use: the LAN IP the
        # QR code encodes, plus localhost when testing on the machine itself.
        alt = [x509.DNSName("localhost"),
               x509.IPAddress(ipaddress.IPv4Address("127.0.0.1"))]
        try:
            lan = _local_ip()
            if not lan.startswith("127."):
                alt.append(x509.IPAddress(ipaddress.IPv4Address(lan)))
        except Exception:
            pass          # no LAN address resolvable — localhost entries still work

        # Timezone-aware UTC: datetime.utcnow() is deprecated from Python 3.12 on,
        # and the builder normalises aware values to UTC itself.
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(who)
            .issuer_name(who)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=3650))
            .add_extension(x509.SubjectAlternativeName(alt), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .sign(key, hashes.SHA256())
        )

        key_p.write_bytes(key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        ))
        crt_p.write_bytes(cert.public_bytes(serialization.Encoding.PEM))

        try:
            import os as _os
            _os.chmod(key_p, 0o600)   # best effort — largely a no-op on Windows
        except Exception:
            pass

        print(f"[Dashboard] Generated a self-signed certificate for this machine: {certs}")
        return True
    except Exception as e:
        print(f"[Dashboard] Certificate generation failed ({e}) — serving over plain HTTP.")
        return False


def _read(name: str) -> str:
    return (STATIC_DIR / name).read_text(encoding="utf-8")


# ── DashboardServer ───────────────────────────────────────────────────────────

# How long an auth token stays valid, and how many failed logins an address
# gets before it has to wait.
#
# The old code had neither. A token, once issued, worked until the process
# ended — no expiry, no logout — and /login accepted unlimited guesses at the
# pairing key as fast as a script could send them. Eight characters is a large
# space, but "large" is not the same as "let them try forever": the point of a
# limit is that an attacker's cost grows while a person who mistypes their key
# twice never notices it exists.
_TOKEN_TTL_SECONDS        = 12 * 3600
_DEVICE_TOKEN_TTL_SECONDS = 30 * 86400
_LOGIN_MAX_TRIES          = 6
_LOGIN_WINDOW      = 300.0      # seconds the counter looks back over
_LOGIN_LOCKOUT     = 300.0      # seconds an address waits after using them up


class _Throttle:
    """Failed-attempt counter, per client address.

    Deliberately tiny and in memory: it protects a pairing key that is itself
    only alive for ten minutes, so nothing here needs to survive a restart.
    Successful logins clear the count, which keeps a household on one address
    from locking itself out because somebody fumbled the code once.
    """

    def __init__(self):
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def blocked_for(self, who: str) -> float:
        """Seconds this address must wait, or 0."""
        now = time.time()
        with self._lock:
            tries = [t for t in self._fails.get(who, []) if now - t < _LOGIN_WINDOW]
            self._fails[who] = tries
            if len(tries) < _LOGIN_MAX_TRIES:
                return 0.0
            return max(0.0, _LOGIN_LOCKOUT - (now - tries[-1]))

    def record_failure(self, who: str) -> None:
        with self._lock:
            self._fails.setdefault(who, []).append(time.time())

    def clear(self, who: str) -> None:
        with self._lock:
            self._fails.pop(who, None)


class DashboardServer:

    def __init__(self):
        self._ip                          = _local_ip()
        # token -> issued-at. A set had no way to expire anything; this does,
        # and `_auth` sweeps as it reads so nothing has to run a timer.
        self._tokens: dict[str, float]    = {}
        self._token_keys: dict[str, str]  = {}   # auth_token → session_key
        self._aes_cache:  dict[str, bytes]= {}   # session_key → AES bytes
        self._clients: set[WebSocket]     = set()
        self._globe_clients: set[WebSocket] = set()
        self._globe_focus_ack: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ws_tokens: dict[WebSocket, str]     = {}  # /ws socket → auth_token
        self._audio_clients: dict[WebSocket, str] = {}  # /ws/phone-audio socket → auth_token
        self._history: list[dict]         = []
        self._command_queue               = asyncio.Queue()
        self._wake_callback               = None
        self._connect_callback            = None
        self._pending_keys: dict[str, float] = {}
        self._loopback_keys: set[str]     = set()
        self._throttle                    = _Throttle()
        self._device_sessions: dict[str, dict] = {}  # device_token → {session_key, issued_at}
        self._phone_audio_queue: asyncio.Queue    = asyncio.Queue(maxsize=200)
        self._uploads_dir                 = UPLOADS_DIR
        # Set by serve() when the port could not be taken, so the UI can say
        # why the QR code leads nowhere instead of showing it regardless.
        self._bind_error: str = ""
        self._login_html                  = _read("login.html")
        self._app_html                    = _read("app.html")
        self._world_intel                 = None
        self.app                          = self._build_app()

    def _get_world_intel(self):
        if self._world_intel is None:
            from core.world_intel import get_world_intel_service
            self._world_intel = get_world_intel_service()
        return self._world_intel

    async def emit_globe_focus(
        self,
        *,
        iso2: str | None = None,
        lat: float | None = None,
        lon: float | None = None,
    ) -> None:
        """Broadcast a globe_focus event over WebSocket to move the dashboard globe."""
        payload: dict = {"type": "globe_focus"}
        if iso2:
            payload["iso2"] = str(iso2).strip().upper()
        if lat is not None and lon is not None:
            payload["lat"] = float(lat)
            payload["lon"] = float(lon)
        await self.broadcast(payload)

    async def focus_globe(
        self,
        *,
        iso2: str | None = None,
        lat: float | None = None,
        lon: float | None = None,
        timeout: float = 3.0,
    ) -> bool:
        """Emit globe_focus to connected /globe WS tabs and wait up to `timeout` s for ack.

        Returns True if an open /globe tab acknowledged the focus, False otherwise.
        """
        if not self._globe_clients:
            return False
        payload: dict = {"type": "globe_focus"}
        if iso2:
            payload["iso2"] = str(iso2).strip().upper()
        if lat is not None and lon is not None:
            payload["lat"] = float(lat)
            payload["lon"] = float(lon)

        ack = asyncio.Event()
        self._globe_focus_ack = ack
        dead: set[WebSocket] = set()
        sent = 0
        for ws in list(self._globe_clients):
            try:
                await ws.send_json(payload)
                sent += 1
            except Exception:
                dead.add(ws)
        self._globe_clients -= dead
        self._clients -= dead
        if sent == 0:
            self._globe_focus_ack = None
            return False
        try:
            await asyncio.wait_for(ack.wait(), timeout=max(0.05, float(timeout)))
            return True
        except asyncio.TimeoutError:
            return False
        finally:
            if self._globe_focus_ack is ack:
                self._globe_focus_ack = None

    # ── one-time key management ───────────────────────────────────────────

    def new_key(self, expiry_secs: int = 600, *, loopback_only: bool = False) -> str:
        now = time.time()
        self._pending_keys = {k: v for k, v in self._pending_keys.items() if v > now}
        self._loopback_keys &= set(self._pending_keys.keys())
        key = ''.join(secrets.choice(_KEY_CHARS) for _ in range(8))
        self._pending_keys[key] = now + expiry_secs
        if loopback_only:
            self._loopback_keys.add(key)
        return key

    @staticmethod
    def _validate_next_path(next_path: str) -> str | None:
        """Validate an internal redirect path for /auto-login (prevents open redirects).

        Accepts empty string (defaults to '/') or internal paths starting with a
        single '/' (optionally with ?focus=XX for /globe) without '//',
        backslashes, schemes, or control characters. Returns None if invalid.
        """
        if not next_path:
            return "/"
        if (
            not next_path.startswith("/")
            or next_path.startswith("//")
            or "\\" in next_path
            or "://" in next_path
            or ":" in next_path
            or "@" in next_path
            or not re.fullmatch(r"/[A-Za-z0-9/_-]*(?:\?focus=[A-Za-z]{2})?", next_path)
        ):
            return None
        return next_path

    @staticmethod
    def _is_loopback_host(host: str) -> bool:
        return host in ("127.0.0.1", "::1", "localhost")

    def make_globe_auto_login_url(
        self, expiry_secs: int = 60, *, focus_iso2: str | None = None
    ) -> str:
        """Create a 60s loopback-only one-time auto-login URL opening /globe."""
        from urllib.parse import quote

        key = self.new_key(expiry_secs=expiry_secs, loopback_only=True)
        scheme = "https" if self._ssl_enabled() else "http"
        port = SECURE_PORT if self._ssl_enabled() else PORT
        target = "/globe"
        if focus_iso2:
            code = str(focus_iso2).strip().upper()
            if len(code) == 2 and code.isalpha():
                target = f"/globe?focus={code}"
        next_param = target if "?" not in target else quote(target, safe="/")
        return f"{scheme}://127.0.0.1:{port}/auto-login?key={key}&next={next_param}"

    @staticmethod
    def _read_config() -> dict:
        try:
            import json as _json
            with open(BASE_DIR / "config" / "api_keys.json", "r",
                      encoding="utf-8") as f:
                data = _json.load(f)
                return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    @classmethod
    def _lan_enabled(cls) -> bool:
        """LAN exposure is opt-in ('dashboard_lan': true in config/api_keys.json).
        By default the dashboard binds only to 127.0.0.1."""
        return bool(cls._read_config().get("dashboard_lan", False))

    @classmethod
    def _ssl_enabled(cls) -> bool:
        """HTTPS is mandatory whenever LAN access is enabled ('dashboard_lan': true),
        and optional on localhost via 'dashboard_https': true."""
        cfg = cls._read_config()
        want_https = bool(cfg.get("dashboard_lan", False)) or bool(cfg.get("dashboard_https", False))
        if not want_https:
            return False
        certs = BASE_DIR / "config" / "certs"
        return (certs / "jarvis.key").exists() and (certs / "jarvis.crt").exists()

    def _display_host(self) -> str:
        return self._ip if self._lan_enabled() else "127.0.0.1"

    def get_url(self) -> str:
        """The full URL the QR code carries — always with its scheme, so a
        scanner never has to guess."""
        host = self._display_host()
        if self._ssl_enabled():
            return f"https://{host}:{SECURE_PORT}"
        return f"http://{host}:{PORT}"

    def get_manual_url(self) -> str:
        """What to type into a browser by hand.

        Points at the redirect port when TLS is on, because a bare `ip:port`
        typed into a browser is tried over HTTP — and HTTP against the TLS port
        looks exactly like the server being switched off. The redirector speaks
        HTTP, so it answers, and sends the browser on to the secure page.
        """
        return f"{self._display_host()}:{PORT}"

    def _aes_key(self, session_key: str) -> bytes:
        if session_key not in self._aes_cache:
            self._aes_cache[session_key] = _derive_key(session_key)
        return self._aes_cache[session_key]

    def _decrypt(self, token: str, enc_b64: str) -> str | None:
        sk = self._token_keys.get(token)
        if not sk:
            return None
        try:
            return _decrypt(self._aes_key(sk), enc_b64)
        except Exception:
            return None

    # ── callbacks ────────────────────────────────────────────────────────

    def set_wake_callback(self, fn) -> None:
        self._wake_callback = fn

    def set_connect_callback(self, fn) -> None:
        self._connect_callback = fn

    # ── broadcast ────────────────────────────────────────────────────────

    async def broadcast(self, msg: dict) -> None:
        self._history.append(msg)
        if len(self._history) > 300:
            self._history = self._history[-300:]
        dead: set[WebSocket] = set()
        for ws in list(self._clients):
            try:
                await ws.send_json(msg)
            except Exception:
                dead.add(ws)
        self._clients -= dead

    # ── FastAPI app ───────────────────────────────────────────────────────

    async def aclose(self) -> None:
        """Close owned async resources (e.g. WorldIntelService HTTP client & tasks)."""
        if self._world_intel is not None:
            await self._world_intel.aclose()

    def _build_app(self) -> "FastAPI":
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _lifespan(_app):
            try:
                yield
            finally:
                await self.aclose()

        app = FastAPI(docs_url=None, redoc_url=None, lifespan=_lifespan)

        def _valid(tok: str) -> bool:
            """Is this token live? Expired ones are dropped as they are found,
            which keeps the sweep free and needs no background timer."""
            if not tok:
                return False
            issued = self._tokens.get(tok)
            if issued is None:
                return False
            if time.time() - issued > _TOKEN_TTL_SECONDS:
                self._tokens.pop(tok, None)
                self._token_keys.pop(tok, None)
                return False
            return True

        def _auth(req: Request) -> bool:
            return _valid(req.headers.get("authorization", "")
                          .removeprefix("Bearer ").strip())

        def _who(req: Request) -> str:
            """The client address a throttle counts against."""
            return (getattr(getattr(req, "client", None), "host", "") or "unknown")

        @app.get("/login", response_class=HTMLResponse)
        async def login_page():
            return HTMLResponse(self._login_html)

        @app.get("/", response_class=HTMLResponse)
        async def index():
            # Auth is handled client-side via sessionStorage bearer token.
            # Server-side header auth can't work here because browser navigations
            # don't send custom headers (location.href doesn't carry Authorization).
            html = (self._app_html
                    .replace("__IP__", self._display_host())
                    .replace("__PORT__", str(SECURE_PORT if self._ssl_enabled() else PORT)))
            return HTMLResponse(html)

        @app.get("/globe", response_class=HTMLResponse)
        async def globe_page():
            globe_index = STATIC_DIR / "globe" / "index.html"
            if not globe_index.is_file():
                return HTMLResponse("Globe assets not found", status_code=404)
            return HTMLResponse(globe_index.read_text(encoding="utf-8"))

        @app.get("/globe/{asset_path:path}")
        async def globe_asset(asset_path: str):
            if (
                not asset_path
                or ":" in asset_path
                or "\\" in asset_path
                or ".." in asset_path
                or "\x00" in asset_path
                or asset_path.startswith("/")
            ):
                return JSONResponse({"error": "Invalid path"}, status_code=400)
            globe_root = (STATIC_DIR / "globe").resolve()
            target = (globe_root / asset_path).resolve()
            if not target.is_relative_to(globe_root) or not target.is_file():
                return JSONResponse({"error": "Not found"}, status_code=404)
            media_map = {
                ".js": "application/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8",
                ".json": "application/json; charset=utf-8",
                ".html": "text/html; charset=utf-8",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".png": "image/png",
                ".svg": "image/svg+xml",
                ".txt": "text/plain; charset=utf-8",
                ".md": "text/markdown; charset=utf-8",
            }
            return FileResponse(str(target), media_type=media_map.get(target.suffix.lower()))

        @app.post("/login")
        async def login(req: Request):
            who  = _who(req)
            wait = self._throttle.blocked_for(who)
            if wait > 0:
                # 429 rather than 401 on purpose: it tells an honest user why
                # their correct key was refused, and it tells a script that
                # guessing is not working.
                return JSONResponse(
                    {"ok": False,
                     "error": f"Too many attempts. Try again in "
                              f"{int(wait) + 1} seconds."},
                    status_code=429,
                )
            body    = await req.json()
            entered = str(body.get("pin", "")).strip().upper()
            now     = time.time()
            if entered in self._pending_keys and self._pending_keys[entered] > now:
                if entered in self._loopback_keys and not self._is_loopback_host(who):
                    return JSONResponse({"ok": False, "error": "Loopback only key"}, status_code=403)
                self._throttle.clear(who)
                del self._pending_keys[entered]          # one-time use
                self._loopback_keys.discard(entered)
                tok = secrets.token_urlsafe(32)
                self._tokens[tok] = time.time()
                self._token_keys[tok] = entered
                self._aes_key(entered)                   # pre-derive & cache
                if self._connect_callback:
                    self._connect_callback()
                asyncio.create_task(self.broadcast(
                    {"type": "sys", "text": "Remote connection established."}
                ))
                # Bearer token in response body — no cookies needed (works on any browser/HTTP)
                return JSONResponse({"ok": True, "token": tok})
            self._throttle.record_failure(who)
            return JSONResponse({"ok": False, "error": "Invalid or expired key"},
                                status_code=401)

        @app.get("/auto-login")
        async def auto_login(req: Request, key: str = "", next: str = ""):
            """QR / local globe target — validates one-time key, creates session, redirects."""
            target_next = self._validate_next_path(next)
            if target_next is None:
                return JSONResponse({"ok": False, "error": "Invalid redirect path"}, status_code=400)
            who  = _who(req)
            wait = self._throttle.blocked_for(who)
            if wait > 0:
                return HTMLResponse(
                    f"<!DOCTYPE html><html><head><link rel=\"icon\" href=\"data:,\"></head>"
                    f"<body style='background:#07090f;color:#f87171;"
                    f"font-family:sans-serif;display:flex;align-items:center;justify-content:center;"
                    f"height:100vh;margin:0'><div><h2>Too Many Attempts</h2>"
                    f"<p>Try again in {int(wait) + 1} seconds.</p></div></body></html>",
                    status_code=429,
                )
            now = time.time()
            if not key or key not in self._pending_keys or self._pending_keys[key] <= now:
                self._throttle.record_failure(who)
                return HTMLResponse("""<!DOCTYPE html>
<html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width">
<link rel="icon" href="data:,">
<style>
  body{background:#07090f;color:#dde3ed;font-family:sans-serif;
       display:flex;align-items:center;justify-content:center;height:100vh;margin:0;text-align:center}
  h2{color:#f87171;margin-bottom:12px}p{color:#5e6a7e;font-size:14px}
</style></head>
<body><div><h2>Link Expired</h2>
<p>Press <strong style="color:#dde3ed">Remote Control</strong> in JARVIS to get a new QR code.</p>
</div></body></html>""", status_code=401)

            if key in self._loopback_keys and not self._is_loopback_host(who):
                return JSONResponse({"ok": False, "error": "Loopback only key"}, status_code=403)

            self._throttle.clear(who)
            del self._pending_keys[key]
            self._loopback_keys.discard(key)
            tok     = secrets.token_urlsafe(32)
            dev_tok = secrets.token_urlsafe(32)
            self._tokens[tok] = time.time()
            self._token_keys[tok] = key
            self._aes_key(key)
            self._device_sessions[dev_tok] = {
                "session_key": key,
                "issued_at": time.time(),
            }

            if self._connect_callback:
                self._connect_callback()
            asyncio.create_task(self.broadcast(
                {"type": "sys", "text": "Remote connection established via QR code."}
            ))

            import json as _json
            next_js = _json.dumps(target_next)
            return HTMLResponse(f"""<!DOCTYPE html>
<html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width">
<link rel="icon" href="data:,">
<style>
  body{{background:#07090f;color:#dde3ed;font-family:sans-serif;
       display:flex;align-items:center;justify-content:center;height:100vh;margin:0;text-align:center}}
  p{{color:#5e6a7e;font-size:14px}}
</style></head>
<body>
<script>
  sessionStorage.setItem('jarvis_token','{tok}');
  sessionStorage.setItem('jarvis_key','{key}');
  localStorage.setItem('jarvis_device_token','{dev_tok}');
  setTimeout(function(){{location.replace({next_js})}},150);
</script>
<p>Connecting to JARVIS…</p>
</body></html>""")

        @app.post("/api/device-login")
        async def device_login_ep(req: Request):
            """Return a fresh auth token for a previously paired device token."""
            who = _who(req)
            wait = self._throttle.blocked_for(who)
            if wait > 0:
                return JSONResponse(
                    {"ok": False,
                     "error": f"Too many attempts. Try again in {int(wait) + 1} seconds."},
                    status_code=429,
                )
            try:
                body = await req.json()
            except Exception:
                return JSONResponse({"ok": False}, status_code=400)
            dev_tok = (body.get("device_token") or "").strip()
            entry = self._device_sessions.get(dev_tok) if dev_tok else None
            if not entry:
                self._throttle.record_failure(who)
                return JSONResponse({"ok": False}, status_code=401)
            issued_at = float(entry.get("issued_at", 0.0))
            if not issued_at or (time.time() - issued_at) > _DEVICE_TOKEN_TTL_SECONDS:
                self._device_sessions.pop(dev_tok, None)
                self._throttle.record_failure(who)
                return JSONResponse(
                    {"ok": False, "error": "Device token expired"},
                    status_code=401,
                )
            self._throttle.clear(who)
            session_key = entry["session_key"]
            tok = secrets.token_urlsafe(32)
            self._tokens[tok] = time.time()
            self._token_keys[tok] = session_key
            self._aes_key(session_key)
            if self._connect_callback:
                self._connect_callback()
            asyncio.create_task(self.broadcast(
                {"type": "sys", "text": "Known device reconnected automatically."}
            ))
            return JSONResponse({"ok": True, "token": tok, "key": session_key})

        @app.post("/api/revoke-devices")
        async def revoke_devices(req: Request):
            """Invalidate all persistent device tokens (admin action)."""
            if not _auth(req):
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            # ALSO drop the live tokens, which this did not do.
            #
            # It cleared the remembered devices and left every session those
            # devices had already opened working until the app restarted — so
            # "revoke all devices" revoked nothing anybody was currently using,
            # which is the one case somebody presses it for.
            #
            # The caller's own token is kept, or pressing the button would log
            # out the person who pressed it.
            mine  = req.headers.get("authorization", "").removeprefix("Bearer ").strip()
            count = len(self._device_sessions)
            live  = len(self._tokens) - (1 if mine in self._tokens else 0)
            self._device_sessions.clear()
            keep = self._tokens.get(mine)
            self._tokens.clear()
            self._token_keys = {k: v for k, v in self._token_keys.items() if k == mine}
            if keep is not None:
                self._tokens[mine] = keep

            # Close active WebSockets (/ws and /ws/phone-audio) for all revoked sessions
            closed_ws = 0
            for ws_map in (self._ws_tokens, self._audio_clients):
                for ws, ws_tok in list(ws_map.items()):
                    if ws_tok != mine:
                        ws_map.pop(ws, None)
                        self._clients.discard(ws)
                        try:
                            await ws.close(code=4001)
                        except Exception:
                            pass
                        closed_ws += 1

            return JSONResponse({
                "ok": True,
                "revoked": count,
                "sessions_ended": live,
                "ws_closed": closed_ws,
            })

        @app.post("/api/command")
        async def command(req: Request):
            if not _auth(req):
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            body  = await req.json()
            token = req.headers.get("authorization", "").removeprefix("Bearer ").strip()
            enc   = body.get("enc", "")
            if enc:
                text = self._decrypt(token, enc)
                if text is None:
                    return JSONResponse({"error": "Decryption failed"}, status_code=400)
            else:
                if self._lan_enabled():
                    return JSONResponse(
                        {"error": "Encrypted command ('enc') is required in LAN mode"},
                        status_code=400,
                    )
                text = (body.get("text") or "").strip()
            if text:
                await self._command_queue.put(text)
                if self._wake_callback:
                    self._wake_callback()
            return JSONResponse({"ok": True})

        @app.post("/api/wake")
        async def wake_ep(req: Request):
            if not _auth(req):
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            if self._wake_callback:
                self._wake_callback()
            return JSONResponse({"ok": True})

        # ── Phone mic real-time audio → Gemini Live ──────────────────────────

        @app.websocket("/ws/phone-audio")
        async def phone_audio_ws(websocket: WebSocket, token: str = ""):
            tok = token.strip()
            if not _valid(tok):
                await websocket.close(code=4001)
                return
            await websocket.accept()
            self._audio_clients[websocket] = tok
            asyncio.create_task(self.broadcast(
                {"type": "sys", "text": "Phone microphone live."}
            ))
            try:
                while True:
                    data = await websocket.receive_bytes()
                    try:
                        self._phone_audio_queue.put_nowait(
                            {"data": data, "mime_type": "audio/pcm"}
                        )
                    except asyncio.QueueFull:
                        pass  # drop frame rather than block
            except WebSocketDisconnect:
                pass
            finally:
                self._audio_clients.pop(websocket, None)
                asyncio.create_task(self.broadcast(
                    {"type": "sys", "text": "Phone microphone stopped."}
                ))

        # ── File sharing ──────────────────────────────────────────────────────

        def _safe_filename(raw: str) -> str:
            name = Path(raw).name                          # strip path components
            name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', name).strip(". ")
            return name or "upload"

        if _UPLOAD_OK:
            @app.post("/api/upload")
            async def upload_file(req: Request, file: UploadFile = FastAPIFile(...)):
                if not _auth(req):
                    return JSONResponse({"error": "Unauthorized"}, status_code=401)

                safe = _safe_filename(file.filename or "upload")
                dest = self._uploads_dir / safe
                stem, suffix = Path(safe).stem, Path(safe).suffix
                counter = 1
                while dest.exists():
                    dest = self._uploads_dir / f"{stem}_{counter}{suffix}"
                    counter += 1

                size = 0
                max_bytes = MAX_UPLOAD_MB * 1024 * 1024
                try:
                    with open(dest, "wb") as fout:
                        while True:
                            chunk = await file.read(65536)
                            if not chunk:
                                break
                            size += len(chunk)
                            if size > max_bytes:
                                fout.close()
                                dest.unlink(missing_ok=True)
                                return JSONResponse(
                                    {"error": f"File too large (max {MAX_UPLOAD_MB} MB)"},
                                    status_code=413,
                                )
                            fout.write(chunk)
                except Exception as exc:
                    try:
                        dest.unlink(missing_ok=True)
                    except Exception:
                        pass
                    return JSONResponse({"error": str(exc)}, status_code=500)

                asyncio.create_task(self.broadcast({
                    "type": "file_received",
                    "name": dest.name,
                    "size": size,
                    "saved_to": str(self._uploads_dir),
                }))
                return JSONResponse({"ok": True, "name": dest.name, "size": size})
        else:
            @app.post("/api/upload")
            async def upload_unavailable(req: Request):
                return JSONResponse(
                    {"error": "File uploads require: pip install python-multipart"},
                    status_code=503,
                )

        @app.get("/api/files")
        async def list_files(req: Request):
            if not _auth(req):
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            files = []
            try:
                for f in sorted(
                    (p for p in self._uploads_dir.iterdir() if p.is_file()),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                ):
                    files.append({"name": f.name, "size": f.stat().st_size})
            except Exception:
                pass
            return JSONResponse({"files": files})

        @app.get("/uploads/{filename}")
        async def download_file(filename: str, token: str = ""):
            # Auth via query param — browser <a download> can't send custom headers
            tok = token.strip()
            if not _valid(tok):
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            if (
                not filename
                or ":" in filename
                or "/" in filename
                or "\\" in filename
                or ".." in filename
                or "\x00" in filename
                or Path(filename).is_absolute()
            ):
                return JSONResponse({"error": "Invalid filename"}, status_code=400)
            uploads_root = self._uploads_dir.resolve()
            target = (self._uploads_dir / filename).resolve()
            if target == uploads_root or not target.is_relative_to(uploads_root):
                return JSONResponse({"error": "Invalid path"}, status_code=400)
            if not target.exists() or not target.is_file():
                return JSONResponse({"error": "Not found"}, status_code=404)
            return FileResponse(str(target), filename=target.name)

        @app.websocket("/ws")
        async def ws_ep(websocket: WebSocket, token: str = ""):
            tok = token.strip()
            if not _valid(tok):
                await websocket.close(code=4001)
                return
            await websocket.accept()
            self._clients.add(websocket)
            self._ws_tokens[websocket] = tok
            for entry in self._history[-50:]:
                try:
                    await websocket.send_json(entry)
                except Exception:
                    break
            try:
                while True:
                    data = await websocket.receive_json()
                    msg_type = data.get("type")
                    if msg_type == "globe_hello":
                        self._globe_clients.add(websocket)
                        continue
                    if msg_type == "globe_focus_ack":
                        if self._globe_focus_ack is not None:
                            self._globe_focus_ack.set()
                        continue
                    if msg_type == "command":
                        enc = data.get("enc", "")
                        if enc:
                            t = self._decrypt(tok, enc)
                        elif self._lan_enabled():
                            await websocket.send_json({
                                "type": "error",
                                "error": "Encrypted command ('enc') is required in LAN mode",
                            })
                            t = None
                        else:
                            t = (data.get("text") or "").strip()
                        if t:
                            await self._command_queue.put(t)
                            if self._wake_callback:
                                self._wake_callback()
            except WebSocketDisconnect:
                pass
            finally:
                self._clients.discard(websocket)
                self._globe_clients.discard(websocket)
                self._ws_tokens.pop(websocket, None)

        # ── World Intelligence API (G1) ───────────────────────────────────

        @app.get("/api/world/layers")
        async def world_layers_ep(req: Request, kinds: str = "quake,disaster"):
            if not _auth(req):
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            raw_kinds = [k.strip().lower() for k in kinds.split(",") if k.strip()]
            valid = [k for k in raw_kinds if k in ("quake", "disaster", "conflict")]
            if not valid:
                return JSONResponse(
                    {"error": "Invalid kinds; expected comma-separated quake,disaster,conflict"},
                    status_code=400,
                )
            svc = self._get_world_intel()
            data = await svc.acall(lambda: svc.get_layers(valid))
            return JSONResponse(data)

        @app.get("/api/world/country/{iso2}")
        async def world_country_ep(iso2: str, req: Request, native: bool = False):
            if not _auth(req):
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            from core.world_intel.models import normalize_iso2
            code = normalize_iso2(iso2)
            if not code:
                return JSONResponse({"error": "Invalid ISO2 country code"}, status_code=400)
            svc = self._get_world_intel()
            brief = await svc.acall(lambda: svc.get_country_brief(code, native=native))
            return JSONResponse(brief.to_dict())

        @app.get("/api/world/topic")
        async def world_topic_ep(req: Request, q: str = ""):
            if not _auth(req):
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            query = q.strip()
            if not query or len(query) > 200:
                return JSONResponse({"error": "Query parameter 'q' is required (1-200 chars)"}, status_code=400)
            svc = self._get_world_intel()
            data = await svc.acall(lambda: svc.get_topic_news(query))
            return JSONResponse(data)

        return app

    # ── serve ─────────────────────────────────────────────────────────────

    async def _serve_redirector(self, bind_host: str = "0.0.0.0") -> None:
        """A plain-HTTP listener whose only job is to send people to HTTPS."""
        from fastapi.responses import RedirectResponse

        bounce = FastAPI(docs_url=None, redoc_url=None)
        target_host = self._display_host()

        @bounce.get("/{path:path}")
        async def _to_https(path: str, request: Request):
            query = f"?{request.url.query}" if request.url.query else ""
            return RedirectResponse(
                f"https://{target_host}:{SECURE_PORT}/{path}{query}",
                status_code=307)

        cfg = uvicorn.Config(bounce, host=bind_host, port=PORT,
                             log_level="warning")
        print(f"[Dashboard] Type by hand:  {target_host}:{PORT}  "
              f"(redirects to HTTPS on port {SECURE_PORT})")
        await uvicorn.Server(cfg).serve()

    async def serve(self) -> None:
        if not _DEPS_OK:
            print("[Dashboard] fastapi/uvicorn not installed — dashboard disabled.")
            print("[Dashboard] Run:  pip install fastapi 'uvicorn[standard]' cryptography")
            return

        lan = self._lan_enabled()
        cfg_data = self._read_config()
        want_https = lan or bool(cfg_data.get("dashboard_https", False))

        if want_https:
            _ensure_certs()

        use_ssl  = self._ssl_enabled()
        ssl_key  = BASE_DIR / "config" / "certs" / "jarvis.key"
        ssl_cert = BASE_DIR / "config" / "certs" / "jarvis.crt"

        # Mandatory HTTPS on LAN: if LAN is requested but TLS certs could not
        # be created, refuse to expose unencrypted HTTP on 0.0.0.0 and fall
        # back safely to localhost-only.
        if lan and not use_ssl:
            print("[Dashboard] ❌ 'dashboard_lan': true requires HTTPS, but TLS "
                  "certificates could not be created (install 'cryptography'). "
                  "Falling back to localhost (127.0.0.1) only.")
            lan = False

        bind_host   = "0.0.0.0" if lan else "127.0.0.1"
        listen_port = SECURE_PORT if use_ssl else PORT

        if lan:
            # Startup only CHECKS firewall rules when LAN is actually enabled.
            asyncio.get_running_loop().run_in_executor(
                None, report_network_access, PORT, SECURE_PORT)

        if use_ssl:
            asyncio.create_task(self._serve_redirector(bind_host))
        else:
            print(f"[Dashboard] Local-only mode (http://127.0.0.1:{PORT}). "
                  'Set "dashboard_lan": true in config/api_keys.json to enable '
                  f"LAN access over mandatory HTTPS (port {SECURE_PORT}).")

        cfg = uvicorn.Config(
            self.app, host=bind_host,
            port=listen_port, log_level="warning",
            **({"ssl_keyfile": str(ssl_key), "ssl_certfile": str(ssl_cert)}
               if use_ssl else {}),
        )

        # CAN THIS PORT ACTUALLY BE TAKEN?
        #
        # uvicorn raises when the port is busy, and under pythonw.exe there is
        # no console for that to be seen in — so a second JARVIS, or anything
        # else already on 8000, produced a dashboard that was silently dead
        # while the HUD went on showing a QR code pointing at it. The phone
        # then reports ERR_CONNECTION_REFUSED, which is true and impossible to
        # act on.
        #
        # Asking first costs a millisecond and turns that into a sentence.
        import socket as _socket
        # No SO_REUSEADDR. On Windows that option lets a second socket bind a
        # port another socket already holds — which is exactly the condition
        # being tested for, so setting it made the probe always succeed.
        _probe = _socket.socket()
        try:
            _probe.bind((bind_host, listen_port))
        except OSError as exc:
            _probe.close()
            self._bind_error = (
                f"port {listen_port} is already in use — "
                f"another copy of JARVIS is probably running. Close it and "
                f"restart, or the phone dashboard will stay unreachable "
                f"({exc.__class__.__name__})")
            print(f"[Dashboard] {self._bind_error}")
            return
        _probe.close()

        print(f"[Dashboard] {self.get_url()}")
        print("[Dashboard] Press 'Remote Control' in JARVIS UI to get the QR code.")
        global _ACTIVE_DASHBOARD
        self._loop = asyncio.get_running_loop()
        _ACTIVE_DASHBOARD = self
        try:
            await uvicorn.Server(cfg).serve()
        finally:
            if _ACTIVE_DASHBOARD is self:
                _ACTIVE_DASHBOARD = None
            self._loop = None
            await self.aclose()


_ACTIVE_DASHBOARD: DashboardServer | None = None


def get_active_dashboard() -> DashboardServer | None:
    """Return the currently serving DashboardServer instance, or None."""
    return _ACTIVE_DASHBOARD
