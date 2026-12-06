"""Helpers for the gNB Manager tests: real uric RIC, real uric-sim, real xApp processes."""

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
XAPP = os.path.join(REPO, "uric", "xapps", "gnb_manager_xapp.py")
BIN = os.path.dirname(sys.executable)
LOGS = os.environ.get("T5GM_LOGS", "/tmp/t5gm-logs")
os.makedirs(LOGS, exist_ok=True)

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""), flush=True)
    return bool(cond)


def summary():
    bad = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} checks passed")
    for n, _, d in bad:
        print("  FAILED:", n, d)
    return not bad


def spawn(name, args, cwd=REPO):
    log = open(os.path.join(LOGS, name + ".log"), "w")
    p = subprocess.Popen(args, cwd=cwd, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    p._log = log
    return p


def ric(*extra, http_port=8080):
    return spawn("ric", [os.path.join(BIN, "uric"), "--transport", "tcp", "--http-port", str(http_port), *extra])


def sim(*extra, nodes=3, ues=4, churn=0.05, seed=1, name="sim"):
    return spawn(name, [os.path.join(BIN, "uric-sim"), "--transport", "tcp", "--nodes", str(nodes),
                        "--ues", str(ues), "--churn", str(churn), "--seed", str(seed), *extra])


def xapp(*extra, name="xapp"):
    return spawn(name, [sys.executable, XAPP, "--ric", "127.0.0.1:4560", *extra])


def stop(p, sig=signal.SIGINT, timeout=15):
    if p is None or p.poll() is not None:
        return p.returncode if p else None
    os.killpg(p.pid, sig) if sig != signal.SIGINT else p.send_signal(sig)
    try:
        return p.wait(timeout)
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)
        return p.wait(5)


def http(method, url, body=None, headers=None, timeout=20):
    """Return (status, json body or text)."""
    data = None
    h = dict(headers or {})
    if body is not None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        h.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw, code = r.read(), r.status
    except urllib.error.HTTPError as e:
        raw, code = e.read(), e.code
    try:
        return code, json.loads(raw)
    except ValueError:
        return code, raw.decode(errors="replace")


def get(url, **kw):
    return http("GET", url, **kw)


def post(url, body, **kw):
    return http("POST", url, body, **kw)


def wait_for(fn, timeout=30, step=0.5, desc=""):
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        try:
            last = fn()
            if last:
                return last
        except (OSError, ValueError, KeyError, TypeError):
            pass
        time.sleep(step)
    return last


def port_open(port, host="127.0.0.1"):
    s = socket.socket()
    s.settimeout(0.5)
    try:
        s.connect((host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def subs_of(owner, ric_http="http://127.0.0.1:8080"):
    code, subs = get(ric_http + "/api/subscriptions")
    return [s for s in subs if s.get("owner") == owner and s.get("state") not in ("deleted",)]


def mean(xs):
    xs = [x for x in xs if isinstance(x, (int, float))]
    return sum(xs) / len(xs) if xs else None
