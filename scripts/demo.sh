#!/usr/bin/env bash
# 演示脚本：与 Swagger UI(/docs) 中的手工操作一一对应。
# 用法：先启动服务（docker compose up 或 python3 -m uvicorn app.main:app），
#       再执行 bash scripts/demo.sh
set -euo pipefail
BASE="${BASE:-http://127.0.0.1:8000}"
pp() { python3 -m json.tool --no-ensure-ascii 2>/dev/null || cat; }

echo "== 0. 清空演示考试（如已存在） =="
curl -s -X DELETE "$BASE/exams/demo-2026" | pp || true

echo; echo "== 1. 登记 4 个正面考号并按考号录分 =="
curl -s -X PUT "$BASE/exams/demo-2026/fronts/A01" -H 'Content-Type: application/json' -d '{"score": 45}' | pp
curl -s -X PUT "$BASE/exams/demo-2026/fronts/A02" -H 'Content-Type: application/json' -d '{"score": 45}' | pp
curl -s -X PUT "$BASE/exams/demo-2026/fronts/A03" -H 'Content-Type: application/json' -d '{"score": 30}' | pp
curl -s -X PUT "$BASE/exams/demo-2026/fronts/A04" -H 'Content-Type: application/json' -d '{"score": 52}' | pp

echo; echo "== 2. 登记 4 张背面的候选考号（S01/S02 都填了 A01、A02：配对有歧义） =="
curl -s -X PUT "$BASE/exams/demo-2026/backs/S01/candidates" -H 'Content-Type: application/json' -d '{"candidates": ["A01", "A02"]}' | pp
curl -s -X PUT "$BASE/exams/demo-2026/backs/S02/candidates" -H 'Content-Type: application/json' -d '{"candidates": ["A01", "A02"]}' | pp
curl -s -X PUT "$BASE/exams/demo-2026/backs/S03/candidates" -H 'Content-Type: application/json' -d '{"candidates": ["A03"]}' | pp
curl -s -X PUT "$BASE/exams/demo-2026/backs/S04/candidates" -H 'Content-Type: application/json' -d '{"candidates": ["A04"]}' | pp

echo; echo "== 3. 按扫描编号给背面录分（S04 暂不录，演示待录页） =="
curl -s -X PUT "$BASE/exams/demo-2026/backs/S01/score" -H 'Content-Type: application/json' -d '{"score": 20}' | pp
curl -s -X PUT "$BASE/exams/demo-2026/backs/S02/score" -H 'Content-Type: application/json' -d '{"score": 8}' | pp
curl -s -X PUT "$BASE/exams/demo-2026/backs/S03/score" -H 'Content-Type: application/json' -d '{"score": 25}' | pp

echo; echo "== 4. 筛查（及格线 60）：A01/A02 歧义、A03 补考、A04 待录 =="
curl -s "$BASE/exams/demo-2026/screening?passline=60" | pp

echo; echo "== 5. 教务员查原卷后更正候选：S02 只可能是 A02 =="
curl -s -X PUT "$BASE/exams/demo-2026/backs/S02/candidates" -H 'Content-Type: application/json' -d '{"candidates": ["A02"]}' | pp

echo; echo "== 6. 再次筛查：歧义消除（A01 通过、A02 补考），A04 仍待录 =="
curl -s "$BASE/exams/demo-2026/screening?passline=60" | pp

echo; echo "== 7. 补录 S04 分数后再查：A04 通过 =="
curl -s -X PUT "$BASE/exams/demo-2026/backs/S04/score" -H 'Content-Type: application/json' -d '{"score": 10}' | pp
curl -s "$BASE/exams/demo-2026/screening?passline=60" | pp

echo; echo "== 8. 冲突演示：两张背页都只认 B01，配不齐 =="
curl -s -X DELETE "$BASE/exams/conflict-demo" >/dev/null || true
curl -s -X PUT "$BASE/exams/conflict-demo/fronts/B01" -H 'Content-Type: application/json' -d '{"score": 50}' >/dev/null
curl -s -X PUT "$BASE/exams/conflict-demo/fronts/B02" -H 'Content-Type: application/json' -d '{"score": 50}' >/dev/null
curl -s -X PUT "$BASE/exams/conflict-demo/backs/T01/candidates" -H 'Content-Type: application/json' -d '{"candidates": ["B01"]}' >/dev/null
curl -s -X PUT "$BASE/exams/conflict-demo/backs/T02/candidates" -H 'Content-Type: application/json' -d '{"candidates": ["B01"]}' >/dev/null
curl -s -X PUT "$BASE/exams/conflict-demo/backs/T01/score" -H 'Content-Type: application/json' -d '{"score": 10}' >/dev/null
curl -s "$BASE/exams/conflict-demo/screening?passline=60" | pp

echo; echo "== 9. 冲突后已录分照留（查看考试数据） =="
curl -s "$BASE/exams/conflict-demo" | pp

echo; echo "== 10. 背分错行核查：清空演示考试，录入 5 个背面整数分 =="
curl -s -X DELETE "$BASE/exams/reorder-demo" >/dev/null || true
for pair in "S01 10" "S02 20" "S03 30" "S04 40" "S05 50"; do
  set -- $pair
  curl -s -X PUT "$BASE/exams/reorder-demo/backs/$1/score" \
    -H 'Content-Type: application/json' -d "{\"score\": $2}" >/dev/null
done
curl -s "$BASE/exams/reorder-demo" | pp

echo; echo "== 11. 只核实一条（S02 实为 10）→ 多解，列出分歧背页与可能分数 =="
curl -s -X POST "$BASE/exams/reorder-demo/back-reorder-checks" \
  -H 'Content-Type: application/json' \
  -d '{"segment_scan_ids": ["S01","S02","S03","S04","S05"],
       "verified_scores": [{"scan_id": "S02", "score": 10}]}' | pp

echo; echo "== 12. 补查 S01 实为 20 → 唯一解，返回改单号 =="
ORDER_RESP=$(curl -s -X POST "$BASE/exams/reorder-demo/back-reorder-checks" \
  -H 'Content-Type: application/json' \
  -d '{"segment_scan_ids": ["S01","S02","S03","S04","S05"],
       "verified_scores": [{"scan_id": "S02", "score": 10},
                           {"scan_id": "S01", "score": 20}]}')
echo "$ORDER_RESP" | pp
ORDER_ID=$(echo "$ORDER_RESP" | python3 -c 'import json,sys;print(json.load(sys.stdin)["order_id"])')

echo; echo "== 13. 凭改单号一次确认改单（回执） =="
curl -s -X POST "$BASE/correction-orders/$ORDER_ID/confirm" | pp

echo; echo "== 14. 重送已确认单 → 只返回原回执，不重复改分 =="
curl -s -X POST "$BASE/correction-orders/$ORDER_ID/confirm" \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["status"], d["receipt"]["order_id"])'

echo; echo "== 15. 旧单退回演示：再开一单，段内重录（即使改回原值）后确认 =="
# 当前分数 S01=20 S02=10 S03=30 S04=40 S05=50；取 S03 实为 40、S04 实为 30 开单
ORDER2=$(curl -s -X POST "$BASE/exams/reorder-demo/back-reorder-checks" \
  -H 'Content-Type: application/json' \
  -d '{"segment_scan_ids": ["S01","S02","S03","S04","S05"],
       "verified_scores": [{"scan_id": "S03", "score": 40},
                           {"scan_id": "S04", "score": 30}]}' \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("order_id",""))')
# 把 S05 重录为原值 50：版本号仍 +1，旧单即刻退回
curl -s -X PUT "$BASE/exams/reorder-demo/backs/S05/score" \
  -H 'Content-Type: application/json' -d '{"score": 50}' >/dev/null
curl -s "$BASE/correction-orders/$ORDER2" | pp
curl -s -X POST "$BASE/correction-orders/$ORDER2/confirm" | pp || true
