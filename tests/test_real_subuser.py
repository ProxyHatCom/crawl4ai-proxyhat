"""Sub-user filters against the real SDK ``SubUser`` (not a SimpleNamespace)."""

import pytest

pytest.importorskip("proxyhat")
from proxyhat.types.sub_user import SubUser  # noqa: E402

from crawl4ai_proxyhat._resolve import _is_usable  # noqa: E402


def _real(**kw):
    data = {
        "uuid": "u",
        "proxy_username": "ph-1",
        "proxy_password": "pw",
        "lifecycle_status": "active",
        "is_traffic_limited": False,
        "traffic_limit": 0,
        "used_traffic": 0,
    }
    data.update(kw)
    return SubUser.from_dict(data)


def test_active_unlimited_is_usable():
    assert _is_usable(_real())


def test_non_active_lifecycle_rejected():
    assert not _is_usable(_real(lifecycle_status="pending"))


def test_suspended_rejected():
    assert not _is_usable(_real(suspended_at="2026-01-01T00:00:00Z"))


def test_limited_zero_means_no_traffic():
    assert not _is_usable(_real(is_traffic_limited=True, traffic_limit=0))


def test_limited_with_headroom_usable_and_spent_rejected():
    assert _is_usable(_real(is_traffic_limited=True, traffic_limit=100, used_traffic=10))
    assert not _is_usable(_real(is_traffic_limited=True, traffic_limit=100, used_traffic=100))


def test_provisioning_honoured_when_sdk_exposes_it():
    user = _real()
    user.provisioning = True  # present on proxyhat>=0.3 SubUser
    assert not _is_usable(user)
