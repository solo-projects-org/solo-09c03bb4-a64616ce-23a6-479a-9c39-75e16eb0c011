"""批次接口测试: 建批、按修订入账、基准档对比、持久化与并发。"""
import threading

import pytest
from fastapi.testclient import TestClient

from app.batch import compare_job_results
from app.main import create_app
from app.store import BatchStore


# ---------- 构造工具 ----------


def _job_payload(job_id, revision, deltas, dwell_at=None):
    """构造一次作业的两段记录(干净剖面, 滞后 0 时温差精确等于 deltas)。

    下放: t=0..200 步长 5, p=t, 温度恒 10.0;
    回收: t=300..500 步长 5, p=500-t, 温度 = 10.0 + deltas.get(p, 0);
    dwell_at: 下放段在该压力上恒压停留 3 个采样点 -> 该压力多次经过, 无温差。
    """
    down_p = []
    t = 0
    while t <= 200:
        if dwell_at is not None and t == dwell_at:
            down_p += [
                {"t": t, "pressure": t},
                {"t": t + 1, "pressure": t},
                {"t": t + 2, "pressure": t},
            ]
        else:
            down_p.append({"t": t, "pressure": t})
        t += 5
    down_t = [{"t": p["t"], "temperature": 10.0} for p in down_p]
    up_p = [{"t": t, "pressure": 500 - t} for t in range(300, 501, 5)]
    up_t = [
        {"t": t, "temperature": 10.0 + deltas.get(500 - t, 0.0)}
        for t in range(300, 501, 5)
    ]
    return {
        "job_id": job_id,
        "revision": revision,
        "downcast": {"pressure": down_p, "temperature": down_t},
        "upcast": {"pressure": up_p, "temperature": up_t},
    }


@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=str(tmp_path / "test.db"))
    return TestClient(app)


def _create_batch(client, pressures=(50, 100, 150), lag=0.0, gap=5.0):
    resp = client.post(
        "/api/v1/ctd/batches",
        json={
            "pressures": list(pressures),
            "temp_lag_seconds": lag,
            "max_interp_gap_seconds": gap,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["batch_id"]


def _submit(client, batch_id, payload):
    return client.post(f"/api/v1/ctd/batches/{batch_id}/jobs", json=payload)


def _compare(client, batch_id, baseline=50, comparisons=(100, 150)):
    return client.post(
        f"/api/v1/ctd/batches/{batch_id}/compare",
        json={
            "baseline_pressure": baseline,
            "comparison_pressures": list(comparisons),
        },
    )


# ---------- 建批 ----------


def test_create_and_get_batch(client):
    batch_id = _create_batch(client)
    got = client.get(f"/api/v1/ctd/batches/{batch_id}")
    assert got.status_code == 200
    body = got.json()
    assert body["batch_id"] == batch_id
    assert body["pressures"] == [50.0, 100.0, 150.0]
    assert body["temp_lag_seconds"] == 0.0
    assert body["max_interp_gap_seconds"] == 5.0
    assert body["job_count"] == 0


def test_create_batch_dedupes_pressures(client):
    resp = client.post(
        "/api/v1/ctd/batches",
        json={
            "pressures": [50, 50, 100, 50],
            "temp_lag_seconds": 0,
            "max_interp_gap_seconds": 5,
        },
    )
    assert resp.status_code == 201
    assert resp.json()["pressures"] == [50.0, 100.0]


def test_create_batch_validation(client):
    for field, value in [
        ("pressures", []),
        ("temp_lag_seconds", -1),
        ("max_interp_gap_seconds", 0),
    ]:
        body = {
            "pressures": [50],
            "temp_lag_seconds": 0,
            "max_interp_gap_seconds": 5,
        }
        body[field] = value
        resp = client.post("/api/v1/ctd/batches", json=body)
        assert resp.status_code == 422, field


def test_get_unknown_batch_404(client):
    assert client.get("/api/v1/ctd/batches/nope").status_code == 404


# ---------- 提交作业与修订规则 ----------


def test_submit_accepted_and_result_matches_recheck(client):
    batch_id = _create_batch(client)
    resp = _submit(client, batch_id, _job_payload("A", 1, {50: 1.0, 100: 2.0}))
    assert resp.status_code == 200
    body = resp.json()
    assert body["accepted"] is True
    assert body["current_revision"] == 1
    by_pressure = {r["pressure"]: r for r in body["results"]}
    assert by_pressure[50]["status"] == "ok"
    assert by_pressure[50]["delta_temperature"] == pytest.approx(1.0)
    assert by_pressure[100]["delta_temperature"] == pytest.approx(2.0)
    # 批次固定参数核对: 150 未提交温差构造 -> 回收温度偏移 0, 仍有温差 0
    assert by_pressure[150]["delta_temperature"] == pytest.approx(0.0)


def test_same_revision_resend_does_not_change_data(client):
    batch_id = _create_batch(client)
    assert _submit(client, batch_id, _job_payload("A", 1, {50: 1.0})).json()[
        "accepted"
    ] is True
    # 同版重送(内容不同也不生效)
    resp = _submit(client, batch_id, _job_payload("A", 1, {50: 9.0}))
    assert resp.status_code == 200
    assert resp.json()["accepted"] is False
    assert resp.json()["current_revision"] == 1
    assert resp.json()["results"] is None
    data = _compare(client, batch_id, 50, (100,)).json()
    assert data["included_jobs"][0]["revision"] == 1
    # 现行数据仍是第一次的温差: 100 档差值 = 0 - 1.0
    assert data["medians"][0]["median_delta_vs_baseline"] == pytest.approx(-1.0)


def test_lower_revision_rejected(client):
    batch_id = _create_batch(client)
    _submit(client, batch_id, _job_payload("A", 2, {50: 2.0}))
    resp = _submit(client, batch_id, _job_payload("A", 1, {50: 7.0}))
    assert resp.json()["accepted"] is False
    assert resp.json()["current_revision"] == 2
    data = _compare(client, batch_id, 50, (100,)).json()
    assert data["included_jobs"][0]["revision"] == 2


def test_higher_revision_replaces_even_without_delta(client):
    """更高修订整次替换旧版, 即使新一版算不出温差。"""
    batch_id = _create_batch(client)
    _submit(client, batch_id, _job_payload("A", 1, {50: 1.0, 100: 2.0, 150: 3.0}))
    # 修订 2: 150 dbar 恒压停留 -> 该档无温差
    resp = _submit(
        client, batch_id, _job_payload("A", 2, {50: 1.0, 100: 2.0}, dwell_at=150)
    )
    assert resp.json()["accepted"] is True
    by_pressure = {r["pressure"]: r for r in resp.json()["results"]}
    assert by_pressure[150]["status"] == "no_delta"
    # 对比含 150 时该作业落选并列出缺档; 旧版(有 150 温差)已被整次替换
    data = _compare(client, batch_id, 50, (100, 150)).json()
    assert data["included_count"] == 0
    assert data["medians"] == []
    assert data["excluded_jobs"] == [
        {"job_id": "A", "revision": 2, "missing_pressures": [150.0]}
    ]
    # 只对比 100 档时该作业以修订 2 入选
    data = _compare(client, batch_id, 50, (100,)).json()
    assert data["included_jobs"][0]["revision"] == 2
    assert data["included_jobs"][0]["delta_vs_baseline"] == [
        {"pressure": 100.0, "value": pytest.approx(1.0)}
    ]


def test_submit_unknown_batch_404(client):
    resp = _submit(client, "nope", _job_payload("A", 1, {}))
    assert resp.status_code == 404


def test_invalid_record_422_and_current_data_unchanged(client):
    batch_id = _create_batch(client)
    _submit(client, batch_id, _job_payload("A", 1, {50: 1.0}))
    bad = _job_payload("A", 2, {50: 5.0})
    bad["downcast"]["pressure"][1]["t"] = 0  # 时间戳不再严格递增
    resp = _submit(client, batch_id, bad)
    assert resp.status_code == 422
    data = _compare(client, batch_id, 50, (100,)).json()
    assert data["included_jobs"][0]["revision"] == 1  # 写入失败, 现行数据不变


def test_batch_fixed_params_used(client):
    """建批时固定的滞后/最大插值间隔用于每次入账核对。"""
    # 温度 5s 采样: 滞后 2s 时查询时刻落在 5s 间隔内
    batch_tight = _create_batch(client, lag=2.0, gap=2.0)  # 间隔上限 2s -> 缺温
    batch_loose = _create_batch(client, lag=2.0, gap=5.0)  # 间隔上限 5s -> 可取温
    payload = _job_payload("A", 1, {50: 1.0})
    tight = _submit(client, batch_tight, payload).json()
    loose = _submit(client, batch_loose, payload).json()
    tight50 = {r["pressure"]: r for r in tight["results"]}[50]
    loose50 = {r["pressure"]: r for r in loose["results"]}[50]
    assert tight50["status"] == "no_delta"
    assert "最大插值间隔" in tight50["reason"]
    assert loose50["status"] == "ok"


# ---------- 对比查询 ----------


def test_compare_median_and_exclusion(client):
    batch_id = _create_batch(client)
    _submit(client, batch_id, _job_payload("A", 1, {50: 1.0, 100: 2.0, 150: 4.0}))
    _submit(client, batch_id, _job_payload("B", 1, {50: 0.0, 100: 1.0, 150: 1.5}))
    # C 在 150 档恒压停留 -> 缺 150 结果, 落选
    _submit(
        client,
        batch_id,
        _job_payload("C", 1, {50: 5.0, 100: 5.0}, dwell_at=150),
    )
    resp = _compare(client, batch_id, 50, (100, 150))
    assert resp.status_code == 200
    data = resp.json()
    assert data["job_count"] == 3
    assert data["included_count"] == 2
    assert [j["job_id"] for j in data["included_jobs"]] == ["A", "B"]
    # A: 100->2-1=1.0, 150->4-1=3.0; B: 100->1-0=1.0, 150->1.5-0=1.5
    medians = {m["pressure"]: m["median_delta_vs_baseline"] for m in data["medians"]}
    assert medians[100.0] == pytest.approx(1.0)
    assert medians[150.0] == pytest.approx(2.25)
    assert data["excluded_jobs"] == [
        {"job_id": "C", "revision": 1, "missing_pressures": [150.0]}
    ]


def test_compare_missing_baseline_excludes(client):
    batch_id = _create_batch(client)
    # 基准档 50 恒压停留 -> 缺基准档结果, 落选
    _submit(client, batch_id, _job_payload("A", 1, {100: 1.0}, dwell_at=50))
    data = _compare(client, batch_id, 50, (100,)).json()
    assert data["included_count"] == 0
    assert data["medians"] == []
    assert data["excluded_jobs"][0]["missing_pressures"] == [50.0]


def test_compare_empty_batch(client):
    batch_id = _create_batch(client)
    data = _compare(client, batch_id).json()
    assert data["job_count"] == 0
    assert data["included_count"] == 0
    assert data["medians"] == []
    assert data["excluded_jobs"] == []


def test_compare_validation(client):
    batch_id = _create_batch(client)
    # 基准档不在批次待核压力内
    assert _compare(client, batch_id, 999, (100,)).status_code == 422
    # 对比档不在批次待核压力内
    assert _compare(client, batch_id, 50, (999,)).status_code == 422
    # 对比档包含基准档
    assert _compare(client, batch_id, 50, (50, 100)).status_code == 422
    # 对比档为空
    assert _compare(client, batch_id, 50, ()).status_code == 422
    # 批次不存在
    assert _compare(client, "nope").status_code == 404


def test_compare_dedupes_comparison_pressures(client):
    batch_id = _create_batch(client)
    _submit(client, batch_id, _job_payload("A", 1, {50: 1.0, 100: 2.0}))
    data = _compare(client, batch_id, 50, (100, 100)).json()
    assert data["comparison_pressures"] == [100.0]
    assert len(data["medians"]) == 1


# ---------- 持久化(重启后仍能查询) ----------


def test_persistence_across_restart(tmp_path):
    db = str(tmp_path / "restart.db")
    client1 = TestClient(create_app(db_path=db))
    batch_id = _create_batch(client1)
    _submit(client1, batch_id, _job_payload("A", 1, {50: 1.0, 100: 2.0}))
    # 模拟重启: 同一数据库文件新建应用实例
    client2 = TestClient(create_app(db_path=db))
    got = client2.get(f"/api/v1/ctd/batches/{batch_id}")
    assert got.status_code == 200
    assert got.json()["job_count"] == 1
    data = _compare(client2, batch_id, 50, (100,)).json()
    assert data["included_jobs"][0]["job_id"] == "A"
    assert data["medians"][0]["median_delta_vs_baseline"] == pytest.approx(1.0)


# ---------- 并发: 一份作业核对时其他作业仍能入账 ----------


def test_concurrent_submits_all_recorded(tmp_path):
    app = create_app(db_path=str(tmp_path / "conc.db"))
    batch_id = _create_batch(TestClient(app))

    def submit(i):
        # 每线程独立 TestClient, 模拟并发入账
        return _submit(
            TestClient(app), batch_id, _job_payload(f"J{i:02d}", 1, {50: i * 0.1})
        )

    threads = [threading.Thread(target=submit, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    data = _compare(TestClient(app), batch_id, 50, (100,)).json()
    assert data["job_count"] == 16
    assert data["included_count"] == 16


def test_concurrent_revisions_highest_wins(tmp_path):
    app = create_app(db_path=str(tmp_path / "rev.db"))
    batch_id = _create_batch(TestClient(app))
    outcomes = []
    lock = threading.Lock()

    def submit(rev):
        resp = _submit(
            TestClient(app), batch_id, _job_payload("A", rev, {50: rev * 1.0})
        )
        with lock:
            outcomes.append(resp.json())

    threads = [threading.Thread(target=submit, args=(r,)) for r in range(1, 11)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    data = _compare(TestClient(app), batch_id, 50, (100,)).json()
    assert data["included_jobs"][0]["revision"] == 10
    assert all(o["current_revision"] <= 10 for o in outcomes)
    assert sum(1 for o in outcomes if o["accepted"]) >= 1


# ---------- 纯函数与存储层 ----------


def test_compare_job_results_even_count_median():
    def results(d50, d100):
        return [
            {"pressure": 50.0, "status": "ok", "delta_temperature": d50},
            {"pressure": 100.0, "status": "ok", "delta_temperature": d100},
        ]

    rows = [("A", 1, results(1.0, 2.0)), ("B", 1, results(0.0, 3.0))]
    included, excluded, medians = compare_job_results(rows, 50.0, [100.0])
    assert len(included) == 2
    assert excluded == []
    # 差值 1.0 与 3.0, 偶数取两中值平均
    assert medians == [{"pressure": 100.0, "median_delta_vs_baseline": 2.0}]


def test_store_revision_guard_directly(tmp_path):
    store = BatchStore(str(tmp_path / "s.db"))
    batch = store.create_batch([50.0], 0.0, 5.0)
    bid = batch["batch_id"]
    assert store.save_job_results(bid, "A", 1, [{"pressure": 50.0}]) == (True, 1)
    assert store.save_job_results(bid, "A", 1, [{"pressure": 999.0}]) == (False, 1)
    assert store.save_job_results(bid, "A", 0, []) == (False, 1)
    assert store.save_job_results(bid, "A", 2, [{"pressure": 50.0}]) == (True, 2)
    rows = store.list_job_results(bid)
    assert rows == [("A", 2, [{"pressure": 50.0}])]
