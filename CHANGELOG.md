# Changelog

All notable changes to this project are documented here. Format: [Keep a Changelog](https://keepachangelog.com/).

## [0.3.0] - 2026-12-19

### Fixed
- Google and YouTube no longer hang: the `ProxyConfig`s point at a local forwarder (`http://127.0.0.1:<port>`, no password) that adds the gateway login, instead of handing the login to Playwright, which stalls those navigations (microsoft/playwright#40194). Checked through the real gateway with Crawl4AI 0.9.6: Google and YouTube open in 2-5 s, where 0.2 timed out after 30 s.

### Changed
- Requires `proxyhat>=0.5,<0.6` (the forwarder).
- **Breaking for remote browsers:** a browser in another container or on another host cannot reach `127.0.0.1`; set `PROXYHAT_LOCAL_FORWARDER=0` to get the 0.2 behaviour (gateway and login in the config).
- `release_session()` also stops the session's forwarder; an expired session's forwarder stays up 5 more minutes, then stops on a timer (a background thread, so it also runs after `asyncio.run()` returns). A session with no TTL of its own now expires locally with `sticky_ttl`, as the gateway pin does. A strategy carried into a forked worker starts its own forwarders there.

### Added
- `ProxyHatRotationStrategy.close()` / `aclose()` stop the strategy's forwarders; a dropped strategy releases them when garbage-collected.
- `release_proxy_config(config)` stops the forwarder behind a `proxyhat_proxy_config()` result.

## [0.2.0] - 2026-12-16

- Requires `proxyhat>=0.3.0,<0.4`. The SDK now returns `socks5h://` for SOCKS5, so hostnames resolve at the gateway; auto-pick also skips `provisioning` sub-users.
- Requires Python 3.10+ (the `proxyhat` SDK 0.3 dropped 3.9).
### Fixed
- Sub-user auto-pick now only considers `lifecycle_status == "active"` sub-users, skips `provisioning` ones, and treats a traffic cap as binding only when `is_traffic_limited` is set (`traffic_limit == 0` on a limited sub-user means no traffic, never unlimited).
- `city` without `region` now raises a clear `ValueError` instead of building a username the gateway cannot resolve.

### Changed
- README: valid region/city example (`california` / `los_angeles`), a "Parallel use" note (one `sid` per worker; one sid saturates at ~4-5 parallel tunnels), 195+ countries, deep link to the gateway docs; added `AGENTS.md`.
- Upper bounds on upstream dependency ranges at the next major (verified against the latest upstream release in CI).
- compat.yml: keepalive step re-enables the workflow on every run so GitHub's 60-day inactivity auto-disable cannot silence the watchdog.

