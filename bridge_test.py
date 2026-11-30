"""
Bridge connection test (Python standard library only)
Usage: python bridge_test.py            (reads bridge / component from station_schedule.json in this folder)
       python bridge_test.py https://localhost:8443/v1 vw_zonals/socket0/pzm_sequencer
Send a screenshot of the whole output to find which stage fails.
"""
import json
import os
import socket
import ssl
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

here = Path(__file__).resolve().parent
bridge, component = "https://localhost:8443/v1", "vw_zonals/socket0/pzm_sequencer"
sched = here / "station_schedule.json"
if sched.is_file():
    try:
        cfg = json.loads(sched.read_text(encoding="utf-8-sig"))
        bridge = cfg.get("bridge", bridge)
        component = cfg.get("component", component)
        print(f"[0] station_schedule.json: bridge={bridge!r} component={component!r}")
    except Exception as e:
        print(f"[0] cannot read station_schedule.json: {e}")
if len(sys.argv) > 1:
    bridge = sys.argv[1]
if len(sys.argv) > 2:
    component = sys.argv[2]

u = urllib.parse.urlparse(bridge)
host, port = u.hostname, u.port or (443 if u.scheme == "https" else 80)
print(f"    scheme={u.scheme} host={host} port={port}")
print("    proxy env:", {k: v for k, v in os.environ.items() if "proxy" in k.lower()} or "none")
print("    urllib proxies:", urllib.request.getproxies() or "none")

print("\n[1] DNS")
addrs = []
try:
    for fam, _, _, _, sa in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        addrs.append((fam, sa))
        print("    ", sa)
except Exception as e:
    print("    FAIL", e)

print("\n[2] TCP connect (is the bridge listening on this port?)")
for fam, sa in addrs + [(socket.AF_INET, ("127.0.0.1", port))]:
    t = time.perf_counter()
    try:
        with socket.create_connection(sa[:2], timeout=5):
            print(f"     {sa[0]}:{port}  OK ({(time.perf_counter() - t) * 1e3:.0f} ms)")
    except Exception as e:
        print(f"     {sa[0]}:{port}  FAIL {e}")

if u.scheme == "https":
    print("\n[3] TLS handshake")
    try:
        ctx = ssl._create_unverified_context()
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            with ctx.wrap_socket(s, server_hostname=host) as ss:
                print("     OK", ss.version(), ss.cipher()[0])
    except Exception as e:
        print("     FAIL", repr(e))

print("\n[4] HTTP calls")
opener = urllib.request.build_opener(
    urllib.request.HTTPSHandler(context=ssl._create_unverified_context()),
    urllib.request.ProxyHandler({}))
base = bridge.rstrip("/")
for url in (f"{base}/IOManager/enumerateComponents",
            f"{base}/{component}/isConnected",
            f"{base}/{component}/isSequenceRunning"):
    t = time.perf_counter()
    try:
        with opener.open(url, timeout=35) as r:
            txt = r.read().decode("utf-8", "replace")
        print(f"     OK  {url}\n         -> {txt[:500]}  ({(time.perf_counter() - t) * 1e3:.0f} ms)")
    except urllib.error.HTTPError as e:
        print(f"     HTTP {e.code}  {url}\n         -> {e.read()[:500]!r}")
    except Exception as e:
        print(f"     FAIL {url}\n         -> {e!r}")

input("\nPress Enter to exit...")
