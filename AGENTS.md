# AGENTS.md - crawl4ai-proxyhat

Crawl4AI proxy strategy (`ProxyHatRotationStrategy`) that gives each crawl a ProxyHat residential proxy.

- Package: `crawl4ai-proxyhat` (import `crawl4ai_proxyhat`), Python, source in `src/crawl4ai_proxyhat/`.
- Gateway: `gate.proxyhat.com` - HTTP proxy on port 8080, SOCKS5 on 1080 (use `socks5h://` where your client supports it so DNS resolves at the gateway; Chromium-based tools (selenium, nodriver, browser-use, crawl4ai, scrapegraphai) need `http://`).
- Session default: rotating; sticky only via `proxy_session_id`.

## Config
Env vars (options win over env): `PROXYHAT_API_KEY` (auto-picks an active sub-user), or `PROXYHAT_USERNAME` + `PROXYHAT_PASSWORD`; `PROXYHAT_SUBUSER` picks a specific sub-user.
Username grammar: `<user>-country-<cc>[-region-<r>][-city-<c>][-sid-<hex>-ttl-<dur>]`.

## Traps
- Traffic is counted in decimal bytes (1 GB = 10^9 bytes), not 1024^3.
- `city` only works together with `region` (e.g. `region="california", city="los_angeles"`); this package raises `ValueError` otherwise.
- One sticky `sid` per worker/parallel client: a single sid saturates at about 4-5 parallel tunnels. Use rotating mode (no sid) for bulk work.
- Sub-user auto-pick uses only `lifecycle_status == "active"`; `traffic_limit == 0` on a limited sub-user means no traffic, not unlimited.
- The configs point at a local forwarder on `127.0.0.1` (no password; it adds the gateway login), because Playwright's own proxy auth hangs Google/YouTube. A browser that cannot reach this machine's 127.0.0.1 needs `PROXYHAT_LOCAL_FORWARDER=0`.
- Never print or commit API keys or proxy passwords.

## Develop
```bash
pip install -e ".[dev]"
ruff check src/ tests/ && ruff format --check src/ tests/
pytest -q
```
Do not tag or publish from a feature branch; releases go through the tag-triggered CI workflow.

Docs: <https://docs.proxyhat.com/connecting>
- Sub-user auto-pick skips suspended and non-`active` sub-users and respects `is_traffic_limited`. Skipping `provisioning` sub-users needs `proxyhat>=0.3` (0.2.x SDKs drop that field); with 0.2.x a just-created sub-user can 401 for a short while.
