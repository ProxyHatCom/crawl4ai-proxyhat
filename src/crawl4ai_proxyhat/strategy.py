"""ProxyHat rotation strategy and helpers for Crawl4AI.

Crawl4AI resolves a proxy per request from a ``CrawlerRunConfig``:

* with no ``proxy_session_id`` it calls ``get_next_proxy()`` — we return a
  gateway config with **no** sticky token, so ProxyHat hands out a fresh
  residential IP on every new browser context;
* with a ``proxy_session_id`` it calls ``get_proxy_for_session(session_id, ttl)``
  — we mint one sticky ProxyHat session (a ``-sid-…-ttl-…`` username) the first
  time and cache it, so every request on that session exits from the same
  pinned IP until it is released or the TTL lapses.

A single ProxyHat gateway fronts the whole residential pool, so there is no
list of proxies to round-robin over; rotation and pinning are both expressed in
the gateway username's targeting grammar (built by the official ``proxyhat``
SDK).

The browser gets a local forwarder (``http://127.0.0.1:<port>``, no password)
that adds the gateway login on the way out. Chromium hangs Google and YouTube
navigations when the browser answers the proxy's auth challenge itself
(microsoft/playwright#40194); with no challenge to answer, it does not.
``PROXYHAT_LOCAL_FORWARDER=0`` hands the gateway and its login to the browser
directly, for a browser that cannot reach this machine's 127.0.0.1.
"""

from __future__ import annotations

import asyncio
import collections
import heapq
import itertools
import math
import os
import re
import threading
import time
import weakref

from proxyhat import (
    PROXYHAT_GATEWAY,
    PROXYHAT_PORT_HTTP,
    PROXYHAT_PORT_SOCKS5,
    build_proxy_username,
)
from proxyhat.connection import DEFAULT_STICKY_TTL, ProxyProtocol
from proxyhat.forwarder import acquire_local_proxy, local_forwarder_enabled, release_local_proxy

from crawl4ai_proxyhat._compat import ProxyConfig, ProxyRotationStrategy
from crawl4ai_proxyhat._resolve import require_region_for_city, resolve_credentials


def _ttl_token(ttl: int | None) -> str | None:
    """Turn Crawl4AI's integer-seconds session TTL into a ProxyHat duration.

    ``1800 -> "30m"``, ``3600 -> "1h"``, ``45 -> "45s"``. ``None`` means "let the
    caller's default apply".
    """
    if ttl is None:
        return None
    if ttl <= 0:
        return None
    if ttl % 3600 == 0:
        return f"{ttl // 3600}h"
    if ttl % 60 == 0:
        return f"{ttl // 60}m"
    return f"{ttl}s"


#: Seconds an expired session's forwarder stays up for crawls still using it.
_RETIRED_GRACE = 300.0

_DURATION = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$")


def _duration_seconds(duration: str) -> int | None:
    """``"30m" -> 1800``, ``"1h30m" -> 5400``; None for anything else."""
    match = _DURATION.fullmatch(duration.strip().lower())
    if match is None:
        return None
    hours, minutes, seconds = (int(part or 0) for part in match.groups())
    total = hours * 3600 + minutes * 60 + seconds
    return total or None


class _Reaper:
    """One daemon thread that runs strategies' expiry at their deadlines.

    Lives outside any asyncio loop, like the forwarders it stops, so a loop
    that closes (``asyncio.run`` returning) does not drop the cleanup. It holds
    strategies only weakly.
    """

    def __init__(self) -> None:
        self._reset()

    def _reset(self) -> None:
        self._cond = threading.Condition()
        self._heap: list[tuple[float, int, weakref.ref, int]] = []
        self._seq = itertools.count()
        self._thread: threading.Thread | None = None
        # Work handed over from places that must not take the SDK's lock
        # themselves (a garbage-collector finalizer can run inside it).
        self._deferred: collections.deque = collections.deque()

    def schedule(self, deadline: float, strategy: ProxyHatRotationStrategy, generation: int) -> None:
        with self._cond:
            heapq.heappush(self._heap, (deadline, next(self._seq), weakref.ref(strategy), generation))
            self._start()
            self._cond.notify()

    def defer(self, func, *args) -> None:
        """Run ``func(*args)`` on the reaper thread, soon."""
        self._deferred.append((func, args))
        with self._cond:  # reentrant: safe from a finalizer on a thread holding it
            try:
                self._start()
            except RuntimeError:  # no new threads at interpreter shutdown
                return
            self._cond.notify()

    def _start(self) -> None:
        if self._thread is None or not self._thread.is_alive():  # also after a fork
            self._thread = threading.Thread(target=self._run, name="crawl4ai-proxyhat-reaper", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._deferred and (not self._heap or self._heap[0][0] > time.monotonic()):
                    self._cond.wait(self._heap[0][0] - time.monotonic() if self._heap else None)
                job = self._deferred.popleft() if self._deferred else None
                if job is None:
                    _, _, ref, generation = heapq.heappop(self._heap)
            if job is not None:
                try:
                    job[0](*job[1])
                except Exception:  # noqa: BLE001 - the reaper must outlive one bad job
                    pass
                del job
                continue
            strategy = ref()
            if strategy is not None:
                try:
                    strategy._wake(generation)
                except Exception:  # noqa: BLE001 - the reaper must outlive one bad sweep
                    pass
            del strategy


_reaper = _Reaper()
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reaper._reset)


def _gateway_server(protocol: ProxyProtocol) -> str:
    port = PROXYHAT_PORT_SOCKS5 if protocol == "socks5" else PROXYHAT_PORT_HTTP
    return f"{protocol}://{PROXYHAT_GATEWAY}:{port}"


def _build_proxy_config(
    username: str,
    password: str,
    *,
    protocol: ProxyProtocol,
    targeting: dict,
    sticky: bool | str | None = None,
) -> ProxyConfig:
    """Build a Crawl4AI ``ProxyConfig`` with the gateway login in it.

    Targeting and stickiness live in the gateway *username*; the sub-user
    password and gateway host/port are constant. :func:`_for_browser` turns it
    into the config handed to Crawl4AI.
    """
    require_region_for_city(targeting.get("region"), targeting.get("city"))
    user = build_proxy_username(
        username,
        country=targeting.get("country"),
        region=targeting.get("region"),
        city=targeting.get("city"),
        filter=targeting.get("filter"),
        sticky=sticky,
    )
    return ProxyConfig(server=_gateway_server(protocol), username=user, password=password)


def _for_browser(gateway: ProxyConfig) -> tuple[ProxyConfig, str | None]:
    """Return the config to give Crawl4AI and the local forwarder it holds, if any.

    The forwarder is shared by every config with the same gateway login and
    counts references; hand the returned server to ``release_local_proxy``
    once nothing uses it.
    """
    if not local_forwarder_enabled():
        return gateway, None
    local = acquire_local_proxy(gateway.server, gateway.username, gateway.password)
    return ProxyConfig(server=local), local


def proxyhat_proxy_config(
    *,
    api_key: str | None = None,
    username: str | None = None,
    password: str | None = None,
    sub_user: str | None = None,
    base_url: str | None = None,
    protocol: ProxyProtocol = "http",
    country: str | None = None,
    region: str | None = None,
    city: str | None = None,
    filter: str | None = None,
    sticky: bool | str | None = None,
) -> ProxyConfig:
    """Return a single ProxyHat ``ProxyConfig`` for Crawl4AI.

    Resolves credentials (see :func:`resolve_credentials`) then builds one
    gateway config. Pass it straight to ``BrowserConfig(proxy_config=...)`` or
    ``CrawlerRunConfig(proxy_config=...)``. Rotating by default; set
    ``sticky=True`` (or a TTL string like ``"30m"``) to pin one residential IP.

    The config points at a local forwarder (see the module docstring), which
    runs until the process exits or :func:`release_proxy_config` is called;
    calls with the same targeting share one. Every sticky call starts its own,
    so release sticky configs you are done with in a long-running process.

    ```python
    from crawl4ai import AsyncWebCrawler, BrowserConfig, CrawlerRunConfig
    from crawl4ai_proxyhat import proxyhat_proxy_config

    proxy = proxyhat_proxy_config(api_key="ph_...", country="us")
    browser = BrowserConfig(proxy_config=proxy)
    async with AsyncWebCrawler(config=browser) as crawler:
        result = await crawler.arun("https://example.com", config=CrawlerRunConfig())
    ```
    """
    resolved_user, resolved_pass = resolve_credentials(
        api_key=api_key, username=username, password=password, sub_user=sub_user, base_url=base_url
    )
    targeting = {"country": country, "region": region, "city": city, "filter": filter}
    gateway = _build_proxy_config(resolved_user, resolved_pass, protocol=protocol, targeting=targeting, sticky=sticky)
    return _for_browser(gateway)[0]


def release_proxy_config(config: ProxyConfig) -> None:
    """Stop the local forwarder behind a :func:`proxyhat_proxy_config` result.

    Call it once per config, after the browser using it is closed. A forwarder
    shared by several configs (same targeting) stops when the last is released.
    Configs that hold the gateway itself (forwarder off) are ignored.
    """
    release_local_proxy(config.server)


class ProxyHatRotationStrategy(ProxyRotationStrategy):
    """A Crawl4AI ``ProxyRotationStrategy`` backed by the ProxyHat gateway.

    Rotating by default: every ``get_next_proxy()`` yields a gateway config with
    no sticky token, so a fresh residential IP is used per browser context. When
    Crawl4AI runs with a ``proxy_session_id``, ``get_proxy_for_session()`` pins
    one ProxyHat sticky session (same exit IP) for that id.

    Construct with explicit gateway credentials, or use
    :meth:`from_credentials` to resolve them from an API key / environment.

    ```python
    from crawl4ai import CrawlerRunConfig
    from crawl4ai_proxyhat import ProxyHatRotationStrategy

    strategy = ProxyHatRotationStrategy.from_credentials(api_key="ph_...", country="us")
    run_config = CrawlerRunConfig(proxy_rotation_strategy=strategy)          # rotating
    sticky_config = CrawlerRunConfig(                                        # pinned IP
        proxy_rotation_strategy=strategy,
        proxy_session_id="user-42",
        proxy_session_ttl=1800,
    )
    ```
    """

    def __init__(
        self,
        username: str,
        password: str,
        *,
        protocol: ProxyProtocol = "http",
        country: str | None = None,
        region: str | None = None,
        city: str | None = None,
        filter: str | None = None,
        sticky_ttl: str = "30m",
    ) -> None:
        require_region_for_city(region, city)
        self._username = username
        self._password = password
        self._protocol: ProxyProtocol = protocol
        self._targeting = {"country": country, "region": region, "city": city, "filter": filter}
        self._sticky_ttl = sticky_ttl
        # session_id -> (proxy, created_at_epoch, ttl_seconds | None)
        self._sessions: dict[str, tuple[ProxyConfig, float, int | None]] = {}
        # session_id -> the local forwarder its proxy points at
        self._local: dict[str, str] = {}
        # the rotating login's local forwarder, taken on first use and kept
        # (a list of at most one, so the finalizer below sees it change)
        self._rotating: list[str] = []
        # (session_id, forwarder, retired_at) of expired sessions, kept a while
        # for crawls still on them
        self._retired: list[tuple[str, str, float]] = []
        # the one reaper wake-up this strategy waits for: (deadline, generation)
        self._wake_at: float | None = None
        # Earliest moment any session lapses or a retired forwarder's grace ends:
        # until then a sweep has nothing to do and is skipped.
        self._next_due = math.inf
        # The same, counting only what holds a forwarder: the timer's next target.
        self._next_wake = math.inf
        self._wake_gen = 0
        self._lock: asyncio.Lock | None = None
        # Guards the bookkeeping above against the reaper thread.
        self._state = threading.RLock()
        # Forwarders belong to the process that started them: a forked child
        # starts with none (the SDK closes inherited listeners).
        self._pid = os.getpid()
        # Drops every forwarder reference this strategy holds, once: on close()
        # or when the strategy is garbage-collected without one.
        self._finalizer = self._new_finalizer()

    def _new_finalizer(self) -> weakref.finalize:
        # The collector may run this inside the SDK's (non-reentrant) forwarder
        # lock, so the release itself is left to the reaper thread.
        finalizer = weakref.finalize(self, _reaper.defer, _release_all, self._rotating, self._local, self._retired)
        # At interpreter exit the forwarders go down with the process anyway.
        finalizer.atexit = False
        return finalizer

    def _after_fork(self) -> None:
        if self._pid == os.getpid():
            return
        # The parent's forwarders are not ours: forget them without releasing.
        self._finalizer.detach()
        self._pid = os.getpid()
        self._state = threading.RLock()
        self._lock = None
        self._sessions = {}
        self._local = {}
        self._rotating = []
        self._retired = []
        self._wake_at = None
        self._next_due = math.inf
        self._next_wake = math.inf
        self._finalizer = self._new_finalizer()

    def _track(self) -> None:
        # A strategy reused after close() owns new references again.
        if not self._finalizer.alive:
            self._finalizer = self._new_finalizer()

    def close(self) -> None:
        """Stop the local forwarders this strategy started (idempotent).

        Call it when you are done with the strategy; a strategy that is simply
        dropped is cleaned up when it is garbage-collected. Forwarders shared
        with other strategies for the same login stay up until those let go.
        """
        self._after_fork()
        with self._state:
            self._sessions.clear()
            # Released here and now, not on the reaper; the finalizer is spent.
            self._finalizer.detach()
            _release_all(self._rotating, self._local, self._retired)

    async def aclose(self) -> None:
        """Async alias of :meth:`close`."""
        self.close()

    @classmethod
    def from_credentials(
        cls,
        *,
        api_key: str | None = None,
        username: str | None = None,
        password: str | None = None,
        sub_user: str | None = None,
        base_url: str | None = None,
        protocol: ProxyProtocol = "http",
        country: str | None = None,
        region: str | None = None,
        city: str | None = None,
        filter: str | None = None,
        sticky_ttl: str = "30m",
    ) -> ProxyHatRotationStrategy:
        """Resolve credentials (API key or env) and build a strategy."""
        resolved_user, resolved_pass = resolve_credentials(
            api_key=api_key, username=username, password=password, sub_user=sub_user, base_url=base_url
        )
        return cls(
            resolved_user,
            resolved_pass,
            protocol=protocol,
            country=country,
            region=region,
            city=city,
            filter=filter,
            sticky_ttl=sticky_ttl,
        )

    def _session_lock(self) -> asyncio.Lock:
        # Created lazily so construction never needs a running event loop.
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    # --- ProxyRotationStrategy interface -------------------------------------

    async def get_next_proxy(self) -> ProxyConfig | None:
        """Rotating: a fresh residential IP for the next browser context."""
        self._after_fork()
        gateway = _build_proxy_config(
            self._username, self._password, protocol=self._protocol, targeting=self._targeting
        )
        self._expire()
        if not local_forwarder_enabled():
            return gateway
        with self._state:
            if not self._rotating:
                # One forwarder for the strategy's lifetime: the login never changes,
                # and the gateway picks a new exit IP for every connection through it.
                self._track()
                self._rotating.append(_for_browser(gateway)[1])
            return ProxyConfig(server=self._rotating[0])

    def add_proxies(self, proxies) -> None:
        """No-op: a single ProxyHat gateway fronts the whole pool, so there is
        no external proxy list to extend. Present for interface compatibility."""

    async def get_proxy_for_session(self, session_id: str, ttl: int | None = None) -> ProxyConfig | None:
        """Sticky: pin one ProxyHat exit IP for ``session_id``.

        The first call mints a sticky session (``-sid-…-ttl-…`` username) and
        caches it; later calls reuse the same IP until the TTL lapses or the
        session is released.
        """
        self._after_fork()
        async with self._session_lock():
            with self._state:
                existing = self._sessions.get(session_id)
                if existing is not None:
                    proxy, created_at, session_ttl = existing
                    age = time.monotonic() - created_at
                    # The gateway pin ends at its own TTL; a caller's ttl can only shorten it.
                    if all(limit is None or age < limit for limit in (ttl, session_ttl)):
                        return proxy
                    self._drop(session_id, grace=True)
                self._expire()

                token = _ttl_token(ttl) or self._sticky_ttl
                proxy, local = _for_browser(
                    _build_proxy_config(
                        self._username,
                        self._password,
                        protocol=self._protocol,
                        targeting=self._targeting,
                        sticky=token,
                    )
                )
                # Expire locally when the gateway does: the TTL in the login. An
                # explicit ttl <= 0 still means "already lapsed", as in 0.2.
                if ttl is not None and ttl <= 0:
                    lifetime = ttl
                else:
                    lifetime = _duration_seconds(token) or _duration_seconds(DEFAULT_STICKY_TTL)
                created_at = time.monotonic()
                self._sessions[session_id] = (proxy, created_at, lifetime)
                self._next_due = min(self._next_due, created_at + lifetime)
                if local is not None:
                    self._track()
                    self._local[session_id] = local
                    self._next_wake = min(self._next_wake, created_at + lifetime)
                    self._schedule(created_at + lifetime)
                return proxy

    async def release_session(self, session_id: str) -> None:
        """Drop a sticky session so its IP is no longer pinned, and stop its forwarder."""
        self._after_fork()
        async with self._session_lock():
            with self._state:
                self._drop(session_id)

    def _drop(self, session_id: str, *, grace: bool = False) -> None:
        with self._state:
            self._sessions.pop(session_id, None)
            local = self._local.pop(session_id, None)
            if not grace:
                # An explicit release also ends the grace of the id's lapsed forwarders.
                kept = [entry for entry in self._retired if entry[0] != session_id]
                for _, server, _ in (entry for entry in self._retired if entry[0] == session_id):
                    release_local_proxy(server)
                self._retired[:] = kept
            if local is None:
                return
            if grace:
                # The session lapsed, nobody released it: a page may still be loading
                # through it, and closing the forwarder would cut it off.
                retired_at = time.monotonic()
                self._retired.append((session_id, local, retired_at))
                self._next_due = min(self._next_due, retired_at + _RETIRED_GRACE)
                self._next_wake = min(self._next_wake, retired_at + _RETIRED_GRACE)
                self._schedule(retired_at + _RETIRED_GRACE)
            else:
                release_local_proxy(local)

    def _expire(self) -> None:
        """Retire forwarders of lapsed sessions and release retired ones past the grace.

        Runs on every call into the strategy and from a timer, so listeners of
        sessions nobody asks for again do not pile up. Until the earliest deadline
        it returns at once, so allocating sessions stays O(1).
        """
        with self._state:
            now = time.monotonic()
            if now < self._next_due:
                return
            next_due = wake = math.inf
            for session_id, (_, created_at, session_ttl) in list(self._sessions.items()):
                if session_ttl is None:
                    continue
                deadline = created_at + session_ttl
                if now >= deadline:
                    self._drop(session_id, grace=True)
                    continue
                next_due = min(next_due, deadline)
                if session_id in self._local:
                    wake = min(wake, deadline)
            cutoff = time.monotonic() - _RETIRED_GRACE  # after retiring: a zero grace ends now
            while self._retired and self._retired[0][2] <= cutoff:
                release_local_proxy(self._retired.pop(0)[1])
            if self._retired:
                grace_end = self._retired[0][2] + _RETIRED_GRACE
                next_due = min(next_due, grace_end)
                wake = min(wake, grace_end)
            self._next_due = next_due
            self._next_wake = wake
            self._schedule(wake)

    def _schedule(self, deadline: float) -> None:
        """Make sure the reaper wakes this strategy by ``deadline``.

        At most one wake-up is live per strategy: a later one is left to the
        pending wake, whose sweep re-arms; an earlier one supersedes it.
        """
        if deadline == math.inf:
            return
        with self._state:
            if self._wake_at is not None and self._wake_at <= deadline:
                return
            self._wake_at = deadline
            self._wake_gen += 1
            _reaper.schedule(deadline + 0.05, self, self._wake_gen)

    def _wake(self, generation: int) -> None:
        with self._state:
            if generation != self._wake_gen:
                return  # superseded by an earlier wake-up
            self._wake_at = None
            self._expire()
            # A call into the strategy may have swept already and left its next
            # deadline to this (then pending) wake-up: arm it.
            self._schedule(self._next_wake)

    def get_session_proxy(self, session_id: str) -> ProxyConfig | None:
        """Return the pinned proxy for an existing, unexpired session, else None."""
        self._after_fork()
        existing = self._sessions.get(session_id)
        if existing is None:
            return None
        proxy, created_at, session_ttl = existing
        if session_ttl is not None and (time.monotonic() - created_at) >= session_ttl:
            return None
        return proxy

    def get_active_sessions(self) -> dict[str, ProxyConfig]:
        """Map every unexpired sticky session id to its pinned proxy."""
        self._after_fork()
        self._expire()
        now = time.monotonic()
        active: dict[str, ProxyConfig] = {}
        with self._state:
            sessions = list(self._sessions.items())
        for session_id, (proxy, created_at, session_ttl) in sessions:
            if session_ttl is None or (now - created_at) < session_ttl:
                active[session_id] = proxy
        return active


def _release_all(rotating: list[str], local: dict[str, str], retired: list[tuple[str, str, float]]) -> None:
    # Module-level, so the finalizer holds no reference to the strategy itself.
    for server in rotating:
        release_local_proxy(server)
    rotating.clear()
    for server in local.values():
        release_local_proxy(server)
    local.clear()
    for _, server, _ in retired:
        release_local_proxy(server)
    retired.clear()


__all__ = ["ProxyHatRotationStrategy", "proxyhat_proxy_config", "release_proxy_config"]
