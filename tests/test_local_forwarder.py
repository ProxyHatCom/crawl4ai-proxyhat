"""The browser gets a local forwarder that adds the gateway login (microsoft/playwright#40194)."""

import asyncio
import base64
import gc
import os
import socket
import subprocess
import sys
import threading
import time
import warnings

import pytest
from proxyhat import forwarder

from crawl4ai_proxyhat import ProxyHatRotationStrategy, proxyhat_proxy_config, release_proxy_config
from crawl4ai_proxyhat import strategy as strategy_mod


@pytest.fixture(autouse=True)
def _forwarder_on(monkeypatch):
    monkeypatch.delenv("PROXYHAT_LOCAL_FORWARDER", raising=False)
    yield
    with forwarder._shared_lock:
        leftovers = [fwd for fwd, _ in forwarder._shared.values()]
        forwarder._shared.clear()
    for fwd in leftovers:
        fwd.close()


def _login_of(local: str) -> str:
    for upstream, (fwd, _refs) in forwarder._shared.items():
        if fwd.server == local:
            return upstream.username
    raise AssertionError(f"no forwarder at {local}")


def _refs_of(local: str) -> int:
    return next(refs for fwd, refs in forwarder._shared.values() if fwd.server == local)


def _is_listening(local: str) -> bool:
    port = int(local.rsplit(":", 1)[1])
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
    except OSError:
        return False
    return True


def _strategy(**kwargs):
    return ProxyHatRotationStrategy("ph-1", "secret", **kwargs)


def test_config_points_at_a_local_forwarder_without_a_password():
    cfg = proxyhat_proxy_config(username="ph-1", password="secret", country="us")
    assert cfg.server.startswith("http://127.0.0.1:")
    assert not cfg.username
    assert not cfg.password
    assert _login_of(cfg.server) == "ph-1-country-us"


def test_forwarder_off_hands_the_gateway_login_to_the_browser(monkeypatch):
    monkeypatch.setenv("PROXYHAT_LOCAL_FORWARDER", "0")
    cfg = proxyhat_proxy_config(username="ph-1", password="secret", country="us")
    assert cfg.server == "http://gate.proxyhat.com:8080"
    assert cfg.username == "ph-1-country-us"
    assert forwarder._shared == {}


@pytest.mark.asyncio
async def test_rotating_takes_one_forwarder_for_the_strategy():
    strat = _strategy(country="us")
    first = await strat.get_next_proxy()
    second = await strat.get_next_proxy()
    assert first.server == second.server
    assert first is not second
    assert _refs_of(first.server) == 1
    assert _login_of(first.server) == "ph-1-country-us"


@pytest.mark.asyncio
async def test_each_session_gets_its_own_forwarder_and_release_stops_it():
    strat = _strategy()
    a = await strat.get_proxy_for_session("a")
    b = await strat.get_proxy_for_session("b")
    assert a.server != b.server
    assert "-sid-" in _login_of(a.server)
    assert (await strat.get_proxy_for_session("a")) is a
    assert _refs_of(a.server) == 1

    await strat.release_session("a")
    assert not _is_listening(a.server)
    assert _is_listening(b.server)


@pytest.mark.asyncio
async def test_expired_session_forwarder_outlives_the_session_for_the_grace_period(monkeypatch):
    strat = _strategy()
    old = await strat.get_proxy_for_session("s", ttl=1)
    proxy, _created, ttl = strat._sessions["s"]
    strat._sessions["s"] = (proxy, -1e12, ttl)  # lapse it
    strat._next_due = 0.0  # its deadline has come

    new = await strat.get_proxy_for_session("s", ttl=1)
    assert new.server != old.server
    assert _is_listening(old.server)  # a page may still be loading through it

    monkeypatch.setattr(strategy_mod, "_RETIRED_GRACE", 0.0)
    strat._next_due = 0.0
    await strat.get_proxy_for_session("other")
    assert not _is_listening(old.server)
    assert _is_listening(new.server)


@pytest.mark.asyncio
async def test_lapsed_session_nobody_asks_for_again_is_released_on_any_call(monkeypatch):
    monkeypatch.setattr(strategy_mod, "_RETIRED_GRACE", 0.0)
    strat = _strategy()
    old = await strat.get_proxy_for_session("job-1", ttl=60)
    proxy, _created, ttl = strat._sessions["job-1"]
    strat._sessions["job-1"] = (proxy, -1e12, ttl)  # lapse it
    strat._next_due = 0.0  # its deadline has come

    assert strat.get_active_sessions() == {}
    assert not _is_listening(old.server)


@pytest.mark.asyncio
async def test_lapsed_session_is_released_by_the_timer_without_further_calls(monkeypatch):
    monkeypatch.setattr(strategy_mod, "_RETIRED_GRACE", 0.1)
    strat = _strategy()
    cfg = await strat.get_proxy_for_session("job-1", ttl=1)
    await asyncio.sleep(0.7)
    assert _is_listening(cfg.server)  # session still live
    await asyncio.sleep(0.8)  # ttl, then the grace, both lapse with no call into the strategy
    assert not _is_listening(cfg.server)
    assert strat._sessions == {}


@pytest.mark.asyncio
async def test_close_releases_everything_once_and_spares_shared_forwarders():
    strat = _strategy(country="us")
    other = _strategy(country="us")
    rotating = (await strat.get_next_proxy()).server
    assert (await other.get_next_proxy()).server == rotating
    assert _refs_of(rotating) == 2
    sticky = (await strat.get_proxy_for_session("s")).server

    strat.close()
    strat.close()
    await strat.aclose()

    assert _refs_of(rotating) == 1  # still owned by ``other``
    assert _is_listening(rotating)
    assert not _is_listening(sticky)
    assert strat.get_active_sessions() == {}

    again = (await strat.get_next_proxy()).server  # usable after close
    assert again == rotating
    assert _refs_of(rotating) == 2
    strat.close()
    assert _refs_of(rotating) == 1


@pytest.mark.asyncio
async def test_a_dropped_strategy_releases_its_forwarders():
    strat = _strategy(country="us")
    rotating = (await strat.get_next_proxy()).server
    sticky = (await strat.get_proxy_for_session("s", ttl=600)).server
    del strat
    gc.collect()
    assert _eventually(lambda: not _is_listening(rotating) and not _is_listening(sticky))


def _eventually(check, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.02)
    return check()


@pytest.mark.asyncio
async def test_collecting_a_strategy_inside_the_forwarder_lock_does_not_deadlock():
    strat = _strategy(country="us")
    rotating = (await strat.get_next_proxy()).server
    done = threading.Event()

    def collect_under_the_lock():
        nonlocal strat
        with forwarder._shared_lock:  # as if the collector ran inside acquire_local_proxy
            del strat
            gc.collect()
        done.set()

    worker = threading.Thread(target=collect_under_the_lock, daemon=True)
    worker.start()
    assert done.wait(5), "the finalizer blocked on the forwarder lock"
    assert _eventually(lambda: not _is_listening(rotating))


def test_an_unclosed_strategy_exits_quietly():
    script = """
import asyncio
from crawl4ai_proxyhat import ProxyHatRotationStrategy
strat = ProxyHatRotationStrategy("ph-1", "secret")
asyncio.run(strat.get_next_proxy())
asyncio.run(strat.get_proxy_for_session("s", ttl=600))
"""
    env = {k: v for k, v in os.environ.items() if k != "PROXYHAT_LOCAL_FORWARDER"}
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60, env=env)
    assert done.returncode == 0
    assert done.stderr == ""


@pytest.mark.asyncio
async def test_an_early_sweep_does_not_lose_the_timer(monkeypatch):
    monkeypatch.setattr(strategy_mod, "_RETIRED_GRACE", 1.0)
    strat = _strategy()
    cfg = await strat.get_proxy_for_session("job-1", ttl=600)
    pending = strat._wake_at
    proxy, _created, ttl = strat._sessions["job-1"]
    # The pin lapsed, the reaper's wake-up is still ahead, and a call sweeps first:
    strat._sessions["job-1"] = (proxy, time.monotonic() - ttl, ttl)
    strat._next_due = 0.0
    strat._wake_at = time.monotonic() + 0.3
    strategy_mod._reaper.schedule(strat._wake_at + 0.05, strat, strat._wake_gen)
    assert strat.get_active_sessions() == {}
    assert strat._wake_at < pending
    await asyncio.sleep(0.6)  # that wake-up finds nothing due yet
    assert _is_listening(cfg.server)  # the grace is still running
    await asyncio.sleep(1.2)  # and the grace's end is still timed, with no call
    assert not _is_listening(cfg.server)


class _FakeGateway:
    """Accepts one CONNECT, records it, answers 200 and echoes the tunnel."""

    def __init__(self):
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.request = b""
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        conn, _ = self.sock.accept()
        with conn:
            while b"\r\n\r\n" not in self.request:
                self.request += conn.recv(4096)
            conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            conn.sendall(conn.recv(4096))


@pytest.mark.asyncio
async def test_sticky_login_reaches_the_gateway(monkeypatch):
    gate = _FakeGateway()
    monkeypatch.setattr(strategy_mod, "_gateway_server", lambda protocol: f"http://127.0.0.1:{gate.port}")
    strat = _strategy(country="de")  # kept: a dropped strategy stops its forwarders
    cfg = await strat.get_proxy_for_session("s", ttl=1800)

    port = int(cfg.server.rsplit(":", 1)[1])
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n")
    assert (await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)).startswith(b"HTTP/1.1 200")
    writer.write(b"ping")
    assert await asyncio.wait_for(reader.readexactly(4), 5) == b"ping"
    writer.close()

    auth = next(line for line in gate.request.split(b"\r\n") if line.lower().startswith(b"proxy-authorization:"))
    user, _, password = base64.b64decode(auth.split()[-1]).decode().partition(":")
    assert user.startswith("ph-1-country-de-sid-") and user.endswith("-ttl-30m")
    assert password == "secret"


def test_default_ttl_session_expires_with_the_gateway_pin(monkeypatch):
    monkeypatch.setattr(strategy_mod, "_RETIRED_GRACE", 0.1)
    strat = _strategy(sticky_ttl="1s")
    # asyncio.run closes its loop at once: expiry must not depend on it
    cfg = asyncio.run(strat.get_proxy_for_session("job-1"))
    assert strat._sessions["job-1"][2] == 1
    assert _is_listening(cfg.server)
    time.sleep(1.6)
    assert not _is_listening(cfg.server)
    assert strat._sessions == {}


def test_duration_seconds():
    assert strategy_mod._duration_seconds("30m") == 1800
    assert strategy_mod._duration_seconds("1h30m") == 5400
    assert strategy_mod._duration_seconds("45s") == 45
    assert strategy_mod._duration_seconds("0m") is None
    assert strategy_mod._duration_seconds("soon") is None


def test_release_proxy_config_stops_a_standalone_forwarder(monkeypatch):
    sticky = proxyhat_proxy_config(username="ph-1", password="secret", sticky=True)
    rotating = proxyhat_proxy_config(username="ph-1", password="secret", country="us")
    shared = proxyhat_proxy_config(username="ph-1", password="secret", country="us")
    assert shared.server == rotating.server

    release_proxy_config(sticky)
    assert not _is_listening(sticky.server)
    release_proxy_config(rotating)
    assert _is_listening(shared.server)  # one reference left
    release_proxy_config(shared)
    assert not _is_listening(shared.server)

    monkeypatch.setenv("PROXYHAT_LOCAL_FORWARDER", "0")
    release_proxy_config(proxyhat_proxy_config(username="ph-1", password="secret"))  # gateway config: no-op


@pytest.mark.asyncio
async def test_release_after_expiry_stops_the_retired_forwarder():
    strat = _strategy()
    old = await strat.get_proxy_for_session("s", ttl=60)
    proxy, _created, ttl = strat._sessions["s"]
    strat._sessions["s"] = (proxy, -1e12, ttl)  # lapse it
    strat._next_due = 0.0  # its deadline has come
    strat._expire()  # what the reaper does: retire, keep listening for the grace
    assert _is_listening(old.server)

    await strat.release_session("s")
    assert not _is_listening(old.server)


@pytest.mark.asyncio
async def test_one_pending_wake_up_per_strategy():
    strat = _strategy()
    for i in range(20):
        sid = f"s{i}"
        await strat.get_proxy_for_session(sid, ttl=3600)
        await strat.release_session(sid)
    pending = [entry for entry in strategy_mod._reaper._heap if entry[2]() is strat]
    assert len(pending) == 1


def test_session_ttl_alias_expires_with_the_default_pin():
    strat = _strategy(sticky_ttl="true")
    asyncio.run(strat.get_proxy_for_session("s"))
    assert strat._sessions["s"][2] == 1800
    assert strat._wake_at is not None


@pytest.mark.asyncio
async def test_a_longer_ttl_later_does_not_extend_a_lapsed_pin():
    strat = _strategy()
    first = await strat.get_proxy_for_session("s", ttl=60)
    proxy, _created, ttl = strat._sessions["s"]
    strat._sessions["s"] = (proxy, time.monotonic() - 120, ttl)  # 2 min old, pinned for 1
    second = await strat.get_proxy_for_session("s", ttl=3600)
    assert second.server != first.server


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
@pytest.mark.asyncio
async def test_a_forked_child_starts_its_own_forwarders():
    strat = _strategy(country="us")
    parent = (await strat.get_next_proxy()).server
    read_fd, write_fd = os.pipe()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)  # fork with threads running
        pid = os.fork()
    if pid == 0:  # child
        try:
            child = asyncio.run(strat.get_next_proxy()).server
            ok = child != parent and _is_listening(child) and _refs_of(child) == 1
            os.write(write_fd, b"ok" if ok else f"bad {child} {parent}".encode())
        finally:
            os._exit(0)
    os.close(write_fd)
    os.waitpid(pid, 0)
    with os.fdopen(read_fd, "rb") as pipe:
        assert pipe.read() == b"ok"
    assert _is_listening(parent)


@pytest.mark.asyncio
async def test_a_non_positive_ttl_session_is_already_lapsed(monkeypatch):
    monkeypatch.setenv("PROXYHAT_LOCAL_FORWARDER", "0")
    strat = _strategy()
    first = await strat.get_proxy_for_session("s", ttl=0)
    assert strat.get_session_proxy("s") is None
    assert strat.get_active_sessions() == {}
    second = await strat.get_proxy_for_session("s")
    assert second.username != first.username  # a fresh pin, as in 0.2


@pytest.mark.asyncio
async def test_allocating_sessions_does_not_sweep_before_a_deadline(monkeypatch):
    monkeypatch.setenv("PROXYHAT_LOCAL_FORWARDER", "0")
    strat = _strategy()
    scans = []

    class _Counting(dict):
        def items(self):
            scans.append(1)
            return super().items()

    strat._sessions = _Counting()
    for i in range(50):
        await strat.get_proxy_for_session(f"s{i}", ttl=60)
    await strat.get_next_proxy()
    assert scans == []
    assert strat._next_due - time.monotonic() == pytest.approx(60, abs=5)
