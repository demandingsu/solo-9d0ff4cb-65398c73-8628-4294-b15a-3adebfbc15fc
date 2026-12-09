#!/usr/bin/env bash
# 可暂停恢复的本地样例演示（纯 bash + curl + python3，仅用标准库）。
#
# 场景顺序：
#   1. 生成样例并启动恢复台（每套用一版停顿 1 秒，方便观察暂停）
#   2. 乱序上传三块移动盘的备份，验证重复上传幂等
#   3. 缺版预检：只收到 v1..v5 时请求恢复到 v6，列出版号且现用库不动
#   4. 恢复到 v5：暂停 / 继续 / 恢复期间查询只见完整旧库 / 确认发布
#   5. 强停重启：已确认接收的备份仍在，已确认发布的版本仍生效，恢复可续跑
#   6. 同版冲突：冲突版预检列出；恢复期间收到所需版冲突则整次退回
#
# 用法: bash samples/demo.sh
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
GEN="$HERE/generated"
DATA="$(mktemp -d "${TMPDIR:-/tmp}/recovery-demo.XXXXXX")"
DATA2=""
DATA3=""
PORT="${RECOVERY_DEMO_PORT:-18080}"
BASE="http://127.0.0.1:$PORT"
PID=""

cleanup() {
  [ -n "$PID" ] && kill -9 "$PID" >/dev/null 2>&1 || true
  wait 2>/dev/null || true
  rm -rf "$DATA" ${DATA2:+"$DATA2"} ${DATA3:+"$DATA3"}
}
trap cleanup EXIT

say()  { printf '\n\033[1;36m▶ %s\033[0m\n' "$*"; }
ok()   { printf '  \033[1;32m✓\033[0m %s\n' "$*"; }
warn() { printf '  \033[1;33m! %s\033[0m\n' "$*"; }

req() { # req <METHOD> <path> [json-file]
  local method="$1" path="$2" file="${3:-}"
  if [ -n "$file" ]; then
    curl -sS -X "$method" -H 'Content-Type: application/json' --data-binary "@$file" "$BASE$path"
  else
    curl -sS -X "$method" "$BASE$path"
  fi
}
jget() { # jget <key>  —— 从标准输入的 JSON 取顶层字段
  python3 -c 'import json,sys; print(json.load(sys.stdin).get(sys.argv[1], ""))' "$1"
}
jrid() { # 从创建恢复的响应中取 recovery.recovery_id
  python3 -c 'import json,sys; print(json.load(sys.stdin)["recovery"]["recovery_id"])'
}
published_ver() { req GET /api/library | jget version; }

start_server() { # start_server <data-dir> <log-file>
  local data_dir="$1" log_file="$2"
  python3 -I "$ROOT/app/main.py" --data-dir "$data_dir" --port "$PORT" \
    --pacing 1 --seed "$GEN/seed_library.json" >"$log_file" 2>&1 &
  PID=$!
  for _ in $(seq 1 50); do
    if ! kill -0 "$PID" 2>/dev/null; then
      echo "恢复台进程意外退出，日志如下：" >&2
      cat "$log_file" >&2
      exit 1
    fi
    curl -sS "$BASE/health" >/dev/null 2>&1 && return 0
    sleep 0.2
  done
  echo "恢复台启动超时，日志如下：" >&2
  cat "$log_file" >&2
  exit 1
}

stop_server() {
  [ -n "$PID" ] && kill -9 "$PID" 2>/dev/null || true
  wait "$PID" 2>/dev/null || true
  PID=""
}

for bin in python3 curl; do
  command -v "$bin" >/dev/null || { echo "缺少依赖: $bin"; exit 1; }
done

say "0. 生成样例数据（旧库种子 + 三块移动盘的 WAL 备份）"
python3 -I "$HERE/generate_samples.py" --out "$GEN"
ok "样例位于 $GEN"

say "1. 启动恢复台（数据目录 $DATA，套用节奏 1 秒/版）"
start_server "$DATA" /tmp/recovery-demo.log
req GET /health >/dev/null && ok "服务健康"
ok "现用发布版：v$(published_ver)"

say "2. 乱序上传备份（顺序 v5 → v1 → v3 → v2 → v4），并验证重复上传幂等"
for f in disk-B/v000005.json disk-A/v000001.json disk-A/v000003.json disk-A/v000002.json disk-B/v000004.json; do
  out="$(req POST /api/backups "$GEN/$f")"
  ok "$f -> $(printf '%s' "$out" | jget status)（hash: $(printf '%s' "$out" | jget content_hash | cut -c1-12)）"
done
dup="$(req POST /api/backups "$GEN/disk-A/v000001.json")"
[ "$(printf '%s' "$dup" | jget status)" = "duplicate" ] && ok "v1 重复上传返回 duplicate，未产生新文件"

say "3. 缺版预检：目标 v6 但 v6 尚未接收，应列出版号且不影响现用库"
pre="$(req POST /api/recoveries <(printf '{"target_version":6}'))"
printf '%s\n' "$pre"
echo "$pre" | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d["ok"] is False and d["missing_versions"]==[6], d'
ok "预检返回缺版 [6]，现用库仍为 v$(published_ver)"

say "4. 创建恢复到 v5 的会话（从现用 v0 接续，共 5 版）"
rec="$(req POST /api/recoveries <(printf '{"target_version":5}'))"
rid="$(printf '%s' "$rec" | jrid)"
ok "会话 $rid"
sleep 1.5
say "   4a. 暂停恢复"
req POST "/api/recoveries/$rid/pause" >/dev/null
st="$(req GET "/api/recoveries/$rid" | jget status)"
[ "$st" = "PAUSED" ] && ok "状态 PAUSED，检查点停住"
warn "暂停期间查询仍只见完整旧库：现用版 v$(published_ver)，探头数 $(req GET /api/library | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["library"]))')"
req GET "/api/probes/P-101" | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d["version"]==0, d; print("  ✓ 单探头查询 P-101 命中旧库 v0 的", d["curve"]["curve_id"])'

say "   4b. 继续恢复，等待进入 READY"
req POST "/api/recoveries/$rid/resume" >/dev/null
for _ in $(seq 1 40); do
  st="$(req GET "/api/recoveries/$rid" | jget status)"
  [ "$st" = "READY" ] && break
  sleep 0.5
done
[ "$st" = "READY" ] && ok "全部版本套用完成，状态 READY；发布前查询仍为 v$(published_ver)"

say "   4c. 确认发布目标库（指针原子切换）"
req POST "/api/recoveries/$rid/publish" >/dev/null
[ "$(published_ver)" = "5" ] && ok "查询已切换到完整目标库 v5"
code105="$(curl -sS -o /tmp/recovery-demo.err -w '%{http_code}' "$BASE/api/probes/P-105")"
[ "$code105" = "404" ] && ok "v1 撤下的 P-105 在 v5 库中查不到（404）" || { echo "P-105 应已在 v1 撤下，实际 HTTP $code105"; exit 1; }
code103="$(curl -sS -o /tmp/recovery-demo.err -w '%{http_code}' "$BASE/api/probes/P-103")"
[ "$code103" = "404" ] && ok "v3 撤下的 P-103 在 v5 库中查不到（404）" || { echo "P-103 应已在 v3 撤下，实际 HTTP $code103"; exit 1; }
req GET /api/probes/P-104 | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d["version"]==5 and d["curve"]["curve_id"]=="C-104-v5", d; print("  ✓ P-104 已替换为 v5 曲线", d["curve"]["curve_id"])'

say "5. 强停重启验证（SIGKILL，模拟强停；数据目录不变）"
stop_server
ok "进程已被 SIGKILL"
start_server "$DATA" /tmp/recovery-demo-restart.log
[ "$(published_ver)" = "5" ] && ok "重启后已确认发布的 v5 仍生效"
req GET /api/backups | python3 -c 'import json,sys; v={b["version"] for b in json.load(sys.stdin)["backups"]}; assert v=={1,2,3,4,5}, v; print("  ✓ 已确认接收的 v1..v5 备份仍可用于恢复")'

say "   5a. 重启后再发起 v6 恢复并中途强停，验证从检查点续跑"
rec2="$(req POST /api/backups "$GEN/disk-B/v000006.json")"
printf '   上传 v6（disk-B）-> %s\n' "$(printf '%s' "$rec2" | jget status)"
req POST /api/recoveries <(printf '{"target_version":6}') >/dev/null
sleep 1.2
stop_server
ok "恢复进行中再次强停"
start_server "$DATA" /tmp/recovery-demo-restart2.log
active="$(req GET /api/recoveries/active)"
rid2="$(printf '%s' "$active" | python3 -c 'import json,sys; print(json.load(sys.stdin)["recovery"]["recovery_id"])')"
st2="$(printf '%s' "$active" | python3 -c 'import json,sys; print(json.load(sys.stdin)["recovery"]["status"])')"
ok "重启后恢复会话 $rid2 自动续跑（状态 $st2），现用库仍为 v$(published_ver)"
for _ in $(seq 1 40); do
  st2="$(req GET "/api/recoveries/$rid2" | jget status)"
  [ "$st2" = "READY" ] && break
  sleep 0.5
done
req POST "/api/recoveries/$rid2/publish" >/dev/null
[ "$(published_ver)" = "6" ] && ok "续跑完成并发布 v6"

say "6. 同版内容冲突退回"
# 先把当前 v6 段撤下（模拟另一场景：已接收的是 disk-C 版本），通过新建数据目录重建到 v5 场景
stop_server
DATA2="$(mktemp -d "${TMPDIR:-/tmp}/recovery-demo-conflict.XXXXXX")"
start_server "$DATA2" /tmp/recovery-demo-conflict.log
for f in disk-A/v000001.json disk-A/v000002.json disk-A/v000003.json disk-B/v000004.json disk-B/v000005.json disk-C/v000006.json; do
  req POST /api/backups "$GEN/$f" >/dev/null
done
ok "已接收 disk-C 版 v6"
# 再传 disk-B 版 v6：同版内容冲突，冲突件单独留存，已接收段不动
conf0="$(req POST /api/backups "$GEN/disk-B/v000006.json")"
warn "再传 disk-B 版 v6 -> $(printf '%s' "$conf0" | jget status)"
pre6="$(req POST /api/recoveries <(printf '{"target_version":6}'))"
echo "$pre6" | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d["conflict_versions"]==[6], d; print("  ✓ 预检列出冲突版 [6]，不创建恢复")'

say "   6a. 干净库上先恢复到 v5 并发布，再发起 v6 恢复，期间上传同版冲突件 -> 整次退回"
DATA3="$(mktemp -d "${TMPDIR:-/tmp}/recovery-demo-abort.XXXXXX")"
stop_server
start_server "$DATA3" /tmp/recovery-demo-abort.log
for f in disk-A/v000001.json disk-A/v000002.json disk-A/v000003.json disk-B/v000004.json disk-B/v000005.json; do
  req POST /api/backups "$GEN/$f" >/dev/null
done
r5="$(req POST /api/recoveries <(printf '{"target_version":5}'))"
id5="$(printf '%s' "$r5" | jrid)"
for _ in $(seq 1 40); do
  [ "$(req GET "/api/recoveries/$id5" | jget status)" = "READY" ] && break
  sleep 0.5
done
req POST "/api/recoveries/$id5/publish" >/dev/null
# 接收 disk-C 版 v6 作为恢复目标段
req POST /api/backups "$GEN/disk-C/v000006.json" >/dev/null
r6="$(req POST /api/recoveries <(printf '{"target_version":6}'))"
id6="$(printf '%s' "$r6" | jrid)"
sleep 0.4
conf="$(req POST /api/backups "$GEN/disk-B/v000006.json")"
warn "恢复期间上传 disk-B 版 v6 -> $(printf '%s' "$conf" | jget status)"
sleep 0.3
final="$(req GET "/api/recoveries/$id6")"
echo "$final" | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d["status"]=="ABORTED" and "冲突" in d["abort_reason"], d; print("  ✓ 恢复状态 ABORTED：", d["abort_reason"])'
[ "$(published_ver)" = "5" ] && ok "现用完整库仍为 v5，查询不受退回影响"
req GET /api/diagnostics | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d["conflicts"], d; print("  ✓ 冲突件已登记留存：", [c["file"] for c in d["conflicts"]])'

say "全部演示通过。网页方式可执行: docker compose up 后访问 http://localhost:8080"
