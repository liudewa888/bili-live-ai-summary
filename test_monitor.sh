#!/usr/bin/env bash
# bili-live-ai-summary 监控对接冒烟测试（可反复执行，不发钉钉）
#
# 部署：把本文件放到项目根目录（与 main.py 同级），然后：
#   chmod +x test_monitor.sh && ./test_monitor.sh
#   换端口：B2T_PORT=8080 ./test_monitor.sh
#   强制全流程重跑（不走去重缓存）：B2T_REUSE_CACHE=0 ./test_monitor.sh
#
# 行为：
#   1) 服务没跑就后台拉起（独立进程组 + B2T_DING_PUSH=0，只生成海报不推送钉钉），
#      脚本退出时连同 uvicorn 子进程一起收掉，不留残留
#   2) POST 一条监控载荷（不传 time，从标题解析发布时刻）
#   3) 每 5 秒轮询任务进度，直到 completed / failed
#   4) 完成后列出最新海报与公网地址；失败打印 error_message，非 0 退出
#
# 注意：
#   - 如果服务已经在跑（脚本会复用），钉钉是否推送取决于那个服务的启动参数；
#     想关推送请用 B2T_DING_PUSH=0 重启服务
#   - 同一 BV 重复执行不会重复下载/转写/调模型/发钉钉，会直接复用本地产物
#   - 本脚本会真实调用下载/转写/大模型，产生正常的 API 消耗
set -euo pipefail
cd "$(dirname "$0")"

HOST=127.0.0.1
PORT="${B2T_PORT:-7070}"
BASE="http://$HOST:$PORT"
PAYLOAD_BASE='{"link":"https://www.bilibili.com/video/BV1QQ4y1X7Ao","title":"【直播回放】莫大韭菜实盘验证 2021年06月12日20点场","upName":"莫大韭菜","mid":"517323457","bvid":"BV1QQ4y1X7Ao"'

# 充电专属 / 大会员视频需要登录 Cookie：
#   B2T_COOKIE="SESSDATA=xxx; bili_jct=yyy" ./test_monitor.sh
# Cookie 值里若含双引号会破坏 JSON，这种情况请改用 python test.py
COOKIE_PART=""
if [ -n "${B2T_COOKIE:-}" ]; then
  case "$B2T_COOKIE" in
    *\"*) echo "[test] ❌ B2T_COOKIE 含双引号，请改用 python test.py"; exit 1 ;;
  esac
  COOKIE_PART=",\"biliCookie\":\"$B2T_COOKIE\""
fi
PAYLOAD="$PAYLOAD_BASE$COOKIE_PART}"

SERVER_PID=""
SERVER_ISOLATED=0
cleanup() {
  if [ -n "$SERVER_PID" ]; then
    if [ "$SERVER_ISOLATED" = "1" ]; then
      # setsid 启动：PID 即进程组组长，负数杀整组，uvicorn 子进程不会残留
      kill -- "-$SERVER_PID" 2>/dev/null || kill "$SERVER_PID" 2>/dev/null || true
    else
      kill "$SERVER_PID" 2>/dev/null || true
    fi
    wait "$SERVER_PID" 2>/dev/null || true
  fi
}
trap cleanup EXIT

# 1) 确保服务在跑（自己启动的带 B2T_DING_PUSH=0，不发钉钉）
if curl -sf -m 3 "$BASE/health" >/dev/null 2>&1; then
  echo "[test] 复用已运行的服务 $BASE（注意：钉钉推送与否取决于该服务的启动参数）"
else
  # 有 uv 用 uv run，没有就直接 python（Linux 上 python main.py 也能起服务）
  RUNNER=(uv run python)
  if ! command -v uv >/dev/null 2>&1; then
    RUNNER=(python)
  fi

  echo "[test] 服务未运行，后台启动 B2T_DING_PUSH=0（日志 /tmp/b2t-test-server.log）..."
  if command -v setsid >/dev/null 2>&1; then
    SERVER_ISOLATED=1
    setsid env B2T_DING_PUSH=0 "${RUNNER[@]}" main.py ui --host "$HOST" --port "$PORT" \
      >/tmp/b2t-test-server.log 2>&1 &
  else
    env B2T_DING_PUSH=0 "${RUNNER[@]}" main.py ui --host "$HOST" --port "$PORT" \
      >/tmp/b2t-test-server.log 2>&1 &
  fi
  SERVER_PID=$!

  ok=0
  for _ in $(seq 1 60); do
    if curl -sf -m 3 "$BASE/health" >/dev/null 2>&1; then ok=1; break; fi
    sleep 1
  done
  if [ "$ok" != "1" ]; then
    echo "[test] ❌ 服务启动失败，最近日志："
    tail -20 /tmp/b2t-test-server.log
    exit 1
  fi
  echo "[test] 服务已启动（PID $SERVER_PID，脚本退出时自动关闭）"
fi

# 2) 提交任务（失败时给出明确提示，而不是被 set -e 静默吞掉）
echo "[test] 提交转写任务..."
if ! resp=$(curl -sS -X POST "$BASE/api/tasks/transcribe" \
  -H "Content-Type: application/json" -d "$PAYLOAD"); then
  echo "[test] ❌ 提交失败：请求未成功（服务是否在跑？检查 $BASE/health）"
  exit 1
fi
if ! printf '%s' "$resp" | grep -q '"task_id"'; then
  echo "[test] ❌ 提交响应异常：$resp"
  exit 1
fi
task_id=$(printf '%s' "$resp" | sed -E 's/.*"task_id":"([^"]*)".*/\1/')
echo "[test] task_id = $task_id"

# 3) 轮询进度（状态或百分比变化才打印一行）
last=""
while :; do
  body=$(curl -sf "$BASE/api/tasks/$task_id")
  status=$(printf '%s' "$body" | sed -E 's/.*"status":"([^"]*)".*/\1/')
  stage=$(printf '%s' "$body" | sed -E 's/.*"current_stage":"([^"]*)".*/\1/')
  percent=$(printf '%s' "$body" | sed -E 's/.*"progress_percent":([0-9.]+).*/\1/')
  msg=$(printf '%s' "$body" | sed -E 's/.*"current_message":"([^"]*)".*/\1/')
  pct=$(awk -v p="${percent:-0}" 'BEGIN{printf "%d", p*100}')
  if [ "$pct|$stage" != "$last" ]; then
    printf '[test] %-10s %-18s %3s%%  %s\n' "$status" "$stage" "$pct" "$msg"
    last="$pct|$stage"
  fi
  case "$status" in
    completed)
      echo "[test] ✅ 转写完成，最新产物："
      ls -lt .b2t/insights/ 2>/dev/null | head -5 || true
      png=$(ls -t .b2t/insights/*.png 2>/dev/null | head -1 || true)
      if [ -n "$png" ]; then
        base_url=$(sed -E 's/.*"image_public_url": *"([^"]*)".*/\1/' .b2t/config.json | head -1)
        echo "[test] 海报公网地址: ${base_url}/$(basename "$png")"
      fi
      echo "[test] 本次 B2T_DING_PUSH=0，未推送钉钉"
      echo "[test] 提示：再执行一次 ./test_monitor.sh 可验证去重（应秒级完成并显示 transcript_cached）"
      exit 0
      ;;
    failed)
      err=$(printf '%s' "$body" | sed -E 's/.*"error_message":"([^"]*)".*/\1/')
      echo "[test] ❌ 任务失败: $err"
      exit 1
      ;;
  esac
  sleep 5
done
