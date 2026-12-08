#!/usr/bin/env python3
"""Emit a single, conservative heartbeat for a configured node."""

import argparse
from datetime import datetime, timezone
import glob
import http.client
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MIN_FREE_DISK_GB = 1.0
DEVICE_PATTERNS = {
    "gpio": ("/dev/gpiochip*", "/dev/gpiomem"),
    "spi": ("/dev/spidev*",),
    "i2c": ("/dev/i2c-[0-9]*",),
}
def load_spec(node_id):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", node_id):
        raise ValueError("invalid node ID")
    path = ROOT / "nodes" / (node_id + ".spec.yaml")
    with path.open(encoding="utf-8") as file:
        spec = json.load(file)
    if not isinstance(spec, dict) or spec.get("node_id") != node_id:
        raise ValueError("node spec must contain the requested node_id")
    capabilities = spec.get("capabilities")
    if not isinstance(capabilities, list) or any(
        not isinstance(capability, str) or not capability for capability in capabilities
    ):
        raise ValueError("capabilities must be a list of non-empty strings")
    if not isinstance(spec.get("tier"), str) or not spec["tier"]:
        raise ValueError("tier must be a non-empty string")
    minimum = spec.get("min_free_disk_gb", DEFAULT_MIN_FREE_DISK_GB)
    try:
        valid_minimum = (
            not isinstance(minimum, bool)
            and isinstance(minimum, (int, float))
            and math.isfinite(minimum)
            and minimum >= 0
        )
    except OverflowError:
        valid_minimum = False
    if not valid_minimum:
        raise ValueError("min_free_disk_gb must be a non-negative finite number")
    return spec, minimum


def accessible_device(pattern):
    for path in glob.glob(pattern):
        try:
            if stat.S_ISCHR(os.stat(path).st_mode) and os.access(path, os.R_OK | os.W_OK):
                return True
        except OSError:
            continue
    return False


def canbus_available():
    for path in glob.glob("/sys/class/net/*"):
        try:
            interface = Path(path)
            if (
                (interface / "type").read_text(encoding="ascii").strip() == "280"
                and (interface / "operstate").read_text(encoding="ascii").strip() == "up"
                and (interface / "device").exists()
            ):
                return True
        except (OSError, UnicodeError):
            continue
    return False


def ollama_models():
    connection = http.client.HTTPConnection("127.0.0.1", 11434, timeout=1)
    try:
        connection.request("GET", "/api/tags")
        response = connection.getresponse()
        if response.status != 200:
            return []
        raw = response.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            return []
        data = json.loads(raw)
        models = data.get("models") if isinstance(data, dict) else None
        if not isinstance(models, list):
            return []
        names = []
        for model in models:
            name = model.get("name") if isinstance(model, dict) else None
            if isinstance(name, str) and 0 < len(name) <= 256 and name not in names:
                names.append(name)
                if len(names) == 256:
                    break
        return names
    except (OSError, http.client.HTTPException, ValueError, UnicodeError):
        return []
    finally:
        connection.close()


def memory_bytes():
    """Return available and total physical memory when the OS exposes them."""
    if platform.system() == "Darwin":
        try:
            total = int(subprocess.run(
                ["sysctl", "-n", "hw.memsize"], capture_output=True, text=True,
                check=True, timeout=2
            ).stdout.strip())
            output = subprocess.run(
                ["vm_stat"], capture_output=True, text=True, check=True, timeout=2
            ).stdout
            page_match = re.search(r"page size of (\d+) bytes", output)
            pages = re.findall(r"^Pages (?:free|inactive|speculative):\s*(\d+)\.", output, re.MULTILINE)
            if total > 0 and page_match and pages:
                available = min(total, int(page_match.group(1)) * sum(map(int, pages)))
                return {"total": total, "available": available}
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    try:
        page_size = os.sysconf("SC_PAGE_SIZE")
        total = page_size * os.sysconf("SC_PHYS_PAGES")
        available = page_size * os.sysconf("SC_AVPHYS_PAGES")
        if page_size > 0 and total > 0 and available >= 0:
            return {"total": total, "available": available}
    except (AttributeError, OSError, ValueError):
        pass
    return {"total": None, "available": None}


def heartbeat(node_id):
    spec, minimum = load_spec(node_id)
    hardware = {
        name: any(accessible_device(pattern) for pattern in patterns)
        for name, patterns in DEVICE_PATTERNS.items()
    }
    hardware["canbus"] = canbus_available()
    declared_hardware = [name for name in hardware if name in spec["capabilities"]]
    hardware["hardware-hil"] = bool(declared_hardware) and all(
        hardware[name] for name in declared_hardware
    )
    models = ollama_models()
    hardware["ollama"] = bool(models)

    try:
        disk = shutil.disk_usage(ROOT)
        free_bytes = disk.free
        total_bytes = disk.total
        disk_ok = free_bytes >= minimum * (1024 ** 3)
    except OSError:
        free_bytes = total_bytes = None
        disk_ok = False

    capabilities = [
        capability
        for capability in spec["capabilities"]
        if disk_ok and (capability not in hardware or hardware[capability])
    ]
    try:
        load_average = list(os.getloadavg())
    except (AttributeError, OSError):
        load_average = None
    return {
        "ts": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "event": "heartbeat",
        "node_id": node_id,
        "capabilities": capabilities,
        "tier": spec["tier"],
        "telemetry": {
            "hostname": platform.node(),
            "os": platform.system(),
            "architecture": platform.machine(),
            "cpu_count": os.cpu_count(),
            "load_average": load_average,
            "memory_bytes": memory_bytes(),
            "disk_free_bytes": free_bytes,
            "disk_total_bytes": total_bytes,
            "min_free_disk_gb": minimum,
            "disk_ok": disk_ok,
            "hardware": hardware,
            "ollama_models": models,
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--node", required=True, help="node ID")
    args = parser.parse_args(argv)
    try:
        result = heartbeat(args.node)
    except (OSError, ValueError) as error:
        print("node probe: {}".format(error), file=sys.stderr)
        return 1
    print(json.dumps(result, allow_nan=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
