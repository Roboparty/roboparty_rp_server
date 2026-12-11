#!/usr/bin/env bash

# RoboParty 软件快速停止
# 真正紧急情况请优先使用硬件急停。
#
# 可选环境变量：
#   RP_WORKSPACE_DIR : 推理工作区（含 install/setup.bash）
#   RP_ROBOT_USER    : 运行 inference 的用户（默认自动探测 robo / orangepi）
#   ROS_SETUP        : ROS 环境脚本路径（默认自动探测）

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "正在执行软件快速停止..."

# ---- ROS 环境（Jazzy 优先，兼容 Humble） ----
if [ -n "${ROS_SETUP:-}" ] && [ -f "${ROS_SETUP}" ]; then
    # shellcheck disable=SC1090
    source "${ROS_SETUP}"
else
    for candidate in \
        "/opt/ros/${ROS_DISTRO:-}/setup.bash" \
        "/opt/ros/jazzy/setup.bash" \
        "/opt/ros/humble/setup.bash"; do
        if [ -f "$candidate" ]; then
            # shellcheck disable=SC1090
            source "$candidate"
            break
        fi
    done
fi

# ---- 推理工作区 ----
WORKSPACE_DIR="${RP_WORKSPACE_DIR:-}"
if [ -z "$WORKSPACE_DIR" ]; then
    for candidate in \
        "$HOME/rp1_deploy" \
        "$HOME/atom01_deploy" \
        "/home/robo/rp1_deploy" \
        "/home/robo/atom01_deploy" \
        "/home/orangepi/roboparty_deploy" \
        "/home/orangepi/atom01_deploy" \
        "$SCRIPT_DIR/../../roboparty_deploy"; do
        if [ -f "$candidate/install/setup.bash" ]; then
            WORKSPACE_DIR="$candidate"
            break
        fi
    done
fi
if [ -n "$WORKSPACE_DIR" ] && [ -f "$WORKSPACE_DIR/install/setup.bash" ]; then
    # shellcheck disable=SC1090
    source "$WORKSPACE_DIR/install/setup.bash"
fi

# ---- 运行用户（用于清理 screen 会话） ----
RUN_USER="${RP_ROBOT_USER:-}"
if [ -z "$RUN_USER" ]; then
    for candidate in robo orangepi; do
        if id "$candidate" >/dev/null 2>&1; then
            RUN_USER="$candidate"
            break
        fi
    done
fi

# deinit_motors 内部会先停止推理，再向电机发送失能命令。
# 最多等待 1 秒，避免服务异常时阻塞。
if command -v ros2 >/dev/null 2>&1; then
    timeout 1s ros2 service call \
        /deinit_motors \
        std_srvs/srv/Trigger \
        '{}' >/dev/null 2>&1 || true
fi

# 立即关闭 start_robot.sh 创建的 screen 会话（screen 会话按 uid 隔离）。
if [ -n "$RUN_USER" ] && command -v screen >/dev/null 2>&1; then
    quit_session() {
        if [ "$(id -un)" = "$RUN_USER" ]; then
            screen -S "$1" -X quit >/dev/null 2>&1 || true
        elif [ "$(id -u)" -eq 0 ] && command -v runuser >/dev/null 2>&1; then
            runuser -u "$RUN_USER" -- screen -S "$1" -X quit >/dev/null 2>&1 || true
        fi
    }
    quit_session inference_session
    quit_session joy_session
fi

# 给退出信号极短的处理时间。
sleep 0.2

# 结束节点和 ros2 launch 父进程。
pkill -TERM -x inference_node >/dev/null 2>&1 || true
pkill -TERM -x joy_node >/dev/null 2>&1 || true
pkill -TERM -f '[r]os2 launch .*inference' >/dev/null 2>&1 || true
# 最新 deploy 的 isolated 模式由 realtime_run.py 管理；SIGTERM 让它进入
# 清理路径，守护进程会恢复 CPU 隔离并释放 /run/roboparty-realtime.lock。
# 不要对 realtime_run.py 使用 SIGKILL，否则守护进程也可能被一并杀掉。
pkill -TERM -f '[r]ealtime_run\.py' >/dev/null 2>&1 || true

sleep 0.3

# 对仍未退出的相关进程强制结束（不包含 realtime_run.py）。
pkill -KILL -x inference_node >/dev/null 2>&1 || true
pkill -KILL -x joy_node >/dev/null 2>&1 || true
pkill -KILL -f '[r]os2 launch .*inference' >/dev/null 2>&1 || true

# 等待实时隔离守护进程释放锁，避免紧接着启动时撞 25 秒锁等待。
if [ -e /run/roboparty-realtime.lock ] && command -v flock >/dev/null 2>&1; then
    released=no
    for _ in {1..50}; do
        if ( flock -n 9 9< /run/roboparty-realtime.lock ); then
            released=yes
            break
        fi
        sleep 0.2
    done
    [ "$released" = yes ] || echo "警告：实时隔离锁仍未释放，下一次启动可能等待" >&2
fi

# 非 root 只能向同 uid 的进程发信号；跨用户的进程杀不掉时不能让调用方以为
# "已停止"。僵尸进程等待父进程回收，不算存活。
# 0=仍在运行，1=已退出，2=无法确认（pgrep/ps 本身失败，不能当成已退出）。
any_target_alive() {
    local pids rc pid state
    pids=$(pgrep "$@")
    rc=$?
    case "$rc" in
        0) ;;
        1) return 1 ;;
        *) return 2 ;;
    esac
    for pid in $pids; do
        if ! state=$(ps -o stat= -p "$pid"); then
            # pgrep 与 ps 之间退出的进程是正常的；/proc 还在（例如无权发信号）
            # 就只能算"无法确认"。
            [ -d "/proc/$pid" ] && return 2
            continue
        fi
        state=$(printf '%s' "$state" | tr -d ' ')
        case "$state" in
            "" | Z*) ;;
            *) return 0 ;;
        esac
    done
    return 1
}

# 脚本会杀这些目标，就逐个确认；只验 inference_node 会让残留的 joy_node /
# launch 父进程被当成"已停止"。
process_state() {
    local rc
    any_target_alive -x inference_node; rc=$?
    [ "$rc" -eq 0 ] && return 0
    [ "$rc" -eq 2 ] && return 2
    any_target_alive -x joy_node; rc=$?
    [ "$rc" -eq 0 ] && return 0
    [ "$rc" -eq 2 ] && return 2
    any_target_alive -f '[r]ealtime_run\.py'; rc=$?
    [ "$rc" -eq 0 ] && return 0
    [ "$rc" -eq 2 ] && return 2
    any_target_alive -f '[r]os2 launch .*inference'; rc=$?
    [ "$rc" -eq 0 ] && return 0
    [ "$rc" -eq 2 ] && return 2
    return 1
}

for _ in {1..10}; do
    process_state
    [ $? -eq 1 ] && { echo "软件快速停止完成。"; exit 0; }
    sleep 0.2
done

process_state
case $? in
    0) echo "错误：仍有推理相关进程在运行（可能属于其他用户），请手动检查" >&2 ;;
    2) echo "错误：无法确认推理相关进程是否退出（pgrep/ps 失败）" >&2 ;;
    *) echo "软件快速停止完成。"; exit 0 ;;
esac
exit 1
