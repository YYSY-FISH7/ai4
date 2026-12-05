#!/usr/bin/env bash
# =============================================================================
# 一键启动 PX4 SITL 场景 + M7/M8 可视化（先停旧环境，再开新的）
#
# 用法（在仓库根或任意目录）：
#   bash test/flow/M7-M8/start_px4.sh                        # 雷达模式（默认）
#   bash test/flow/M7-M8/start_px4.sh --model-path <模型路径>  # 完整雷达+视觉
#   bash test/flow/M7-M8/start_px4.sh --gui                    # 开 Gazebo GUI
#
# 说明：
#   - 启动前先停掉已在运行的 PX4 场景，再启动一个全新实例；
#   - PX4 场景（px4_business.launch）已内置 M7/M8 及全部上游节点，本脚本不再单独起；
#   - 退出可视化窗口（q / Esc / Ctrl+C）后，脚本会停掉 PX4 场景。
# =============================================================================
set -euo pipefail

REPO="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)"
cd "$REPO"
export DISPLAY="${DISPLAY:-:0}"

MODE="radar-only"
MODEL_PATH=""
GUI_FLAG=""
while [ $# -gt 0 ]; do
  case "$1" in
    --model-path) MODEL_PATH="$2"; MODE="model"; shift ;;
    --radar-only) MODE="radar-only" ;;
    --gui) GUI_FLAG="--gui" ;;
    *) echo "未知参数: $1" >&2; exit 2 ;;
  esac
  shift
done

LOG_DIR="$REPO/test/flow/M7-M8/log"
mkdir -p "$LOG_DIR"

stop_scene() {
  pkill -f "start_px4_sitl.sh" 2>/dev/null || true
  pkill -f "px4_session.py" 2>/dev/null || true
  pkill -f "px4_flight.py" 2>/dev/null || true
  sleep 6
  # 降落清理较慢，超时后强杀
  pkill -9 -f "px4_session.py" 2>/dev/null || true
  pkill -9 -f "px4_flight.py" 2>/dev/null || true
  pkill -9 -f "gzserver" 2>/dev/null || true
  pkill -9 -f "bin/px4" 2>/dev/null || true
  pkill -9 -f "sitl_gazebo" 2>/dev/null || true
  sleep 3
}
trap 'echo; echo "[start_px4] 停止 PX4 场景..."; stop_scene' EXIT INT TERM

# ---- 0. 停掉已有 PX4 场景（若有）----
if pgrep -f "px4_session.py" >/dev/null 2>&1; then
  echo "[start_px4] 检测到已有 PX4 场景，先停止..."
  stop_scene
fi

# ---- 1. 记录旧 run 目录，用于区分新实例 ----
OLD_RUN="$(ls -td "$REPO"/data/px4_sitl/20*/ 2>/dev/null | head -1)"

# ---- 2. 启动全新 PX4 场景 ----
echo "[start_px4] 启动 PX4 场景（mode=$MODE${GUI_FLAG:+ gui}）..."
if [ "$MODE" = "model" ]; then
  nohup bash catkin_ws/src/uav_sim/scripts/start_px4_sitl.sh \
    --mode business --model-path "$MODEL_PATH" $GUI_FLAG \
    > "$LOG_DIR/px4_start.log" 2>&1 &
else
  nohup bash catkin_ws/src/uav_sim/scripts/start_px4_sitl.sh \
    --mode business --radar-only $GUI_FLAG \
    > "$LOG_DIR/px4_start.log" 2>&1 &
fi

# ---- 3. 等待新 run 目录生成 + 起飞进入 BUSINESS ----
echo "[start_px4] 等待场景就绪（PX4 启动 + 起飞约 60-180 秒）..."
RUN=""
for _ in $(seq 1 90); do
  RUN="$(ls -td "$REPO"/data/px4_sitl/20*/ 2>/dev/null | head -1)"
  if [ -n "$RUN" ] && [ "$RUN" != "$OLD_RUN" ] \
     && [ -f "$RUN/connection.bash" ] \
     && grep -q "BUSINESS" "$RUN/flight.log" 2>/dev/null; then
    break
  fi
  sleep 2
done
if [ -z "$RUN" ] || [ "$RUN" = "$OLD_RUN" ] || [ ! -f "$RUN/connection.bash" ]; then
  echo "[start_px4] 错误：场景未能就绪，请查看 $LOG_DIR/px4_start.log" >&2
  exit 1
fi
echo "[start_px4] 场景就绪: $RUN"

# ---- 4. source 环境 ----
source /opt/ros/noetic/setup.bash
source catkin_ws/devel/setup.bash
source "$RUN/connection.bash"

# ---- 5. 起可视化（前台，q/Esc/Ctrl+C 退出）----
echo "[start_px4] 启动 M7/M8 可视化 live_panel（q / Esc / Ctrl+C 退出）..."
/usr/bin/python3 test/flow/M7-M8/python/live_panel.py \
  --save "$REPO/test/flow/M7-M8/image/live_panel.png" \
  --csv  "$REPO/test/flow/M7-M8/log/timeline.csv"
