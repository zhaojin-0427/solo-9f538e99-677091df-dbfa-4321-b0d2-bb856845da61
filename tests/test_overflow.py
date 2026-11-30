"""回归：同一家赞助方累计退回超过 SQLite 有符号 64 位整数上限。

SQLite 的 SUM() 在累计值超过 int64 时抛 integer overflow，修复前会
连带拖垮全部赞助方查询与登记（500）。修复后：
- 单家查询 / 列表 / 登记都正常，累计退回按 JSON 整数精确保留；
- 查单家或登记新赞助方只扫该家的退回记录；
- 超限旧账可继续登记收回，重报不重复释放，释放额度纳入后续试算。
"""

from __future__ import annotations

from conftest import add_donation, add_sponsor, issue, trial

# 9e18 < int64 上限 9223372036854775807，两轮开单+收回后累计 1.8e19 超限。
BIG = 9_000_000_000_000_000_000
INT64_MAX = 9_223_372_036_854_775_807


def _issue_and_release_cycle(client, sponsor_id, amount):
    """一笔捐款走 试算 -> 开单 -> 登记收回，返回汇款单。"""
    d = add_donation(client, "p1", amount)
    t = trial(client)
    v = issue(client, t["id"], d["id"])
    assert v.status_code == 201, v.text
    v = v.json()
    r = client.post(
        f"/vouchers/{v['id']}/releases", json={"sponsor_id": sponsor_id}
    )
    assert r.status_code == 200, r.text
    assert r.json()["already_released"] is False
    return v


def test_released_sum_beyond_int64_all_sponsor_endpoints(client):
    big = add_sponsor(client, "大额基金", BIG, ["p1"])
    small = add_sponsor(client, "小额基金", 1000, ["p1"])

    _issue_and_release_cycle(client, big["id"], BIG)
    v2 = _issue_and_release_cycle(client, big["id"], BIG)
    expected_released = 2 * BIG
    assert expected_released > INT64_MAX  # 确认确实超限

    # 单家查询：超限旧账精确保留，JSON 整数不丢精度。
    r = client.get(f"/sponsors/{big['id']}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["released_cents"] == expected_released
    assert body["committed_cents"] == 0
    assert body["available_cents"] == BIG

    # 其他赞助方不受连坐。
    r = client.get(f"/sponsors/{small['id']}")
    assert r.status_code == 200, r.text
    assert r.json()["released_cents"] == 0
    assert r.json()["available_cents"] == 1000

    # 列表同样准确。
    r = client.get("/sponsors")
    assert r.status_code == 200, r.text
    by_name = {s["name"]: s for s in r.json()}
    assert by_name["大额基金"]["released_cents"] == expected_released
    assert by_name["大额基金"]["available_cents"] == BIG
    assert by_name["小额基金"]["released_cents"] == 0

    # 登记新赞助方不再 500。
    new = add_sponsor(client, "新基金", 500, ["p1"])
    assert new["released_cents"] == 0
    assert new["available_cents"] == 500

    # 原汇款单照查。
    r = client.get(f"/vouchers/{v2['id']}")
    assert r.status_code == 200, r.text
    assert r.json()["total_cents"] == BIG
    assert r.json()["fully_released"] is True


def test_overflowed_sponsor_can_still_release_and_trial(client):
    """超限旧账继续登记收回：只计一次，释放额度进入后续试算。"""
    big = add_sponsor(client, "大额基金", BIG, ["p1"])
    _issue_and_release_cycle(client, big["id"], BIG)
    _issue_and_release_cycle(client, big["id"], BIG)
    assert client.get(f"/sponsors/{big['id']}").json()[
        "released_cents"
    ] == 2 * BIG

    # 第三轮：开单后占用 BIG，可用 0。
    d3 = add_donation(client, "p1", BIG)
    t = trial(client)
    v3 = issue(client, t["id"], d3["id"]).json()
    assert client.get(f"/sponsors/{big['id']}").json()["available_cents"] == 0

    # 登记收回 -> 释放；重报 -> 不重复释放。
    r = client.post(
        f"/vouchers/{v3['id']}/releases", json={"sponsor_id": big["id"]}
    )
    assert r.status_code == 200, r.text
    assert r.json()["already_released"] is False
    assert r.json()["sponsor_available_cents"] == BIG
    r = client.post(
        f"/vouchers/{v3['id']}/releases", json={"sponsor_id": big["id"]}
    )
    assert r.json()["already_released"] is True
    assert r.json()["sponsor_available_cents"] == BIG

    body = client.get(f"/sponsors/{big['id']}").json()
    assert body["released_cents"] == 3 * BIG
    assert body["committed_cents"] == 0
    assert body["available_cents"] == BIG

    # 释放出的额度 + 新登记赞助方都进入后续试算。
    add_sponsor(client, "新基金", 500, ["p1"])
    d4 = add_donation(client, "p1", BIG + 500)
    t2 = trial(client)
    entry = next(d for d in t2["donations"] if d["donation_id"] == d4["id"])
    assert entry["matched_cents"] == BIG + 500
    lines = {l["sponsor_name"]: l["amount_cents"] for l in entry["lines"]}
    assert lines == {"大额基金": BIG, "新基金": 500}


def test_overflow_state_survives_restart(client_factory):
    """重启后超限旧账照查，收回登记照常。"""
    c1 = client_factory()
    big = add_sponsor(c1, "大额基金", BIG, ["p1"])
    _issue_and_release_cycle(c1, big["id"], BIG)
    _issue_and_release_cycle(c1, big["id"], BIG)
    d = add_donation(c1, "p1", BIG)
    t = trial(c1)
    v = issue(c1, t["id"], d["id"]).json()

    client_factory.stop(c1)
    c2 = client_factory()

    body = c2.get(f"/sponsors/{big['id']}").json()
    assert body["released_cents"] == 2 * BIG
    assert body["committed_cents"] == BIG
    assert body["available_cents"] == 0

    r = c2.post(f"/vouchers/{v['id']}/releases", json={"sponsor_id": big["id"]})
    assert r.status_code == 200, r.text
    assert r.json()["already_released"] is False
    assert c2.get(f"/sponsors/{big['id']}").json()["released_cents"] == 3 * BIG
