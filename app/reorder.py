"""背分错行核查（纯函数，不碰数据库）。

贴分时一个背面分数挪错了行：从同一份已入库背分出发，**只把一个分数抽出再插到
另一行**，其余分数保持相对顺序。本模块枚举这种"单分挪动"能得到的全部不同分数表，
再用教务员从原卷核实的分数过滤：

- 没有任何相符分数表        → no_solution（无解，提示补查）；
- 恰好一张相符且不是原表    → unique（唯一解，列出改分项，交由接口层开改单号）；
- 多张相符                  → multiple（列出仍有分歧的背页及各自可能的分数）。

原表（一个分数都没动）不算错行解，即使它与实查分完全相符也不返回。
"""

from __future__ import annotations


def enumerate_single_move_tables(scores: list[int]) -> list[list[int]]:
    """枚举"抽出一个分数插入另一行"能得到的全部不同分数表。

    对每个来源位置 i，把 scores[i] 抽出后在剩余序列的每个位置 j 插回
    （j == i 恰好还原原表，跳过）；相同分数会产生相同的表，按值去重。
    返回顺序确定（按来源位置、插入位置枚举），且不含原表。
    """
    n = len(scores)
    seen: set[tuple[int, ...]] = {tuple(scores)}
    tables: list[list[int]] = []
    for i in range(n):
        moved = scores[i]
        rest = scores[:i] + scores[i + 1:]
        for j in range(n):
            if j == i:
                continue
            candidate = rest[:j] + [moved] + rest[j:]
            key = tuple(candidate)
            if key not in seen:
                seen.add(key)
                tables.append(candidate)
    return tables


def _candidate_table_payload(
    scan_ids: list[str], stored: list[int], candidate: list[int]
) -> dict:
    return {
        "scores": list(candidate),
        "rows": [
            {
                "scan_id": scan_ids[k],
                "stored_score": stored[k],
                "candidate_score": candidate[k],
                "changed": candidate[k] != stored[k],
            }
            for k in range(len(scan_ids))
        ],
    }


def evaluate_back_reorder(
    scan_ids: list[str],
    stored_scores: list[int],
    verified: list[tuple[str, int]],
) -> dict:
    """按实查分评估单分挪动错行。

    参数：
    - scan_ids：原表顺序的同场扫描号（3～30 个，互不相同）；
    - stored_scores：与 scan_ids 对齐的已入库整数背分；
    - verified：教务员从原卷核实的 (扫描号, 分数) 列表，扫描号均须在段内。

    返回字典（status 为 no_solution / multiple / unique），不含改单号，
    改单号由接口层在唯一解时落库生成。
    """
    n = len(scan_ids)
    position = {scan_id: k for k, scan_id in enumerate(scan_ids)}
    base = {
        "segment_scan_ids": list(scan_ids),
        "stored_scores": list(stored_scores),
        "verified_scores": [
            {"scan_id": scan_id, "score": score} for scan_id, score in verified
        ],
    }

    candidates = enumerate_single_move_tables(stored_scores)
    matching: list[list[int]] = []
    for candidate in candidates:
        if all(candidate[position[scan_id]] == score for scan_id, score in verified):
            matching.append(candidate)

    if not matching:
        return {
            **base,
            "status": "no_solution",
            "message": (
                "按“只抽出一个分数插入另一行、其余分数相对顺序不变”找不到与实查分相符的"
                "错行分数表；请核对原表顺序与实查分，或调整核查段范围后重新提交。"
            ),
            "candidate_tables": None,
            "disputes": None,
            "changes": None,
        }

    if len(matching) > 1:
        disputes = []
        for k, scan_id in enumerate(scan_ids):
            possible = sorted({candidate[k] for candidate in matching})
            if len(possible) > 1:
                disputes.append(
                    {"scan_id": scan_id, "possible_scores": possible}
                )
        return {
            **base,
            "status": "multiple",
            "message": (
                f"存在 {len(matching)} 张与实查分相符的不同错行分数表，以下背页分数仍有"
                "分歧，请补查原卷后把更多实查分填入再次核查。"
            ),
            "candidate_tables": [
                _candidate_table_payload(scan_ids, stored_scores, candidate)
                for candidate in matching
            ],
            "disputes": disputes,
            "changes": None,
        }

    # 唯一解（枚举已排除原表，能走到这里必然至少改了一个位置）
    candidate = matching[0]
    changes = [
        {
            "scan_id": scan_ids[k],
            "from_score": stored_scores[k],
            "to_score": candidate[k],
        }
        for k in range(n)
        if candidate[k] != stored_scores[k]
    ]
    return {
        **base,
        "status": "unique",
        "message": "错行分数表唯一确定，可凭改单号一次性确认改单。",
        "candidate_tables": [
            _candidate_table_payload(scan_ids, stored_scores, candidate)
        ],
        "disputes": None,
        "changes": changes,
    }
