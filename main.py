"""Legion Go Charge Limit - Decky Loader backend.

Two ways to limit charging, picked automatically:

1. If the kernel exposes a sysfs threshold (charge_control_end_threshold), use
   it. That allows an adjustable limit (slider).
2. Otherwise toggle the Legion Go's firmware 80% limit through the ACPI WMI
   method \\_SB.GZFD.WMAE (feature id 0x03010001) using the out-of-tree
   `acpi_call` module (/proc/acpi/call). The method and feature id were
   identified from Handheld Daemon's src/adjustor/core/lenovo.py (hhd-dev/hhd).
"""

import asyncio
import glob
import json
import os
import re
import shutil
import subprocess
import time
from collections import deque

try:
    import decky
except ImportError:  # older Decky Loader releases
    import decky_plugin as decky

ACPI_CALL = os.environ.get("CLC_ACPI_CALL", "/proc/acpi/call")
METHOD = r"\_SB.GZFD.WMAE"
FEATURE_ID = 0x03010001
REAPPLY_EVERY = 300  # seconds; re-assert the limit periodically while enabled
RESUME_GAP = 15      # seconds of suspend (wall clock vs monotonic) = "resumed"
CHECK_EVERY = 60     # seconds between firmware read-back checks
WATCH_INTERVAL = 5   # seconds between watcher ticks
LIMIT_MIN, LIMIT_MAX = 50, 100  # slider range; 100 = limit off

POWER_SUPPLY = os.environ.get("CLC_POWER_SUPPLY", "/sys/class/power_supply")
OS_RELEASE = os.environ.get("CLC_OS_RELEASE", "/etc/os-release")
DMI_DIR = os.environ.get("CLC_DMI", "/sys/class/dmi/id")
PROC_DIR = os.environ.get("CLC_PROC", "/proc")
THRESHOLD_FILES = ("charge_control_end_threshold", "charge_stop_threshold")


# ---------------------------------------------------------------- helpers ---

def _buf(data: bytes) -> str:
    return "b" + data.hex()


def _get_cmd() -> str:
    return f"{METHOD} 0x0 0x11 {_buf(FEATURE_ID.to_bytes(4, 'little'))}"


def _set_cmd(enable: bool) -> str:
    payload = FEATURE_ID.to_bytes(4, "little") + int(bool(enable)).to_bytes(4, "little")
    return f"{METHOD} 0x0 0x12 {_buf(payload)}"


def _parse_enabled(out: str):
    """Best-effort parse of acpi_call output. Returns True/False/None."""
    nums = re.findall(r"0x[0-9a-fA-F]+", out or "")
    if not nums:
        return None
    return int(nums[0], 16) != 0


def _clean_env():
    """Decky is a PyInstaller bundle; its LD_LIBRARY_PATH breaks system tools
    like pacman/modprobe. Restore the original one."""
    env = dict(os.environ)
    orig = env.pop("LD_LIBRARY_PATH_ORIG", None)
    env.pop("LD_LIBRARY_PATH", None)
    if orig is not None:
        env["LD_LIBRARY_PATH"] = orig
    env["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/bin:/usr/sbin:/bin:/sbin"
    env["LC_ALL"] = "C"
    return env


def _ensure_module():
    if os.path.exists(ACPI_CALL):
        return
    try:
        subprocess.run(["modprobe", "acpi_call"], check=False, capture_output=True,
                       timeout=10, env=_clean_env())
    except Exception as e:  # noqa: BLE001
        decky.logger.warning(f"modprobe acpi_call failed: {e}")
    if not os.path.exists(ACPI_CALL):
        raise RuntimeError(
            "acpi_call kernel module not available (/proc/acpi/call missing)"
        )


def _acpi(cmd: str) -> str:
    """Blocking: run one ACPI call and return its raw output."""
    _ensure_module()
    with open(ACPI_CALL, "w") as f:
        f.write(cmd)
    with open(ACPI_CALL) as f:
        out = f.read().strip("\x00\n\r ")
    if not out or out.startswith("Error"):
        raise RuntimeError(f"ACPI call failed: {out or 'no output'}")
    return out


def _settings_path() -> str:
    return os.path.join(decky.DECKY_PLUGIN_SETTINGS_DIR, "settings.json")


def _load_settings():
    """Returns (enabled|None, threshold|None)."""
    try:
        with open(_settings_path()) as f:
            d = json.load(f)
    except Exception:  # noqa: BLE001
        return None, None
    e = d.get("enabled")
    t = d.get("threshold")
    if not (isinstance(t, int) and not isinstance(t, bool) and LIMIT_MIN <= t <= LIMIT_MAX):
        t = None
    return (None if e is None else bool(e)), t


def _save_settings(enabled, threshold):
    os.makedirs(decky.DECKY_PLUGIN_SETTINGS_DIR, exist_ok=True)
    with open(_settings_path(), "w") as f:
        json.dump({"enabled": bool(enabled), "threshold": threshold}, f)


# ------------------------------------------------------------ sysfs / info ---

def _read_text(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except Exception:  # noqa: BLE001
        return None


def _sysfs_path():
    for bat in sorted(glob.glob(os.path.join(POWER_SUPPLY, "BAT*"))):
        for name in THRESHOLD_FILES:
            p = os.path.join(bat, name)
            if os.path.exists(p):
                return p
    return None


def _write_sysfs(path, value):
    with open(path, "w") as f:
        f.write(str(int(value)))


def _battery_info():
    """(capacity|None, status|None, ac_online|None)"""
    cap = status = ac = None
    for d in sorted(glob.glob(os.path.join(POWER_SUPPLY, "*"))):
        t = _read_text(os.path.join(d, "type"))
        if t == "Battery" and cap is None:
            c = _read_text(os.path.join(d, "capacity"))
            cap = int(c) if c and c.isdigit() else None
            status = _read_text(os.path.join(d, "status"))
        elif t in ("Mains", "USB"):
            o = _read_text(os.path.join(d, "online"))
            if o is not None:
                ac = bool(ac) or o == "1"
    return cap, status, ac


def _os_info():
    info = {"version": None, "build": None, "kernel": os.uname().release}
    try:
        with open(OS_RELEASE) as f:
            for line in f:
                for key, name in (("VERSION_ID=", "version"), ("BUILD_ID=", "build")):
                    if line.startswith(key):
                        info[name] = line.split("=", 1)[1].strip().strip('"')
    except Exception:  # noqa: BLE001
        pass
    return info


# ------------------------------------------------------------------ state ---
# Decky does not reliably call methods on a Plugin instance (self can be the
# class or something else entirely), so all state lives at module level and
# the Plugin methods never touch `self`.

class _S:
    enabled = None      # None = user never configured it; don't touch hardware
    threshold = None    # chosen limit in percent (80 for the plain toggle)
    last_error = None
    last_applied = None
    task = None
    lock = None


def _lock():
    if _S.lock is None:
        _S.lock = asyncio.Lock()
    return _S.lock


async def _run(cmd: str) -> str:
    async with _lock():
        return await asyncio.get_running_loop().run_in_executor(None, _acpi, cmd)


async def _apply(enabled: bool):
    decky.logger.info(f"Setting 80% charge limit (ACPI) -> {enabled}")
    await _run(_set_cmd(enabled))


def _desired_threshold() -> int:
    if _S.threshold is not None:
        return _S.threshold
    return 80 if _S.enabled else 100


async def _apply_current():
    """Push the saved setting to the hardware via whichever interface exists."""
    p = _sysfs_path()
    if p:
        v = _desired_threshold()
        decky.logger.info(f"Setting charge threshold (sysfs) -> {v}%")
        await asyncio.get_running_loop().run_in_executor(None, _write_sysfs, p, v)
    else:
        await _apply(bool(_S.enabled))
    _S.last_applied = time.time()


async def _read_hw():
    """What the firmware currently reports: {'mode', 'threshold', 'enabled'}."""
    p = _sysfs_path()
    if p:
        v = _read_text(p)
        t = int(v) if v and v.isdigit() else None
        return {"mode": "sysfs", "threshold": t, "enabled": None if t is None else t < 100}
    out = await _run(_get_cmd())
    return {"mode": "acpi", "threshold": None, "enabled": _parse_enabled(out)}


def _drifted(hw) -> bool:
    if hw["mode"] == "sysfs":
        return hw["threshold"] is not None and hw["threshold"] != _desired_threshold()
    return hw["enabled"] is not None and hw["enabled"] != bool(_S.enabled)


async def _status(error=None):
    loop = asyncio.get_running_loop()
    err = error
    hw = hw_t = None
    mode = "sysfs" if _sysfs_path() else "acpi"
    if not _I.running:
        try:
            r = await _read_hw()
            hw, hw_t = r["enabled"], r["threshold"]
        except Exception as e:  # noqa: BLE001
            err = err or str(e)
    cap, bstat, ac = await loop.run_in_executor(None, _battery_info)
    if _S.enabled is not None:
        thr = _desired_threshold()
    else:
        thr = hw_t if hw_t else 100
    return {
        "enabled": bool(_S.enabled),
        "configured": _S.enabled is not None,
        "mode": mode,
        "threshold": thr,
        "hardware": hw,
        "hardware_threshold": hw_t,
        "error": err,
        "module_missing": mode == "acpi" and not os.path.exists(ACPI_CALL),
        "readonly": await loop.run_in_executor(None, _readonly_state),
        "battery": {"capacity": cap, "status": bstat},
        "ac": ac,
        "system": _os_info(),
        "last_applied": _S.last_applied,
        "install": {
            "running": _I.running,
            "ok": _I.ok,
            "step": _I.step,
            "log": list(_I.log)[-12:],
        },
    }


def _extract_enabled(args, kwargs, key="enabled"):
    """Find the requested state however Decky passed it."""
    if key in kwargs:
        return bool(kwargs[key])
    for a in args:
        if isinstance(a, dict) and key in a:
            return bool(a[key])
    for a in args:
        if isinstance(a, bool):
            return a
    raise ValueError(f"no '{key}' value in call args={args!r} kwargs={kwargs!r}")


def _extract_int(args, kwargs, key):
    if key in kwargs:
        return int(kwargs[key])
    for a in args:
        if isinstance(a, dict) and key in a:
            return int(a[key])
    for a in args:
        if isinstance(a, int) and not isinstance(a, bool):
            return a
    raise ValueError(f"no '{key}' value in call args={args!r} kwargs={kwargs!r}")


def _readonly_state():
    """True = system partition locked (read-only), False = unlocked, None = unknown."""
    try:
        r = subprocess.run(["steamos-readonly", "status"], capture_output=True,
                           text=True, timeout=10, env=_clean_env())
        out = (r.stdout + r.stderr).lower()
        if "disabled" in out:
            return False
        if "enabled" in out:
            return True
    except Exception as e:  # noqa: BLE001
        decky.logger.warning(f"steamos-readonly status failed: {e}")
    return None


def _set_readonly(locked: bool):
    r = subprocess.run(["steamos-readonly", "enable" if locked else "disable"],
                       capture_output=True, text=True, timeout=60, env=_clean_env())
    if r.returncode != 0:
        raise RuntimeError(f"steamos-readonly failed: {(r.stdout + r.stderr).strip()[:200]}")


# ------------------------------------------------------------- installer ---

class _I:
    running = False
    ok = None
    step = ""
    log = deque(maxlen=300)
    task = None


def _log(line: str):
    _I.log.append(line[:300])


async def _sh(*cmd, timeout=1200, check=True):
    _log("$ " + " ".join(cmd))
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        env=_clean_env(), limit=2 ** 20,
    )

    async def reader():
        async for raw in proc.stdout:
            text = raw.decode(errors="replace").rstrip()
            if text:
                _log(text)

    try:
        await asyncio.wait_for(asyncio.gather(reader(), proc.wait()), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError(f"{cmd[0]} timed out")
    if check and proc.returncode != 0:
        raise RuntimeError(f"{cmd[0]} exited with code {proc.returncode}")
    return proc.returncode


async def _find_headers_pkg(rel: str) -> str:
    m = re.search(r"neptune-(\d+)", rel)
    if not m:
        raise RuntimeError(f"Kernel '{rel}' doesn't look like a SteamOS neptune kernel")
    num = m.group(1)
    guess = f"linux-neptune-{num}-headers"
    if await _sh("pacman", "-Si", guess, check=False) == 0:
        return guess
    out = subprocess.run(["pacman", "-Ssq", "headers"], capture_output=True, text=True,
                         env=_clean_env()).stdout.split()
    cands = [p for p in out if "neptune" in p and num in p]
    if len(cands) == 1:
        return cands[0]
    raise RuntimeError(f"Could not determine kernel headers package for {rel} (candidates: {cands})")


async def _install():
    _I.running, _I.ok = True, None
    unlocked = False
    try:
        if os.geteuid() != 0:
            raise RuntimeError("Plugin is not running as root")
        rel = os.uname().release
        free = shutil.disk_usage("/").free
        _log(f"kernel {rel}; {free // 2**20} MiB free on /")
        if free < 300 * 2 ** 20:
            raise RuntimeError("Less than 300 MiB free on the system partition")

        _I.step = "Unlocking system partition"
        await _sh("steamos-readonly", "disable", check=False)
        unlocked = True

        _I.step = "Preparing package keys"
        await _sh("pacman-key", "--init")
        await _sh("pacman-key", "--populate", "archlinux", "holo", check=False)

        _I.step = "Syncing package databases"
        await _sh("pacman", "-Sy", "--noconfirm")

        _I.step = "Finding kernel headers"
        headers = await _find_headers_pkg(rel)
        _log(f"headers package: {headers}")

        _I.step = "Installing build tools + acpi_call (this takes a while)"
        await _sh("pacman", "-S", "--needed", "--noconfirm", "dkms", "gcc", "make",
                  headers, "acpi_call-dkms")

        if not os.path.exists(f"/usr/lib/modules/{rel}/build"):
            raise RuntimeError(
                f"Installed headers don't match the running kernel ({rel}). "
                "Update SteamOS and reboot, then try again.")

        _I.step = "Building module"
        await _sh("dkms", "autoinstall", "-k", rel, check=False)
        await _sh("depmod", "-a", rel, check=False)
        await _sh("modprobe", "acpi_call", check=False)

        if not os.path.exists(ACPI_CALL):
            raise RuntimeError("acpi_call still not loaded after install; see log")
        _I.ok = True
        _I.step = "Done"
        _log("acpi_call installed and loaded.")
        if _S.enabled is not None:
            await _apply_current()
    except Exception as e:  # noqa: BLE001
        _I.ok = False
        _I.step = f"Failed: {e}"
        _log(f"ERROR: {e}")
        decky.logger.error(f"install failed: {e}")
    finally:
        if unlocked:
            await _sh("steamos-readonly", "enable", check=False)
        _I.running = False
        try:
            os.makedirs(decky.DECKY_PLUGIN_LOG_DIR, exist_ok=True)
            with open(os.path.join(decky.DECKY_PLUGIN_LOG_DIR, "install.log"), "w") as f:
                f.write("\n".join(_I.log))
        except Exception:  # noqa: BLE001
            pass


async def _watch():
    loop = asyncio.get_running_loop()
    last_wall, last_mono = time.time(), time.monotonic()
    last_apply = last_check = 0.0
    last_ac = None
    first = True
    while True:
        try:
            if _S.enabled is not None and not _I.running:
                now_wall, now_mono = time.time(), time.monotonic()
                resumed = (now_wall - last_wall) - (now_mono - last_mono) > RESUME_GAP
                _, _, ac = await loop.run_in_executor(None, _battery_info)
                ac_changed = last_ac is not None and ac is not None and ac != last_ac
                if ac is not None:
                    last_ac = ac
                reason = None
                if first:
                    reason = "startup"
                elif resumed:
                    reason = "resume"
                elif ac_changed:
                    reason = "power source changed"
                elif now_mono - last_check > CHECK_EVERY:
                    last_check = now_mono
                    if _drifted(await _read_hw()):
                        reason = "firmware setting drifted"
                    elif _S.enabled and now_mono - last_apply > REAPPLY_EVERY:
                        reason = "periodic"
                if reason:
                    if reason in ("resume", "power source changed"):
                        await asyncio.sleep(3)  # let firmware/ACPI settle
                    if reason != "periodic":
                        decky.logger.info(f"Re-applying charge limit: {reason}")
                    await _apply_current()
                    _S.last_error = None
                    last_apply = last_check = time.monotonic()
                    first = False
        except Exception as e:  # noqa: BLE001
            _S.last_error = str(e)
            decky.logger.error(f"watcher: {e}")
            last_apply = last_check = time.monotonic()  # don't hammer on failure
            first = False
        last_wall, last_mono = time.time(), time.monotonic()
        await asyncio.sleep(WATCH_INTERVAL)


# ------------------------------------------------------- check + diagnostics ---

def _sh_out(cmd, timeout=15):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=_clean_env())
        return (r.stdout + r.stderr).strip(), r.returncode
    except Exception as e:  # noqa: BLE001
        return f"{type(e).__name__}: {e}", -1


def _plugin_version() -> str:
    dirs = [getattr(decky, "DECKY_PLUGIN_DIR", None), os.path.dirname(os.path.abspath(__file__))]
    for d in dirs:
        if not d:
            continue
        try:
            with open(os.path.join(d, "package.json")) as f:
                return str(json.load(f).get("version"))
        except Exception:  # noqa: BLE001
            continue
    return "unknown"


def _check_acpi_blocking():
    """Step-by-step explanation of why acpi_call is or isn't usable."""
    steps = []

    def add(name, ok, detail=""):
        steps.append({"name": name, "ok": ok, "detail": (detail or "")[:300]})

    rel = os.uname().release
    present = os.path.exists(ACPI_CALL)
    add("/proc/acpi/call exists", present, ACPI_CALL)
    modprobe_ok = None
    modprobe_out = ""
    if not present:
        modprobe_out, rc = _sh_out(["modprobe", "acpi_call"])
        modprobe_ok = rc == 0
        add("modprobe acpi_call", modprobe_ok, modprobe_out or ("ok" if modprobe_ok else "failed"))
        present = os.path.exists(ACPI_CALL)
        add("/proc/acpi/call exists after modprobe", present)
    built = None
    if not present:
        out, rc = _sh_out(["modinfo", "-n", "acpi_call"])
        built = rc == 0
        add(f"module is built for this kernel ({rel})", built, out)
        dk, _ = _sh_out(["dkms", "status"])
        lines = [l for l in dk.splitlines() if "acpi_call" in l]
        add("dkms knows acpi_call", any("installed" in l for l in lines), "; ".join(lines) or "no acpi_call entry")
        add("kernel headers present", os.path.exists(f"/usr/lib/modules/{rel}/build"))
    ok = False
    if present:
        try:
            out = _acpi(_get_cmd())
            add("ACPI read call works", True, out)
            ok = True
        except Exception as e:  # noqa: BLE001
            add("ACPI read call works", False, str(e))
    if ok:
        hint = "acpi_call works."
    elif present:
        hint = ("The module is loaded but the ACPI call failed. This device may not support "
                "this call; save diagnostics and open an issue.")
    elif built is False:
        hint = f"The module isn't built for kernel {rel} (a SteamOS update removes it). Press Install acpi_call."
    elif modprobe_ok is False:
        hint = "The module exists but won't load. See the modprobe message above and include it in an issue."
    else:
        hint = "The module still isn't available. Save diagnostics and open an issue."
    return {"ok": ok, "steps": steps, "hint": hint}


def _hhd_processes():
    found = set()
    try:
        for name in os.listdir(PROC_DIR):
            if name.isdigit():
                c = _read_text(os.path.join(PROC_DIR, name, "comm"))
                if c and c.startswith("hhd"):
                    found.add(c)
    except Exception:  # noqa: BLE001
        pass
    return sorted(found)


def _tail(path, n=40):
    try:
        with open(path, errors="replace") as f:
            return f.read().splitlines()[-n:]
    except Exception:  # noqa: BLE001
        return []


def _collect_blocking():
    rel = os.uname().release
    dmi = {k: _read_text(os.path.join(DMI_DIR, k)) for k in
           ("sys_vendor", "product_name", "product_version", "bios_vendor", "bios_version", "bios_date")}
    supplies = []
    for d in sorted(glob.glob(os.path.join(POWER_SUPPLY, "*"))):
        supplies.append(f"{os.path.basename(d)}={_read_text(os.path.join(d, 'type'))}")
    modules = _read_text(os.path.join(PROC_DIR, "modules")) or ""
    dk, _ = _sh_out(["dkms", "status"])
    try:
        free = shutil.disk_usage("/").free // 2 ** 20
    except Exception:  # noqa: BLE001
        free = None
    return {
        "dmi": dmi,
        "supplies": supplies,
        "loaded": any(l.startswith("acpi_call ") for l in modules.splitlines()),
        "dkms": [l for l in dk.splitlines() if "acpi_call" in l],
        "headers": os.path.exists(f"/usr/lib/modules/{rel}/build"),
        "hhd": _hhd_processes(),
        "free_mib": free,
        "plugin_log": _tail(getattr(decky, "DECKY_PLUGIN_LOG", "") or ""),
    }


async def _make_diagnostics():
    loop = asyncio.get_running_loop()
    st = await _status(_S.last_error)
    b = await loop.run_in_executor(None, _collect_blocking)
    raw = "n/a"
    if st["mode"] == "acpi":
        try:
            raw = await _run(_get_cmd())
        except Exception as e:  # noqa: BLE001
            raw = f"ERROR: {e}"
    d = b["dmi"]
    sysinfo = st["system"]
    age = f"{int(time.time() - st['last_applied'])}s ago" if st["last_applied"] else "never"
    key = [
        f"plugin: v{_plugin_version()}",
        f"device: {d['sys_vendor']} {d['product_name']} ({d['product_version']}), BIOS {d['bios_version']} {d['bios_date']}",
        f"SteamOS: {sysinfo['version']} (build {sysinfo['build']}), kernel {sysinfo['kernel']}",
        f"mode: {st['mode']}" + (f" ({_sysfs_path()})" if st["mode"] == "sysfs" else ""),
        f"saved setting: enabled={_S.enabled} threshold={_S.threshold}",
        f"firmware reports: enabled={st['hardware']} threshold={st['hardware_threshold']}",
        f"last applied: {age}; last error: {st['error']}",
        f"battery: {st['battery']['capacity']}% {st['battery']['status']}; plugged in: {st['ac']}",
        f"acpi_call: file={os.path.exists(ACPI_CALL)} loaded={b['loaded']} headers={b['headers']} dkms={b['dkms'] or 'none'}",
        f"hhd running: {b['hhd'] or 'no'}",
        f"steamos-readonly: {'locked' if st['readonly'] else 'UNLOCKED' if st['readonly'] is False else 'unknown'}; free on /: {b['free_mib']} MiB",
    ]
    text = "\n".join(
        ["Legion Go Charge Limit diagnostics",
         "generated: " + time.strftime("%Y-%m-%d %H:%M:%S %z"), ""]
        + key
        + ["power supplies: " + ", ".join(b["supplies"]), f"acpi read (raw): {raw}",
           "", "--- install log (last 40) ---"] + list(_I.log)[-40:]
        + ["", "--- plugin log (last 40) ---"] + b["plugin_log"]
    )
    text = re.sub(r"/home/[^/\s]+", "/home/USER", text)  # keep usernames out of public reports
    key = [re.sub(r"/home/[^/\s]+", "/home/USER", k) for k in key]
    path = os.path.join(decky.DECKY_PLUGIN_LOG_DIR, "diagnostics.txt")
    os.makedirs(decky.DECKY_PLUGIN_LOG_DIR, exist_ok=True)
    with open(path, "w") as f:
        f.write(text + "\n")
    os.chmod(path, 0o644)
    return {"path": path, "summary": key}


# ----------------------------------------------------------------- plugin ---

class Plugin:
    # exposed to the frontend

    async def get_status(self, *args, **kwargs):
        return await _status(_S.last_error)

    async def _commit(self, enabled, threshold):
        old = (_S.enabled, _S.threshold)
        _S.enabled, _S.threshold = enabled, threshold
        try:
            await _apply_current()
            _save_settings(_S.enabled, _S.threshold)
            _S.last_error = None
        except Exception:
            _S.enabled, _S.threshold = old
            raise

    async def set_limit(self, *args, **kwargs):
        """Plain on/off toggle (80% when on)."""
        try:
            # `self` itself is included in the search in case Decky shifted args
            enabled = _extract_enabled((self,) + args, kwargs)
            await Plugin._commit(self, enabled, 80 if enabled else 100)
            return await _status()
        except Exception as e:  # noqa: BLE001
            decky.logger.error(f"set_limit failed: {e}")
            _S.last_error = str(e)
            return await _status(str(e))

    async def set_threshold(self, *args, **kwargs):
        """Adjustable limit; only when the kernel exposes a sysfs threshold."""
        try:
            if not _sysfs_path():
                raise RuntimeError("This device has no adjustable charge threshold; use the 80% toggle")
            v = _extract_int((self,) + args, kwargs, "threshold")
            if not LIMIT_MIN <= v <= LIMIT_MAX:
                raise ValueError(f"threshold must be {LIMIT_MIN}-{LIMIT_MAX}")
            await Plugin._commit(self, v < 100, v)
            return await _status()
        except Exception as e:  # noqa: BLE001
            decky.logger.error(f"set_threshold failed: {e}")
            _S.last_error = str(e)
            return await _status(str(e))

    async def set_unlocked(self, *args, **kwargs):
        try:
            if _I.running:
                raise RuntimeError("Wait for the install to finish first")
            unlocked = _extract_enabled((self,) + args, kwargs, "unlocked")
            await asyncio.get_running_loop().run_in_executor(None, _set_readonly, not unlocked)
            return await _status(_S.last_error)
        except Exception as e:  # noqa: BLE001
            decky.logger.error(f"set_unlocked failed: {e}")
            return await _status(str(e))

    async def check_acpi(self, *args, **kwargs):
        """Manual acpi_call detection check; re-applies the saved setting if it now works."""
        try:
            result = await asyncio.get_running_loop().run_in_executor(None, _check_acpi_blocking)
            if result["ok"] and _S.enabled is not None and not _sysfs_path():
                try:
                    await _apply_current()
                    _S.last_error = None
                except Exception as e:  # noqa: BLE001
                    _S.last_error = str(e)
            st = await _status(_S.last_error)
        except Exception as e:  # noqa: BLE001
            decky.logger.error(f"check_acpi failed: {e}")
            result = {"ok": False, "steps": [], "hint": f"Check failed: {e}"}
            st = await _status(str(e))
        st["check"] = result
        return st

    async def run_diagnostics(self, *args, **kwargs):
        try:
            st = await _status(_S.last_error)
            st["diagnostics"] = await _make_diagnostics()
            return st
        except Exception as e:  # noqa: BLE001
            decky.logger.error(f"diagnostics failed: {e}")
            st = await _status(str(e))
            st["diagnostics"] = {"path": None, "summary": [f"Could not save diagnostics: {e}"]}
            return st

    async def start_install(self, *args, **kwargs):
        if not _I.running and not os.path.exists(ACPI_CALL):
            _I.log.clear()
            _I.task = asyncio.create_task(_install())
            await asyncio.sleep(0)
        return await _status(_S.last_error)

    # lifecycle

    async def _main(self, *args, **kwargs):
        _S.enabled, _S.threshold = _load_settings()
        decky.logger.info(
            f"Legion Go Charge Limit started (saved: enabled={_S.enabled}, threshold={_S.threshold}, "
            f"sysfs={'yes' if _sysfs_path() else 'no'})")
        _S.task = asyncio.create_task(_watch())

    async def _unload(self, *args, **kwargs):
        if _S.task:
            _S.task.cancel()
        decky.logger.info("Legion Go Charge Limit unloaded")
