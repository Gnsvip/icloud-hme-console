"""Recover the dedicated Apple egress without replaying application requests."""
import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import time
from urllib.parse import quote

import requests


CHECKS = (
    # Anonymous HEAD is forbidden (403); GET uses 401. Both prove the
    # certificate-verified authentication endpoint is responding.
    ("https://idmsa.apple.com/appleauth/auth", "401/403", {401, 403}),
    ("https://setup.icloud.com/setup/ws/1/validate", "400/421", {400, 421}),
    ("https://setup.icloud.com.cn/setup/ws/1/validate", "400/421", {400, 421}),
)
STATE_FILE = Path("/var/lib/icloud-hme-egress-watchdog/state.json")
CONFIG_FILE = Path("/etc/icloud-hme-egress/watchdog.json")
RESTART_COOLDOWN = 600


def save_state(state, path=STATE_FILE):
    temporary = path.with_suffix(".new")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2))
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


class Runtime:
    controller_url = "http://127.0.0.1:19092"
    proxy_url = "http://127.0.0.1:7892"

    def __init__(self, config):
        self.secret = config["secret"]
        self.nodes = config["nodes"]
        if not self.secret or not isinstance(self.nodes, list) or not 2 <= len(self.nodes) <= 8:
            raise ValueError("Invalid watchdog configuration")

    def api(self, method, path, **kwargs):
        with requests.Session() as session:
            session.trust_env = False
            session.headers["Authorization"] = "Bearer " + self.secret
            response = session.request(method, self.controller_url + path,
                                       timeout=(2, 8), **kwargs)
            response.raise_for_status()
            return response.json() if response.content else {}

    def current(self):
        group = self.api("GET", "/proxies/ICLOUD")
        if set(group["all"]) != set(self.nodes):
            raise ValueError("Proxy group changed; watchdog configuration must be updated")
        return group["now"]

    def route_ok(self):
        def check(case):
            url, _, expected = case
            with requests.Session() as session:
                session.trust_env = False
                session.proxies = {"http": self.proxy_url, "https": self.proxy_url}
                try:
                    response = session.head(url, timeout=(3, 5), allow_redirects=False)
                    return response.status_code in expected
                except requests.RequestException:
                    return False
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            return all(list(pool.map(check, CHECKS)))

    def node_ok(self, node):
        path = "/proxies/" + quote(node, safe="")
        # Mihomo's delay API may return 200 even for an unexpected upstream
        # HTTP status. Check the per-URL alive flags, not merely the delay.
        for url, expected, _ in CHECKS:
            try:
                self.api("GET", path + "/delay", params={"url": url, "timeout": 5000, "expected": expected})
            except requests.RequestException:
                return False
        snapshot = self.api("GET", path)
        return all(snapshot.get("extra", {}).get(url, {}).get("alive") is True for url, _, _ in CHECKS)

    def select(self, node):
        if node not in self.nodes:
            raise ValueError("Unknown egress node")
        self.api("PUT", "/proxies/ICLOUD", json={"name": node})
        if self.current() != node:
            raise RuntimeError("Proxy selection not confirmed")

    def restart(self):
        # Validate first; never restart the app or write its data/configuration.
        subprocess.run(["/usr/local/bin/mihomo", "-t", "-d", "/var/lib/icloud-hme-egress-watchdog/check",
                        "-f", "/etc/icloud-hme-egress/config.yaml"], check=True, capture_output=True, timeout=15)
        subprocess.run(["systemctl", "restart", "icloud-hme-egress.service"],
                       check=True, capture_output=True, timeout=20)
        time.sleep(2)


def tick(runtime, state, now, persist):
    """One bounded cycle. Restart cooldown is persisted before the side effect."""
    state = dict(state)
    state["checked_at"] = now
    state.pop("error_type", None)
    if runtime.route_ok():
        state.update(status="healthy", failures=0)
        return state
    state["failures"] = int(state.get("failures", 0)) + 1
    state["status"] = "degraded"
    if state["failures"] < 2:
        return state
    try:
        current = runtime.current()
        # Verify candidates without sending customer traffic through them.
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(3, len(runtime.nodes))) as pool:
            healthy = dict(zip(runtime.nodes, pool.map(runtime.node_ok, runtime.nodes)))
        state["healthy_nodes"] = sum(healthy.values())
        candidates = [node for node in runtime.nodes if node != current and healthy[node]]
        for node in candidates:
            runtime.select(node)
            if runtime.route_ok():
                state.update(status="switched", failures=0, last_switch=now,
                             selected_slot=runtime.nodes.index(node) + 1)
                return state
        # No verified alternative, or changing nodes did not restore the route.
        state["status"] = "unavailable"
    except ValueError:
        # An operator changed the allowlist: do not fight their configuration.
        state.update(status="configuration_changed", error_type="ValueError")
        return state
    except Exception as exc:
        state.update(status="unavailable", error_type=type(exc).__name__)
    last_restart = state.get("last_restart")
    if state["failures"] >= 3 and (last_restart is None or now - last_restart >= RESTART_COOLDOWN):
        state.update(last_restart=now, status="restarting")
        persist(state)
        try:
            runtime.restart()
            state.update(status="recovered" if runtime.route_ok() else "unavailable")
            if state["status"] == "recovered":
                state["failures"] = 0
        except Exception as exc:
            state.update(status="unavailable", error_type=type(exc).__name__)
    return state


def main():
    import fcntl
    os.umask(0o077)
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    with (STATE_FILE.parent / "run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
        previous = state.get("status")
        runtime = Runtime(json.loads(CONFIG_FILE.read_text()))
        state = tick(runtime, state, int(time.time()), save_state)
        save_state(state)
        if state["status"] != previous or state["status"] in ("switched", "recovered"):
            print(json.dumps(state), flush=True)


if __name__ == "__main__":
    main()
