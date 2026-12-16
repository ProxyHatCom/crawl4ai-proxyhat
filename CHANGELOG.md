# Changelog

All notable changes to this project are documented here. Format: [Keep a Changelog](https://keepachangelog.com/).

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

