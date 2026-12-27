"""lgtvc setup: install units, pair, import/migrate/rollback legacy config."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import socket
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from .. import config as config_mod
from ..ssap.handshake import KeyStore

if TYPE_CHECKING:
    from ..ssap.client import SsapClient

DAEMON_UNIT = "lgtvc-daemon.service"
SHUTDOWN_UNIT = "lgtvc-shutdown.service"
SLEEP_UNIT = "lgtvc-sleep.service"
MQTT_UNIT = "lgtvc-mqtt.service"
SYSTEM_UNIT_DIR = Path("/etc/systemd/system")

# Optional MQTT/Home Assistant bridge. System service (needs the /run IPC
# socket + broker creds, must run without a login). python -m, like the daemon.
MQTT_UNIT_TEMPLATE = """\
[Unit]
Description=LGTV Companion MQTT / Home Assistant bridge
After=lgtvc-daemon.service network-online.target
Wants=network-online.target
BindsTo=lgtvc-daemon.service

[Service]
Type=simple
{user_line}ExecStart={python_bin} -m lgtvcompanion.mqtt.main
Restart=on-failure
RestartSec=10
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
"""

DAEMON_UNIT_TEMPLATE = """\
[Unit]
Description=LGTV Companion daemon
Wants=network-online.target
After=network-online.target NetworkManager-wait-online.service

[Service]
Type=simple
# Launch the venv interpreter directly with -m, NOT the pip console-script
# entry point: on Bazzite (ostree + SELinux), exec'ing the lib_t-labelled
# lgtvc-daemon wrapper leaves the process in a domain whose outbound socket
# connects all fail with EACCES. `python -m` is unaffected. (Cost a very long
# debugging session to isolate — do not "simplify" back to the console script.)
{user_line}ExecStart={python_bin} -m lgtvcompanion.daemon.main --config {config_path}
Restart=on-failure
RestartSec=3
RuntimeDirectory=lgtv-companion
StateDirectory=lgtv-companion
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
"""

# Reboot leaves the TV on; only poweroff/halt pull this in (Conflicts=reboot
# gives deterministic reboot-vs-shutdown). systemd waits for this oneshot
# before proceeding, so no daemon inhibitor is needed.
SHUTDOWN_UNIT_TEMPLATE = """\
[Unit]
Description=Power off LG TV on shutdown (not reboot)
Conflicts=reboot.target
DefaultDependencies=no
Before=poweroff.target halt.target

[Service]
Type=oneshot
ExecStart={python_bin} -m lgtvcompanion.cli.main --direct --config {config_path} -poweroff
TimeoutStartSec=15
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=poweroff.target halt.target
"""

# Suspend/resume via sleep.target ordering (the proven legacy pattern):
# ExecStart (off) runs and systemd WAITS for it before suspending; ExecStop
# (on) runs at resume. Short-lived processes, so no inhibitor/EACCES issue.
SLEEP_UNIT_TEMPLATE = """\
[Unit]
Description=Power off LG TV on suspend, on at resume
Before=sleep.target
StopWhenUnneeded=yes

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart={python_bin} -m lgtvcompanion.cli.main --direct --config {config_path} -poweroff
ExecStop={python_bin} -m lgtvcompanion.cli.main --direct --config {config_path} --wait-network -poweron
TimeoutStartSec=15
TimeoutStopSec=45
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=sleep.target
"""

AGENT_UNIT = "lgtvc-agent.service"
USER_UNIT_DIR = Path("/etc/systemd/user")

# --- user-mode (no root) units: everything as `--user` services -------------
# The daemon handles suspend/resume/shutdown itself (daemon_power_events) since
# user units can't bind system sleep.target/poweroff.target.
USER_DAEMON_UNIT_TEMPLATE = """\
[Unit]
Description=LGTV Companion daemon (user)
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
ExecStart={python_bin} -m lgtvcompanion.daemon.main --config {config_path}
Restart=on-failure
RestartSec=3
RuntimeDirectory=lgtv-companion
StateDirectory=lgtv-companion

[Install]
WantedBy=default.target
"""

USER_MQTT_UNIT_TEMPLATE = """\
[Unit]
Description=LGTV Companion MQTT / Home Assistant bridge (user)
After=lgtvc-daemon.service network-online.target
Wants=network-online.target
BindsTo=lgtvc-daemon.service

[Service]
Type=simple
ExecStart={python_bin} -m lgtvcompanion.mqtt.main
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
"""

# Runs in the graphical session: /dev/input is readable there via the seat's
# uaccess ACL, which the SELinux-confined system daemon is denied.
AGENT_UNIT_TEMPLATE = """\
[Unit]
Description=LGTV Companion session agent
PartOf=graphical-session.target
After=graphical-session.target

[Service]
# python -m, not the console script — same reason as the daemon unit
ExecStart={python_bin} -m lgtvcompanion.agent.main
Restart=on-failure
RestartSec=5

[Install]
WantedBy=graphical-session.target
"""

TRAY_UNIT = "lgtvc-tray.service"

# Self-skips outside a real desktop: gamescope/Steam Game Mode DOES register a
# StatusNotifierWatcher but has no usable Qt tray (QSystemTrayIcon SIGABRTs), so
# skip gamescope/SteamOS sessions explicitly, then require a tray host.
TRAY_UNIT_TEMPLATE = """\
[Unit]
Description=LGTV Companion tray
PartOf=graphical-session.target
After=graphical-session.target

[Service]
ExecCondition=/bin/sh -c 'case "$XDG_CURRENT_DESKTOP" in *gamescope*|*steamos*|*Steam*) exit 1;; esac; busctl --user list --no-legend | grep -q StatusNotifierWatcher'
ExecStart={python_bin} -m lgtvcompanion.tray.app
Restart=on-failure
RestartSec=30

[Install]
WantedBy=graphical-session.target
"""

LEGACY_UNITS = ["lgtv-startup.service", "lgtv-shutdown.service", "lgtv-sleep.service"]
LEGACY_USER_UNIT = "tv-wake-on-input.service"


def _python_bin() -> str:
    """The venv interpreter. Units exec this with -m rather than the console
    scripts (see the daemon unit comment for why)."""
    return sys.executable


def _module_available(python_bin: str, module: str) -> bool:
    try:
        subprocess.run([python_bin, "-c", f"import {module}"],
                       check=True, capture_output=True)
        return True
    except (subprocess.CalledProcessError, OSError):
        return False


def _tray_available(python_bin: str) -> bool:
    return _module_available(python_bin, "PySide6")


def _run(cmd: list[str], *, check: bool = True) -> subprocess.CompletedProcess:
    print(f"+ {' '.join(cmd)}")
    return subprocess.run(cmd, check=check, capture_output=False)


def cmd_install(args: argparse.Namespace) -> int:
    if args.mode == "user":
        return _install_user(args)
    if os.geteuid() != 0:
        sys.exit("system install needs root (sudo lgtvc setup install --mode system)")
    config_path = config_mod.SYSTEM_CONFIG
    config_path.parent.mkdir(parents=True, exist_ok=True)
    user_line = f"User={args.service_user}\n" if args.service_user != "root" else ""
    python_bin = _python_bin()
    (SYSTEM_UNIT_DIR / DAEMON_UNIT).write_text(DAEMON_UNIT_TEMPLATE.format(
        python_bin=python_bin, config_path=config_path, user_line=user_line))
    (SYSTEM_UNIT_DIR / SHUTDOWN_UNIT).write_text(SHUTDOWN_UNIT_TEMPLATE.format(
        python_bin=python_bin, config_path=config_path))
    (SYSTEM_UNIT_DIR / SLEEP_UNIT).write_text(SLEEP_UNIT_TEMPLATE.format(
        python_bin=python_bin, config_path=config_path))
    mqtt_available = _module_available(python_bin, "aiomqtt")
    if mqtt_available:
        (SYSTEM_UNIT_DIR / MQTT_UNIT).write_text(MQTT_UNIT_TEMPLATE.format(
            python_bin=python_bin, user_line=user_line))
    USER_UNIT_DIR.mkdir(parents=True, exist_ok=True)
    (USER_UNIT_DIR / AGENT_UNIT).write_text(AGENT_UNIT_TEMPLATE.format(
        python_bin=python_bin))
    # tray unit only if PySide6 is importable (the [tray] extra is installed)
    tray_available = _tray_available(python_bin)
    if tray_available:
        (USER_UNIT_DIR / TRAY_UNIT).write_text(TRAY_UNIT_TEMPLATE.format(
            python_bin=python_bin))
    _run(["systemctl", "--global", "enable", AGENT_UNIT], check=False)
    _run(["systemctl", "daemon-reload"])
    print(f"installed {DAEMON_UNIT}, {SHUTDOWN_UNIT} (not enabled) "
          f"and {AGENT_UNIT} (user, globally enabled)")
    if tray_available:
        print(f"tray unit installed — enable per user with: "
              f"systemctl --user enable --now {TRAY_UNIT}")
    else:
        print("tray not installed (PySide6 missing) — "
              "pip install 'lgtvcompanion[tray]' then re-run setup install")
    if mqtt_available:
        print(f"MQTT bridge unit installed — set mqtt.enabled in the config, then: "
              f"sudo systemctl enable --now {MQTT_UNIT}")
    print("next: lgtvc setup import-legacy   (or: lgtvc setup pair --host <tv-ip>)")
    return 0


def _install_user(args: argparse.Namespace) -> int:
    """Per-user install (no root): all components as `--user` services; the
    daemon handles power transitions via logind (daemon_power_events)."""
    if os.geteuid() == 0:
        sys.exit("user install must NOT be run as root — run as your login user")
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    config_path = config_mod.user_config_path()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    python_bin = _python_bin()

    (unit_dir / DAEMON_UNIT).write_text(USER_DAEMON_UNIT_TEMPLATE.format(
        python_bin=python_bin, config_path=config_path))
    (unit_dir / AGENT_UNIT).write_text(AGENT_UNIT_TEMPLATE.format(python_bin=python_bin))
    tray_available = _tray_available(python_bin)
    if tray_available:
        (unit_dir / TRAY_UNIT).write_text(TRAY_UNIT_TEMPLATE.format(python_bin=python_bin))
    mqtt_available = _module_available(python_bin, "aiomqtt")
    if mqtt_available:
        (unit_dir / MQTT_UNIT).write_text(USER_MQTT_UNIT_TEMPLATE.format(
            python_bin=python_bin))

    # seed daemon_power_events=true so suspend/resume/shutdown are handled
    # in-daemon (no system sleep/poweroff oneshots in user mode)
    cfg = config_mod.load(config_path) if config_path.exists() else config_mod.Config()
    cfg.global_.daemon_power_events = True
    config_mod.save(cfg, config_path)

    _run(["systemctl", "--user", "daemon-reload"], check=False)
    _run(["systemctl", "--user", "enable", DAEMON_UNIT, AGENT_UNIT], check=False)
    print(f"user units installed in {unit_dir}")
    print("enable lingering so it runs without an active login:")
    print(f"  loginctl enable-linger {os.environ.get('USER', 'you')}")
    print("then: lgtvc setup pair --host <tv-ip>  and  "
          "systemctl --user start lgtvc-daemon lgtvc-agent")
    if tray_available:
        print(f"tray: systemctl --user enable --now {TRAY_UNIT}")
    if mqtt_available:
        print(f"MQTT: set mqtt.enabled in {config_path}, then "
              f"systemctl --user enable --now {MQTT_UNIT}")
    return 0


def _match_state_owner(*paths: Path) -> None:
    """Give files root just wrote under the system state dir to its owner.

    Once the daemon has run, systemd's StateDirectory= has chowned the dir to
    the service user — and because the top level then already matches, it never
    re-chowns what's added inside later. A key saved by `sudo lgtvc setup pair`
    after that stays root-only and the daemon can't read it (#26)."""
    if os.geteuid() != 0:
        return
    try:
        st = config_mod.SYSTEM_STATE.stat()
    except OSError:
        return
    if st.st_uid == 0:
        return   # daemon hasn't started yet; its first start chowns the tree
    for p in paths:
        try:
            os.chown(p, st.st_uid, st.st_gid)
        except OSError:
            pass


URI_NETWORK_INFO = "com.webos.service.connectionmanager/getinfo"
PROC_ARP = Path("/proc/net/arp")
_MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")


def _norm_mac(mac: object) -> str | None:
    if not isinstance(mac, str):
        return None
    mac = mac.strip().lower().replace("-", ":")
    if not _MAC_RE.match(mac) or mac == "00:00:00:00:00:00":
        return None
    return mac


def _arp_mac(host: str) -> str | None:
    """The kernel neighbour-table entry for `host` (Linux; same LAN only)."""
    try:
        lines = PROC_ARP.read_text().splitlines()[1:]
    except OSError:
        return None
    for line in lines:
        cols = line.split()
        # IP address, HW type, Flags, HW address, Mask, Device; 0x2 = complete
        if len(cols) >= 4 and cols[0] == host and int(cols[2], 16) & 0x2:
            return _norm_mac(cols[3])
    return None


def _reported_macs(node: object) -> list[tuple[bool, str]]:
    """Every `macAddress` in a getinfo reply (wired and Wi-Fi sections; the
    exact nesting varies by webOS version), flagged if its section is the
    connected interface."""
    out: list[tuple[bool, str]] = []
    if isinstance(node, dict):
        mac = _norm_mac(node.get("macAddress"))
        if mac:
            out.append(("connected" in (node.get("state"), node.get("status")), mac))
        for value in node.values():
            out.extend(_reported_macs(value))
    elif isinstance(node, list):
        for value in node:
            out.extend(_reported_macs(value))
    return out


async def _tv_macs(client: SsapClient, host: str) -> list[str]:
    """The TV's MAC address(es) for Wake-on-LAN. Asked from the TV first (the
    connected interface first); failing that, read from the neighbour table —
    we've just talked to the TV, so on the same LAN its entry is fresh."""
    from ..ssap.client import SsapError
    try:
        info = await client.request(URI_NETWORK_INFO)
    except (SsapError, ConnectionError, TimeoutError):
        info = {}
    macs: list[str] = []
    for _, mac in sorted(_reported_macs(info), key=lambda f: not f[0]):
        if mac not in macs:
            macs.append(mac)
    if not macs:
        arp = _arp_mac(host)
        if arp:
            macs.append(arp)
    return macs


def cmd_import_legacy(args: argparse.Namespace) -> int:
    legacy = Path(args.legacy_dir)
    if not legacy.exists():
        sys.exit(f"{legacy} not found")
    cfg, client_key = config_mod.import_legacy(legacy)
    cfg.global_.dry_run = True  # soak first; migrate-legacy flips it off
    config_mod.save(cfg, config_mod.SYSTEM_CONFIG)
    print(f"wrote {config_mod.SYSTEM_CONFIG} (dry_run=true for the soak)")
    if client_key:
        store = KeyStore(config_mod.SYSTEM_STATE / "keys")
        store.save(cfg.devices[0].id, client_key)
        _match_state_owner(store.directory, store.path(cfg.devices[0].id))
        print(f"client key copied to {store.path(cfg.devices[0].id)}")
    else:
        print("no legacy client.key found — run: lgtvc setup pair")
    return 0


def cmd_import_windows(args: argparse.Namespace) -> int:
    src = Path(args.file)
    if not src.exists():
        sys.exit(f"{src} not found")
    cfg, keys = config_mod.import_windows(src)
    target = (config_mod.SYSTEM_CONFIG if os.geteuid() == 0
              else config_mod.user_config_path())
    config_mod.save(cfg, target)
    print(f"wrote {target} ({len(cfg.devices)} device(s))")
    state = (config_mod.SYSTEM_STATE if os.geteuid() == 0
             else config_mod.user_state_path())
    store = KeyStore(state / "keys")
    for device_id, key in keys.items():
        store.save(device_id, key)
        _match_state_owner(store.directory, store.path(device_id))
        print(f"session key imported for {device_id}")
    if not keys:
        print("no session keys in the file — run: lgtvc setup pair")
    return 0


def cmd_pair(args: argparse.Namespace) -> int:
    cfg_path = config_mod.find_config()
    target = cfg_path or (config_mod.SYSTEM_CONFIG if os.geteuid() == 0
                          else config_mod.user_config_path())
    cfg: config_mod.Config | None = None
    dirty = False
    if args.host:
        device = config_mod.DeviceConfig(id=args.device, host=args.host)
        cfg = config_mod.load(cfg_path) if cfg_path else config_mod.Config()
        existing = cfg.device(device.id)
        if existing is None:
            cfg.devices.append(device)
            dirty = True
        elif existing.host != args.host:
            existing.host = args.host
            dirty = True
    elif cfg_path:
        cfg = config_mod.load(cfg_path)
        found = cfg.device(args.device) or (cfg.devices[0] if cfg.devices else None)
        if found is None:
            sys.exit("no devices configured — pass --host")
        device = found
    else:
        sys.exit("no config found — pass --host <tv-ip>")

    async def do_pair() -> None:
        nonlocal dirty
        from ..ssap.client import SsapClient, SsapError
        store = KeyStore((config_mod.SYSTEM_STATE if os.geteuid() == 0
                          else config_mod.user_state_path()) / "keys")
        client = SsapClient(
            device.host, use_ssl=device.ssl, client_key=None,
            on_new_key=lambda key: store.save(device.id, key),
            on_pairing_prompt=lambda: print(
                "→ Approve the connection on the TV (press OK on the prompt)…"))
        await client.connect(pairing=True)
        print(f"paired; key stored for device {device.id!r}")
        _match_state_owner(store.directory, store.path(device.id))
        try:
            entry = cfg.device(device.id) if cfg is not None else None
            if entry is not None and not entry.mac:
                entry.mac = await _tv_macs(client, device.host)
                if entry.mac:
                    dirty = True
                    print(f"TV MAC address: {', '.join(entry.mac)} (for Wake-on-LAN)")
                else:
                    print("couldn't read the TV's MAC address — add it as \"mac\" "
                          "in the config, or Wake-on-LAN can't power the TV on")
            if cfg is not None and dirty:
                try:
                    config_mod.save(cfg, target)
                    print(f"wrote {target}")
                    if cfg_path is not None:
                        print("restart lgtvc-daemon to pick up the change")
                except PermissionError:
                    print(f"can't write {target} — re-run with sudo to save the device")
            from ..ssap.luna import enable_tv_wol
            try:
                await enable_tv_wol(client)
                print("enabled the TV's 'Turn on via network' (WoL) setting")
            except (SsapError, ConnectionError, TimeoutError) as e:
                # older webOS refuses the settings write; pairing still worked
                print(f"couldn't enable the TV's 'Turn on via network' setting "
                      f"({e}) — turn it on in the TV's network settings")
        finally:
            await client.close()

    asyncio.run(do_pair())
    return 0


def cmd_migrate_legacy(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        sys.exit("needs root")
    cfg = config_mod.load(config_mod.SYSTEM_CONFIG)
    if cfg.global_.dry_run and not args.keep_dry_run:
        cfg.global_.dry_run = False
        config_mod.save(cfg, config_mod.SYSTEM_CONFIG)
        print("dry_run -> false")
    for unit in LEGACY_UNITS:
        _run(["systemctl", "disable", "--now", unit], check=False)
    if args.legacy_user:
        _run(["systemctl", "--machine", f"{args.legacy_user}@.host", "--user",
              "disable", "--now", LEGACY_USER_UNIT], check=False)
    _run(["systemctl", "enable", DAEMON_UNIT, SHUTDOWN_UNIT, SLEEP_UNIT])
    # restart (not just enable --now): a running daemon must reload the
    # config now that dry_run flipped off
    _run(["systemctl", "restart", DAEMON_UNIT])
    print("migrated: legacy units disabled, lgtvc units enabled")
    print("rollback anytime: sudo lgtvc setup rollback-legacy")
    return 0


def cmd_rollback_legacy(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        sys.exit("needs root")
    _run(["systemctl", "disable", "--now", DAEMON_UNIT, SHUTDOWN_UNIT, SLEEP_UNIT],
         check=False)
    for unit in LEGACY_UNITS:
        _run(["systemctl", "enable", "--now", unit], check=False)
    if args.legacy_user:
        _run(["systemctl", "--machine", f"{args.legacy_user}@.host", "--user",
              "enable", "--now", LEGACY_USER_UNIT], check=False)
    print("rolled back to the legacy lgtvcontrol units")
    return 0


def cmd_map_display(args: argparse.Namespace) -> int:
    from ..daemon.topology import connected_displays
    displays = connected_displays()
    if not displays:
        print("no connected displays with EDID found under /sys/class/drm")
        return 1
    print("connected displays:")
    for connector, key in displays.items():
        marker = "  <- LG" if key.startswith("GSM") else ""
        print(f"  {connector}: {key}{marker}")
    if not args.device:
        print("\nassign one with: lgtvc setup map-display --device tv1 [--key <key>]")
        return 0
    key = args.key
    if key is None:
        lg = [k for k in displays.values() if k.startswith("GSM")]
        if len(lg) != 1:
            print(f"{'no' if not lg else 'several'} LG display(s) found — "
                  "pass --key explicitly")
            return 1
        key = lg[0]
    cfg_path = config_mod.find_config()
    if cfg_path is None:
        sys.exit("no config found")
    cfg = config_mod.load(cfg_path)
    dev = cfg.device(args.device)
    if dev is None:
        sys.exit(f"unknown device {args.device!r}")
    dev.unique_display_key = key
    config_mod.save(cfg, cfg_path)
    print(f"{args.device}: unique_display_key = {key}")
    print("enable the feature with global.topology.enabled = true, then "
          "restart lgtvc-daemon")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    path = config_mod.find_config()
    if path is None:
        print("no config found")
        return 1
    print(f"# {path}")
    print(json.dumps(json.loads(path.read_text()), indent=2))
    return 0


def cmd_offline_mode(args: argparse.Namespace) -> int:
    """Toggle offline_mode: when on, the app makes zero internet connections
    (no update check, no cloud MQTT broker). TV control is LAN-only regardless."""
    cfg_path = config_mod.find_config()
    if cfg_path is None:
        sys.exit("no config found — run: lgtvc setup pair --host <tv-ip>")
    cfg = config_mod.load(cfg_path)
    if args.state is None:
        print("on" if cfg.global_.offline_mode else "off")
        return 0
    cfg.global_.offline_mode = args.state == "on"
    config_mod.save(cfg, cfg_path)
    print(f"offline_mode = {args.state}")
    print("Restart the affected services for it to take effect:")
    print("  systemctl --user restart lgtvc-agent      # stops the update check")
    print("  sudo systemctl restart lgtvc-mqtt         # if the MQTT bridge is running")
    return 0


def _query(cmd: list[str]) -> str:
    """Run a read-only command and return its output; exit readably on failure."""
    try:
        return subprocess.run(cmd, check=True, capture_output=True, text=True,
                              env={**os.environ, "LC_ALL": "C"}).stdout.strip()
    except FileNotFoundError:
        sys.exit(f"{cmd[0]} not found (this command needs NetworkManager and iproute2)")
    except subprocess.CalledProcessError as e:
        sys.exit(f"{' '.join(cmd)} failed: {(e.stderr or '').strip()}")


def _wired_connection(host: str) -> tuple[str, str]:
    """(interface, NetworkManager connection UUID) of the wired link to `host`."""
    try:
        addr = socket.gethostbyname(host)
    except OSError as e:
        sys.exit(f"can't resolve {host}: {e}")
    routes = json.loads(_query(["ip", "-j", "route", "get", addr]) or "[]")
    iface = routes[0].get("dev") if routes else None
    if not iface:
        sys.exit(f"no network route to {host}")
    kind = _query(["nmcli", "-g", "GENERAL.TYPE", "device", "show", iface])
    if kind != "ethernet":
        sys.exit(f"{iface} is {kind or 'unknown'}, not wired Ethernet. For Wi-Fi, "
                 "set global.daemon_power_events (see docs/troubleshooting.md)")
    uuid = _query(["nmcli", "-g", "GENERAL.CON-UUID", "device", "show", iface])
    if not uuid:
        sys.exit(f"{iface} has no active NetworkManager connection")
    return iface, uuid


def cmd_suspend_network(args: argparse.Namespace) -> int:
    """Keep the wired link up during suspend so lgtvc-sleep can reach the TV.

    NetworkManager takes interfaces down as soon as a suspend is announced,
    before any Before=sleep.target unit runs, but skips those that have
    Wake-on-LAN enabled. So this toggles Wake-on-LAN on the PC's connection."""
    cfg_path = config_mod.find_config()
    devices = config_mod.load(cfg_path).devices if cfg_path else []
    if not devices:
        sys.exit("no device configured — run: lgtvc setup pair --host <tv-ip>")
    iface, uuid = _wired_connection(devices[0].host)
    prop = "802-3-ethernet.wake-on-lan"
    current = _query(["nmcli", "-g", prop, "connection", "show", uuid])
    if args.state is None:
        print("off" if current in ("", "default", "ignore") else "on")
        return 0
    try:
        _run(["nmcli", "connection", "modify", uuid, prop,
              "magic" if args.state == "on" else "default"])
        print(f"reconnecting {iface} (the network drops briefly)")
        _run(["nmcli", "connection", "up", uuid])
    except subprocess.CalledProcessError as e:
        sys.exit(f"nmcli failed (exit {e.returncode}); try again with sudo")
    if args.state == "on":
        wakeup = Path(f"/sys/class/net/{iface}/device/power/wakeup")
        if wakeup.exists() and wakeup.read_text().strip() != "enabled":
            print(f"warning: {iface} does not report Wake-on-LAN as enabled; the "
                  "driver may not support it, and the link may still drop on suspend")
        print("note: a magic packet from the LAN can now wake this PC")
    print(f"suspend-network = {args.state}")
    return 0


def cmd_steam_controller(args: argparse.Namespace) -> int:
    """Toggle steam_controller: detect Steam Controller input over hidraw, so it
    keeps the TV awake in gamescope where Steam claims the controller and no
    evdev events are emitted. Inert without a Valve controller. --wake controls
    whether controller input may also power on a fully-off TV."""
    cfg_path = config_mod.find_config()
    if cfg_path is None:
        sys.exit("no config found — run: lgtvc setup pair --host <tv-ip>")
    cfg = config_mod.load(cfg_path)
    if args.state is None and args.wake is None:
        # first line stays the bare enabled state for script compatibility
        print("on" if cfg.global_.steam_controller.enabled else "off")
        print(f"wake = {'on' if cfg.global_.steam_controller.wake else 'off'}")
        return 0
    if args.state is not None:
        cfg.global_.steam_controller.enabled = args.state == "on"
    if args.wake is not None:
        cfg.global_.steam_controller.wake = args.wake == "on"
    config_mod.save(cfg, cfg_path)
    if args.state is not None:
        print(f"steam_controller = {args.state}")
    if args.wake is not None:
        print(f"steam_controller.wake = {args.wake}")
    print("Restart the agent for it to take effect:")
    print("  systemctl --user restart lgtvc-agent")
    return 0


def _capture_hidraw(path: str, seconds: float) -> None:
    """Read a hidraw node for `seconds` and summarise report IDs + which byte
    offsets moved — the on-device check for Steam Controller detection."""
    import select
    import time
    print(f"\ncapturing {path} for {seconds:g}s ...")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as e:
        print(f"  cannot open: {e}")
        return
    counts: dict[int, int] = {}
    changed: dict[int, set[int]] = {}
    last: dict[int, bytes] = {}
    deadline = time.monotonic() + seconds
    try:
        while (remaining := deadline - time.monotonic()) > 0:
            if not select.select([fd], [], [], remaining)[0]:
                continue
            try:
                data = os.read(fd, 256)
            except BlockingIOError:
                continue
            except OSError:
                break
            if not data:
                continue
            rid = data[0]
            counts[rid] = counts.get(rid, 0) + 1
            prev = last.get(rid)
            if prev is not None and len(prev) == len(data):
                offs = changed.setdefault(rid, set())
                offs.update(i for i, (a, b) in enumerate(zip(data, prev, strict=True))
                            if a != b)
            last[rid] = data
    finally:
        os.close(fd)
    if not counts:
        print("  no reports (is the controller awake? try pressing a button)")
        return
    for rid in sorted(counts):
        offsets = sorted(changed.get(rid, set()))
        print(f"  report 0x{rid:02x}: {counts[rid]} frames, "
              f"changed offsets: {offsets or 'none'}")


def cmd_hidraw_scan(args: argparse.Namespace) -> int:
    """Diagnostic: list /dev/hidraw* nodes (vendor:product, name, readability)
    and, for readable Valve controllers, capture reports to confirm access and
    show which bytes move."""
    import glob as globmod

    from ..daemon.hidraw import SYSFS_HIDRAW, VALVE_VID, hidraw_info
    from ..daemon.inputdev import is_synthetic

    nodes = sorted(globmod.glob("/dev/hidraw*"))
    if not nodes:
        print("no /dev/hidraw* nodes found")
        return 0
    valve: list[str] = []
    for path in nodes:
        vid, pid, name = hidraw_info(path)
        vidpid = (f"{vid:04x}:{pid:04x}" if vid is not None and pid is not None
                  else "?")
        readable = os.access(path, os.R_OK)
        virtual = vid == VALVE_VID and is_synthetic(path, SYSFS_HIDRAW)
        mark = ("  <- Valve (virtual: emulated/streamed pad, ignored)" if virtual
                else "  <- Valve" if vid == VALVE_VID else "")
        print(f"{path}  {vidpid}  "
              f"{'readable' if readable else 'NO READ ACCESS'}  {name}{mark}")
        if vid == VALVE_VID and readable and not virtual:
            valve.append(path)
    if not valve:
        print("\nno readable Valve (28de) controller found — if you have one, "
              "install Steam's udev rules (steam-devices) and run as the seat user")
    elif args.seconds > 0:
        for path in valve:
            _capture_hidraw(path, args.seconds)
    else:
        print(f"\nre-run with --seconds N to capture from: {', '.join(valve)}")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="lgtvc setup")
    sub = parser.add_subparsers(dest="action", required=True)

    p = sub.add_parser("install", help="install systemd units")
    p.add_argument("--mode", choices=["system", "user"], default="system")
    p.add_argument("--service-user", default=os.environ.get("SUDO_USER", "root"))
    p.set_defaults(func=cmd_install)

    p = sub.add_parser("import-legacy", help="import /etc/lgtvcontrol settings")
    p.add_argument("--legacy-dir", default=str(config_mod.LEGACY_DIR))
    p.set_defaults(func=cmd_import_legacy)

    p = sub.add_parser("import-windows",
                       help="import an upstream LGTV Companion config.json")
    p.add_argument("--file", required=True)
    p.set_defaults(func=cmd_import_windows)

    p = sub.add_parser("pair", help="pair with a TV (shows a prompt on the TV)")
    p.add_argument("--device", default="tv1")
    p.add_argument("--host", help="TV IP (defaults to the configured device)")
    p.set_defaults(func=cmd_pair)

    p = sub.add_parser("migrate-legacy", help="cut over from the legacy units")
    p.add_argument("--legacy-user", default=os.environ.get("SUDO_USER") or None,
                   help="user owning the legacy tv-wake-on-input unit")
    p.add_argument("--keep-dry-run", action="store_true")
    p.set_defaults(func=cmd_migrate_legacy)

    p = sub.add_parser("rollback-legacy", help="switch back to the legacy units")
    p.add_argument("--legacy-user", default=os.environ.get("SUDO_USER") or None)
    p.set_defaults(func=cmd_rollback_legacy)

    p = sub.add_parser("map-display",
                       help="list connected displays / bind one to a device")
    p.add_argument("--device")
    p.add_argument("--key")
    p.set_defaults(func=cmd_map_display)

    p = sub.add_parser("show", help="print the active config")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("offline-mode",
                       help="privacy: no internet (update check off, LAN-only MQTT)")
    p.add_argument("state", nargs="?", choices=["on", "off"],
                   help="omit to print the current state")
    p.set_defaults(func=cmd_offline_mode)

    p = sub.add_parser("suspend-network",
                       help="keep wired Ethernet up on suspend so the TV can be turned off")
    p.add_argument("state", nargs="?", choices=["on", "off"],
                   help="omit to print the current state")
    p.set_defaults(func=cmd_suspend_network)

    p = sub.add_parser("steam-controller",
                       help="detect Steam Controller input in gamescope (hidraw)")
    p.add_argument("state", nargs="?", choices=["on", "off"],
                   help="omit to print the current state")
    p.add_argument("--wake", choices=["on", "off"], default=None,
                   help="controller input may power on a fully-off TV")
    p.set_defaults(func=cmd_steam_controller)

    p = sub.add_parser("hidraw-scan",
                       help="diagnose Steam Controller hidraw access + input")
    p.add_argument("--seconds", type=float, default=0.0,
                   help="capture reports for N seconds from Valve controllers")
    p.set_defaults(func=cmd_hidraw_scan)

    args = parser.parse_args(argv)
    return args.func(args)
