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
import time
import weakref

from proxyhat import (
    PROXYHAT_GATEWAY,
    PROXYHAT_PORT_HTTP,
    PROXYHAT_PORT_SOCKS5,
    build_proxy_username,
)
from proxyhat.connection import ProxyProtocol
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
    runs until the process exits; calls with the same targeting share one.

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
        # forwarders of expired sessions, kept a while for crawls still on them
        self._retired: list[tuple[str, float]] = []
        self._lock: asyncio.Lock | None = None
        # Drops every forwarder reference this strategy holds, once: on close()
        # or when the strategy is garbage-collected without one.
        self._finalizer = self._new_finalizer()

    def _new_finalizer(self) -> weakref.finalize:
        return weakref.finalize(self, _release_all, self._rotating, self._local, self._retired)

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
        self._sessions.clear()
        self._finalizer()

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
        gateway = _build_proxy_config(
            self._username, self._password, protocol=self._protocol, targeting=self._targeting
        )
        self._expire()
        if not local_forwarder_enabled():
            return gateway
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
        async with self._session_lock():
            existing = self._sessions.get(session_id)
            if existing is not None:
                proxy, created_at, session_ttl = existing
                effective_ttl = ttl if ttl is not None else session_ttl
                if effective_ttl is None or (time.time() - created_at) < effective_ttl:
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
            self._sessions[session_id] = (proxy, time.time(), ttl)
            if local is not None:
                self._track()
                self._local[session_id] = local
                if ttl is not None:
                    self._schedule(ttl)
            return proxy

    async def release_session(self, session_id: str) -> None:
        """Drop a sticky session so its IP is no longer pinned, and stop its forwarder."""
        async with self._session_lock():
            self._drop(session_id)

    def _drop(self, session_id: str, *, grace: bool = False) -> None:
        self._sessions.pop(session_id, None)
        local = self._local.pop(session_id, None)
        if local is None:
            return
        if grace:
            # The session lapsed, nobody released it: a page may still be loading
            # through it, and closing the forwarder would cut it off.
            self._retired.append((local, time.time()))
            self._schedule(_RETIRED_GRACE)
        else:
            release_local_proxy(local)

    def _expire(self) -> None:
        """Retire forwarders of lapsed sessions and release retired ones past the grace.

        Runs on every call into the strategy and from a timer, so listeners of
        sessions nobody asks for again do not pile up.
        """
        now = time.time()
        for session_id, (_, created_at, session_ttl) in list(self._sessions.items()):
            if session_ttl is not None and (now - created_at) >= session_ttl:
                self._drop(session_id, grace=True)
        cutoff = time.time() - _RETIRED_GRACE
        while self._retired and self._retired[0][1] <= cutoff:
            release_local_proxy(self._retired.pop(0)[0])

    def _schedule(self, delay: float) -> None:
        # Wake up after ``delay`` even if the crawler never calls again. The
        # timer holds only a weak reference, so it never keeps the strategy alive.
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        ref = weakref.ref(self)

        def fire() -> None:
            strategy = ref()
            if strategy is not None:
                strategy._expire()

        loop.call_later(delay + 0.05, fire)

    def get_session_proxy(self, session_id: str) -> ProxyConfig | None:
        """Return the pinned proxy for an existing, unexpired session, else None."""
        existing = self._sessions.get(session_id)
        if existing is None:
            return None
        proxy, created_at, session_ttl = existing
        if session_ttl is not None and (time.time() - created_at) >= session_ttl:
            return None
        return proxy

    def get_active_sessions(self) -> dict[str, ProxyConfig]:
        """Map every unexpired sticky session id to its pinned proxy."""
        self._expire()
        now = time.time()
        active: dict[str, ProxyConfig] = {}
        for session_id, (proxy, created_at, session_ttl) in self._sessions.items():
            if session_ttl is None or (now - created_at) < session_ttl:
                active[session_id] = proxy
        return active


def _release_all(rotating: list[str], local: dict[str, str], retired: list[tuple[str, float]]) -> None:
    # Module-level, so the finalizer holds no reference to the strategy itself.
    for server in rotating:
        release_local_proxy(server)
    rotating.clear()
    for server in local.values():
        release_local_proxy(server)
    local.clear()
    for server, _ in retired:
        release_local_proxy(server)
    retired.clear()


__all__ = ["ProxyHatRotationStrategy", "proxyhat_proxy_config"]
