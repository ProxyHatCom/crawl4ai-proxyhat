"""Sub-user auto-pick rules and the city-needs-region guard. Offline."""

from types import SimpleNamespace

import pytest

from crawl4ai_proxyhat import _resolve


def _user(**kw):
    base = dict(
        uuid="u",
        name=None,
        proxy_username="ph-1",
        proxy_password="pw",
        traffic_limit=0,
        used_traffic=0,
        suspended_at=None,
        lifecycle_status="active",
        is_traffic_limited=False,
        provisioning=False,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _pick(monkeypatch, users):
    fake = SimpleNamespace(sub_users=SimpleNamespace(list=lambda: users))
    monkeypatch.setattr(_resolve, "ProxyHat", lambda **kw: fake)
    return _resolve.resolve_credentials(api_key="ph_key")[0]


def test_skips_non_active_and_provisioning(monkeypatch):
    users = [
        _user(proxy_username="prov", provisioning=True),
        _user(proxy_username="deleting", lifecycle_status="deleting"),
        _user(proxy_username="ok"),
    ]
    assert _pick(monkeypatch, users) == "ok"


def test_unlimited_when_not_traffic_limited(monkeypatch):
    # traffic_limit 0 without is_traffic_limited is unlimited; used traffic is irrelevant.
    assert _pick(monkeypatch, [_user(proxy_username="free", used_traffic=10**12)]) == "free"


def test_limited_with_zero_limit_has_no_traffic(monkeypatch):
    users = [_user(proxy_username="none", is_traffic_limited=True, traffic_limit=0), _user(proxy_username="ok")]
    assert _pick(monkeypatch, users) == "ok"


def test_limited_spent_is_skipped_and_remaining_is_used(monkeypatch):
    users = [
        _user(proxy_username="spent", is_traffic_limited=True, traffic_limit=100, used_traffic=100),
        _user(proxy_username="left", is_traffic_limited=True, traffic_limit=100, used_traffic=1),
    ]
    assert _pick(monkeypatch, users) == "left"


def test_missing_lifecycle_status_counts_as_active():
    assert _resolve._is_usable(SimpleNamespace(suspended_at=None, traffic_limit=0, used_traffic=0))


def test_city_without_region_is_rejected():
    with pytest.raises(ValueError, match="region"):
        _resolve.require_region_for_city(None, "los_angeles")
    _resolve.require_region_for_city("california", "los_angeles")
    _resolve.require_region_for_city("california", None)
    _resolve.require_region_for_city(None, None)
