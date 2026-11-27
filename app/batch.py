"""批次对比统计: 各压力档相对基准档的温差高低。

纯函数, 不接触存储; 输入是同一时点快照中取出的已入账核对结果。
"""
from __future__ import annotations

from statistics import median


def compare_job_results(job_rows, baseline, comparisons):
    """对一批已入账作业计算各对比档相对基准档的温差中位数。

    参数:
    - job_rows: [(job_id, revision, results)], results 为 recheck_job 的逐压力结果;
    - baseline: 基准档压力; comparisons: 要对比的压力档(已去重、不含基准档)。

    返回 (included_jobs, excluded_jobs, medians):
    - included_jobs: 入选作业(基准档与全部对比档都有温差), 含逐档差值;
    - excluded_jobs: 未入选作业及其缺结果的压力;
    - medians: 逐对比档的中位数; 没有作业入选时为空列表。
    """
    needed = [baseline, *comparisons]
    included = []
    excluded = []
    for job_id, revision, results in job_rows:
        by_pressure = {r["pressure"]: r for r in results}
        missing = [
            p
            for p in needed
            if p not in by_pressure or by_pressure[p]["status"] != "ok"
        ]
        if missing:
            excluded.append(
                {
                    "job_id": job_id,
                    "revision": revision,
                    "missing_pressures": missing,
                }
            )
            continue
        base_delta = by_pressure[baseline]["delta_temperature"]
        included.append(
            {
                "job_id": job_id,
                "revision": revision,
                "delta_vs_baseline": [
                    {
                        "pressure": p,
                        "value": by_pressure[p]["delta_temperature"] - base_delta,
                    }
                    for p in comparisons
                ],
            }
        )

    medians = []
    if included:
        for p in comparisons:
            values = [
                d["value"]
                for job in included
                for d in job["delta_vs_baseline"]
                if d["pressure"] == p
            ]
            medians.append(
                {"pressure": p, "median_delta_vs_baseline": median(values)}
            )
    return included, excluded, medians
