#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""雷达链路逐级延时与误差分析（M1 质心 / M2 航迹 / M3 指令）。

在旧静态仿真环境下运行，采集一段时间，按「扫描时刻（数据源时刻）」对齐
M1/M2/M3 三条链路的输出，并输出：

1. ``log/radar_chain.csv``：原始数据（扫描时刻、各层发出时间、各层预测位置、
   真值位置、逐级处理延时、逐级算法误差）；
2. ``image/delay_hist.png``：各层处理延时分布直方图；
3. ``image/error_timeline.png``：各层算法误差（左大图 + 右三个小图，坐标范围统一）；
4. ``image/trajectory_animation.gif``：x-y 平面四条轨迹的 2×2 动画（四宫格，带当前点箭头）；
5. ``image/trajectory_all.gif``：四条轨迹叠加的总图动画（各带当前点箭头）；
6. ``image/trajectory_interactive.html``：总图动画的可交互版本（滑块可拖动回退）。

用法（先由你在另一个终端启动旧静态仿真 + 业务节点）：:

    cd /home/demo/桌面/ai4
    source /opt/ros/noetic/setup.bash
    source catkin_ws/devel/setup.bash
    source data/radar/<run_dir>/connection.bash
    /usr/bin/python3 test/flow/M7-M8/test/test_radar_1/python/analyze_radar_chain.py \
        --duration 120 --truth topic

常用参数::

    --duration 120    采集时长（墙钟秒，默认 120 = 2 分钟）
    --truth topic     真值来源：topic（订阅 /target/ground_truth/pose，默认）
                                 formula（8 字轨迹公式回算）
    --out DIR         输出目录（默认本脚本所在目录的上一级）
"""
from __future__ import annotations

import argparse
import csv
import os
import threading
import time
from collections import defaultdict

import numpy as np
import rospy
from geometry_msgs.msg import PoseStamped
from mavros_msgs.msg import PositionTarget
from uav_tracking.msg import CentroidArray, TrackArray

import matplotlib
matplotlib.use("Agg")  # 无界面后端，纯出图
from matplotlib import font_manager

# 自动挑选系统里已有的中文字体，避免标题/图例里的中文变成方块
_CJK_FONT_CANDIDATES = (
    "Noto Sans CJK SC", "Noto Sans CJK JP", "Source Han Sans SC",
    "Source Han Sans CN", "WenQuanYi Micro Hei", "WenQuanYi Zen Hei",
    "Droid Sans Fallback", "AR PL UMing CN", "AR PL UKai CN",
    "SimHei", "Microsoft YaHei", "PingFang SC", "Heiti SC",
)
_installed_fonts = {f.name for f in font_manager.fontManager.ttflist}
for _name in _CJK_FONT_CANDIDATES:
    if _name in _installed_fonts:
        matplotlib.rcParams["font.family"] = "sans-serif"
        matplotlib.rcParams["font.sans-serif"] = [_name, "DejaVu Sans"]
        break
matplotlib.rcParams["axes.unicode_minus"] = False  # 负号正常显示

import matplotlib.pyplot as plt
import matplotlib.animation as animation
import matplotlib.gridspec as gridspec

# --- 话题 ---
TOPIC_CENTROID = "/radar/centroid"
TOPIC_TRACKS = "/radar/tracks"
TOPIC_CTRL = "/ctrl/radar"
TOPIC_TRUTH = "/target/ground_truth/pose"

# --- 8 字轨迹参数（figure_eight_target 默认值）---
FIG8_CX, FIG8_CY = 4.0, 0.0
FIG8_AX, FIG8_AY = 0.8, 0.9
FIG8_PERIOD = 12.0
FIG8_Z = 1.42


def fig8_position(t: float, epoch: float):
    """8 字轨迹公式：时刻 t、相位起点 epoch -> (x, y, z)。"""
    phase = 2.0 * np.pi * (t - epoch) / FIG8_PERIOD
    x = FIG8_CX + FIG8_AX * np.sin(phase)
    y = FIG8_CY + FIG8_AY * np.sin(2.0 * phase)
    return x, y, FIG8_Z


def dist3d(a, b):
    """三维欧氏距离。"""
    return float(np.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2))


class ChainAnalyzer:
    """订阅 M1/M2/M3 + 真值，按扫描时刻分组采集，然后离线分析出图。"""

    def __init__(self, args):
        self.args = args
        self.lock = threading.Lock()
        self.wall_start = time.monotonic()
        self.t0_ros = rospy.Time.now().to_sec()  # 动画横轴的时间原点（ros time 秒）

        # 按扫描时刻分组：scan_key -> {"t1","m1_pos","t2","m2_pos","t3","m3_pos"}
        self.by_scan = defaultdict(dict)
        self.truths = []  # (stamp, x, y, z)
        self.counts = {"centroid": 0, "tracks": 0, "ctrl": 0, "truth": 0}

        rospy.Subscriber(TOPIC_CENTROID, CentroidArray, self.on_centroid, queue_size=50)
        rospy.Subscriber(TOPIC_TRACKS, TrackArray, self.on_tracks, queue_size=50)
        rospy.Subscriber(TOPIC_CTRL, PositionTarget, self.on_ctrl, queue_size=50)
        rospy.Subscriber(TOPIC_TRUTH, PoseStamped, self.on_truth, queue_size=200)

    # ---- 回调：只采集，不分析 ----
    @staticmethod
    def _key(stamp: float) -> float:
        """扫描时刻近似 key（毫秒精度，避免浮点往返误差）。"""
        return round(stamp, 3)

    def on_centroid(self, msg):
        now = rospy.Time.now().to_sec()
        with self.lock:
            self.counts["centroid"] += 1
            for c in msg.centroids:  # 取第一个质心
                T = self._key(c.header.stamp.to_sec())
                self.by_scan[T]["t1"] = now
                self.by_scan[T]["m1_pos"] = (c.point.x, c.point.y, c.point.z)
                break

    def on_tracks(self, msg):
        now = rospy.Time.now().to_sec()
        with self.lock:
            self.counts["tracks"] += 1
            for t in msg.tracks:  # 取第一条航迹
                T = self._key(t.stamp.to_sec())
                self.by_scan[T]["t2"] = now
                self.by_scan[T]["m2_pos"] = (t.position[0], t.position[1], t.position[2])
                break

    def on_ctrl(self, msg):
        now = rospy.Time.now().to_sec()
        with self.lock:
            self.counts["ctrl"] += 1
            T = self._key(msg.header.stamp.to_sec())
            self.by_scan[T]["t3"] = now
            self.by_scan[T]["m3_pos"] = (msg.position.x, msg.position.y, msg.position.z)

    def on_truth(self, msg):
        with self.lock:
            self.counts["truth"] += 1
            self.truths.append((msg.header.stamp.to_sec(),
                                msg.pose.position.x, msg.pose.position.y, msg.pose.position.z))

    # ---- 真值获取 ----
    def infer_epoch(self) -> float:
        """从真值反推 8 字轨迹相位起点 epoch。"""
        if not self.truths:
            return 0.0
        t, x, y, _ = self.truths[0]
        sx = np.clip((x - FIG8_CX) / FIG8_AX, -1.0, 1.0)
        sy = np.clip((y - FIG8_CY) / FIG8_AY, -1.0, 1.0)
        phase = np.arcsin(sx)
        for cand in (phase, np.pi - phase):
            if abs(np.sin(2.0 * cand) - sy) < 0.2:
                return t - cand * FIG8_PERIOD / (2.0 * np.pi)
        return t - phase * FIG8_PERIOD / (2.0 * np.pi)

    def truth_at(self, t: float, epoch: float):
        """获取时刻 t 的真值位置 (x, y, z)；无数据返回 None。"""
        if self.args.truth == "formula":
            return fig8_position(t, epoch)
        if not self.truths:
            return None
        stamps = np.array([r[0] for r in self.truths])
        idx = int(np.argmin(np.abs(stamps - t)))
        r = self.truths[idx]
        return (float(r[1]), float(r[2]), float(r[3]))

    # ---- 采集主循环 ----
    def collect(self):
        """采集 duration 秒（墙钟），期间打印进度。"""
        duration = self.args.duration
        rospy.loginfo("[analyze] 开始采集，时长 %d 秒（墙钟）", duration)
        print("[analyze] 订阅话题：%s / %s / %s / %s" %
              (TOPIC_CENTROID, TOPIC_TRACKS, TOPIC_CTRL, TOPIC_TRUTH), flush=True)
        print("[analyze] 真值来源：%s" % self.args.truth, flush=True)
        next_report = 10.0
        while time.monotonic() - self.wall_start < duration and not rospy.is_shutdown():
            time.sleep(0.2)
            elapsed = time.monotonic() - self.wall_start
            if elapsed >= next_report:
                with self.lock:
                    c = dict(self.counts)
                print("[analyze] 已采集 %3.0fs | centroid=%d tracks=%d ctrl=%d truth=%d" %
                      (elapsed, c["centroid"], c["tracks"], c["ctrl"], c["truth"]), flush=True)
                next_report += 10.0

    # ---- 分析 + 出图 ----
    def analyze(self, out_dir):
        with self.lock:
            by_scan = {k: dict(v) for k, v in self.by_scan.items()}
            truths = list(self.truths)
        epoch = self.infer_epoch()

        # 整理有效批次：M1/M2/M3 三级都有数据 + 有真值
        rows = []
        for T in sorted(by_scan):
            d = by_scan[T]
            if not all(k in d for k in ("t1", "m1_pos", "t2", "m2_pos", "t3", "m3_pos")):
                continue
            truth = self.truth_at(T, epoch)
            if truth is None:
                continue
            m1, m2, m3 = d["m1_pos"], d["m2_pos"], d["m3_pos"]
            rows.append({
                "scan": T,
                "t1": d["t1"], "t2": d["t2"], "t3": d["t3"],
                "m1": m1, "m2": m2, "m3": m3, "truth": truth,
                "delay1": d["t1"] - T,
                "delay2": d["t2"] - d["t1"],
                "delay3": d["t3"] - d["t2"],
                "err1_3d": dist3d(m1, truth),
                "err2_3d": dist3d(m2, truth),
                "err3_3d": dist3d(m3, truth),
            })

        if not rows:
            print("[analyze] 错误：没有采集到任何有效批次（M1/M2/M3 三级完整 + 有真值）。", flush=True)
            print("[analyze] 请确认旧静态仿真 + 业务节点（tracker/navigator）已启动，且雷达链有数据。", flush=True)
            return

        n = len(rows)
        print("[analyze] 采集完成：有效批次 %d 个（三级完整 + 有真值）" % n, flush=True)

        # 统计各层延时
        d1 = np.array([r["delay1"] for r in rows])
        d2 = np.array([r["delay2"] for r in rows])
        d3 = np.array([r["delay3"] for r in rows])
        print("[analyze] M1 处理延时  均值=%.3fs 中位数=%.3fs" % (d1.mean(), np.median(d1)), flush=True)
        print("[analyze] M2 处理延时  均值=%.3fs 中位数=%.3fs" % (d2.mean(), np.median(d2)), flush=True)
        print("[analyze] M3 处理延时  均值=%.3fs 中位数=%.3fs" % (d3.mean(), np.median(d3)), flush=True)
        e1 = np.array([r["err1_3d"] for r in rows])
        e2 = np.array([r["err2_3d"] for r in rows])
        e3 = np.array([r["err3_3d"] for r in rows])
        print("[analyze] M1 误差3D    均值=%.3fm 中位数=%.3fm" % (e1.mean(), np.median(e1)), flush=True)
        print("[analyze] M2 误差3D    均值=%.3fm 中位数=%.3fm" % (e2.mean(), np.median(e2)), flush=True)
        print("[analyze] M3 误差3D    均值=%.3fm 中位数=%.3fm" % (e3.mean(), np.median(e3)), flush=True)

        # 1) CSV
        csv_path = os.path.join(out_dir, "log", "radar_chain.csv")
        os.makedirs(os.path.dirname(csv_path), exist_ok=True)
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["scan_stamp",
                        "m1_pub_time", "m2_pub_time", "m3_pub_time",
                        "m1_x", "m1_y", "m1_z",
                        "m2_x", "m2_y", "m2_z",
                        "m3_x", "m3_y", "m3_z",
                        "truth_x", "truth_y", "truth_z",
                        "m1_delay", "m2_delay", "m3_delay",
                        "m1_err_3d", "m2_err_3d", "m3_err_3d",
                        "m1_err_x", "m1_err_y", "m1_err_z",
                        "m2_err_x", "m2_err_y", "m2_err_z",
                        "m3_err_x", "m3_err_y", "m3_err_z"])
            for r in rows:
                m1, m2, m3, tr = r["m1"], r["m2"], r["m3"], r["truth"]
                w.writerow([r["scan"],
                            r["t1"], r["t2"], r["t3"],
                            *m1, *m2, *m3, *tr,
                            r["delay1"], r["delay2"], r["delay3"],
                            r["err1_3d"], r["err2_3d"], r["err3_3d"],
                            m1[0]-tr[0], m1[1]-tr[1], m1[2]-tr[2],
                            m2[0]-tr[0], m2[1]-tr[1], m2[2]-tr[2],
                            m3[0]-tr[0], m3[1]-tr[1], m3[2]-tr[2]])
        print("[analyze] 已写 CSV：%s" % csv_path, flush=True)

        img_dir = os.path.join(out_dir, "image")
        os.makedirs(img_dir, exist_ok=True)

        # 2) 图1：各层处理延时直方图
        fig, axes = plt.subplots(1, 3, figsize=(15, 4))
        for ax, data, name in ((axes[0], d1, "M1 (cluster)"),
                               (axes[1], d2, "M2 (tracker)"),
                               (axes[2], d3, "M3 (navigator)")):
            ax.hist(data, bins=30, alpha=0.7, color="steelblue", edgecolor="black")
            ax.set_title("%s 处理延时分布" % name)
            ax.set_xlabel("延时 (s)")
            ax.set_ylabel("频次")
            ax.axvline(np.median(data), color="red", linestyle="--", label="中位数")
            ax.legend()
        fig.suptitle("雷达链路各层处理延时分布")
        fig.tight_layout()
        fig.savefig(os.path.join(img_dir, "delay_hist.png"), dpi=120)
        plt.close(fig)
        print("[analyze] 已出图：%s" % os.path.join(img_dir, "delay_hist.png"), flush=True)

        # 3) 图2：各层算法误差（左大图三条 + 右三个小图各一条，坐标范围统一）
        scans = np.array([r["scan"] for r in rows])
        series = (("M1 (质心)", e1, "tab:blue"),
                  ("M2 (航迹)", e2, "tab:orange"),
                  ("M3 (指令)", e3, "tab:green"))
        all_err = np.concatenate((e1, e2, e3))
        x_lo, x_hi = float(scans.min()), float(scans.max())
        y_lo = max(0.0, float(all_err.min()) - 0.02)
        y_hi = float(all_err.max()) + 0.02

        fig = plt.figure(figsize=(17, 5))
        gs = gridspec.GridSpec(1, 4, width_ratios=[2.4, 1, 1, 1])
        ax_all = fig.add_subplot(gs[0, 0])
        for name, data, color in series:
            ax_all.plot(scans, data, label=name, color=color, alpha=0.85, linewidth=1)
        ax_all.set_title("三层总览")
        ax_all.legend(fontsize=8, loc="lower right")
        for i, (name, data, color) in enumerate(series, start=1):
            ax = fig.add_subplot(gs[0, i])
            ax.plot(scans, data, color=color, linewidth=1)
            ax.set_title(name)
        for ax in fig.axes:
            ax.set_xlabel("扫描时刻 (s)")
            ax.set_ylabel("算法误差 3D (m)")
            ax.set_xlim(x_lo, x_hi)
            ax.set_ylim(y_lo, y_hi)
            ax.grid(True, alpha=0.3)
        fig.suptitle("各层算法误差随扫描时刻变化")
        fig.tight_layout(rect=[0, 0, 1, 0.92])
        fig.savefig(os.path.join(img_dir, "error_timeline.png"), dpi=120)
        plt.close(fig)
        print("[analyze] 已出图：%s" % os.path.join(img_dir, "error_timeline.png"), flush=True)

        # 4) 图3：x-y 平面四条轨迹动画（2×2 四宫格 + 总图 + 可交互 HTML）
        median_delay = float(np.median(d1 + d2 + d3))
        t0 = self.t0_ros

        def _sort_by_time(t, x, y):
            t, x, y = np.asarray(t), np.asarray(x), np.asarray(y)
            order = np.argsort(t)
            return t[order], x[order], y[order]

        # 当前真值轨迹：按处理时间（真值消息时间戳）
        if truths:
            tr = np.array(truths)
            cur_t, cur_x, cur_y = _sort_by_time(tr[:, 0] - t0, tr[:, 1], tr[:, 2])
        else:
            cur_t, cur_x, cur_y = _sort_by_time(
                [r["t3"] - t0 for r in rows],
                [r["truth"][0] for r in rows], [r["truth"][1] for r in rows])

        # 扫描时刻真值轨迹：按扫描时刻（= 处理时间 - 总延时中位数）
        scan_t, scan_tx, scan_ty = _sort_by_time(
            scans - t0,
            [self.truth_at(r["scan"], epoch)[0] for r in rows],
            [self.truth_at(r["scan"], epoch)[1] for r in rows])

        # M3 预测轨迹：按处理时间 t3
        m3_t, m3_x, m3_y = _sort_by_time(
            [r["t3"] - t0 for r in rows],
            [r["m3"][0] for r in rows], [r["m3"][1] for r in rows])

        # 扫描时刻对应的计算结果轨迹：M3 位置放在扫描时刻的时间轴上
        calc_t, calc_x, calc_y = scan_t, m3_x, m3_y

        all_t = np.concatenate((cur_t, scan_t, m3_t))
        t_min, t_max = float(all_t.min()), float(all_t.max())
        all_x = np.concatenate((cur_x, scan_tx, m3_x))
        all_y = np.concatenate((cur_y, scan_ty, m3_y))
        x_pad = max(0.1, (all_x.max() - all_x.min()) * 0.05)
        y_pad = max(0.1, (all_y.max() - all_y.min()) * 0.05)
        x_lo, x_hi = all_x.min() - x_pad, all_x.max() + x_pad
        y_lo, y_hi = all_y.min() - y_pad, all_y.max() + y_pad

        n_frames = 120
        frame_times = np.linspace(t_min, t_max, n_frames)

        def _title(tau):
            return "x-y 平面轨迹动画（t = %.1f s，总延时中位数 %.3fs）" % (tau, median_delay)

        curve_specs = (
            ("当前真值轨迹（处理时间）", cur_t, cur_x, cur_y, "gray"),
            ("扫描时刻真值轨迹（扫描时间）", scan_t, scan_tx, scan_ty, "green"),
            ("M3 预测轨迹（处理时间）", m3_t, m3_x, m3_y, "red"),
            ("扫描时刻计算结果轨迹（扫描时间）", calc_t, calc_x, calc_y, "orange"),
        )

        def _apply(items, tau):
            """把曲线截到 tau，并把箭头移到当前点。"""
            artists = []
            for line, arrow, t, x, y in items:
                if t.size == 0 or tau < t[0]:
                    line.set_data([], [])
                    arrow.set_data([], [])
                else:
                    idx = int(np.searchsorted(t, tau, side="right"))
                    line.set_data(x[:idx], y[:idx])
                    if idx > 0:
                        arrow.set_data([x[idx - 1]], [y[idx - 1]])
                    else:
                        arrow.set_data([], [])
                artists.extend((line, arrow))
            return artists

        # 4a) 2×2 四宫格 GIF：每格一条曲线 + 当前点箭头
        fig, axes = plt.subplots(2, 2, figsize=(9, 8))
        grid_items = []
        for ax, (name, t, x, y, color) in zip(axes.flat, curve_specs):
            line, = ax.plot([], [], color=color, linewidth=1.2)
            arrow, = ax.plot([], [], marker=">", markersize=9, color=color,
                             linestyle="None", markeredgecolor="black", markeredgewidth=0.4)
            ax.set_title(name, fontsize=10)
            ax.set_xlabel("x (m)")
            ax.set_ylabel("y (m)")
            ax.set_xlim(x_lo, x_hi)
            ax.set_ylim(y_lo, y_hi)
            ax.set_aspect("equal", adjustable="box")
            ax.grid(True, alpha=0.3)
            grid_items.append((line, arrow, t, x, y))
        grid_time_text = fig.suptitle(_title(t_min), fontsize=12)
        fig.subplots_adjust(top=0.90, hspace=0.30, wspace=0.25)

        def _update_grid(frame):
            tau = frame_times[frame]
            grid_time_text.set_text(_title(tau))
            return [grid_time_text] + _apply(grid_items, tau)

        anim_grid = animation.FuncAnimation(fig, _update_grid, frames=n_frames,
                                            interval=80, blit=False, repeat=False)
        gif_path = os.path.join(img_dir, "trajectory_animation.gif")
        anim_grid.save(gif_path, writer="pillow", fps=12, dpi=100)
        plt.close(fig)
        print("[analyze] 已出图：%s" % gif_path, flush=True)

        # 4b) 总图：四条曲线叠加 + 四个箭头，GIF 和可交互 HTML 共用
        def _make_total_anim():
            fig, ax = plt.subplots(figsize=(9, 8))
            items = []
            for name, t, x, y, color in curve_specs:
                line, = ax.plot([], [], color=color, linewidth=1.2, label=name)
                arrow, = ax.plot([], [], marker=">", markersize=10, color=color,
                                 linestyle="None", markeredgecolor="black", markeredgewidth=0.5)
                items.append((line, arrow, t, x, y))
            ax.set_xlim(x_lo, x_hi)
            ax.set_ylim(y_lo, y_hi)
            ax.set_aspect("equal", adjustable="box")
            ax.set_xlabel("x (m)")
            ax.set_ylabel("y (m)")
            ax.grid(True, alpha=0.3)
            ax.legend(loc="upper right", fontsize=9)
            txt = fig.suptitle(_title(t_min), fontsize=12)
            fig.subplots_adjust(top=0.90)

            def _update(frame):
                tau = frame_times[frame]
                txt.set_text(_title(tau))
                return [txt] + _apply(items, tau)

            return fig, animation.FuncAnimation(
                fig, _update, frames=n_frames, interval=80, blit=False, repeat=False)

        fig, anim_total = _make_total_anim()
        gif_path = os.path.join(img_dir, "trajectory_all.gif")
        anim_total.save(gif_path, writer="pillow", fps=12, dpi=100)
        plt.close(fig)
        print("[analyze] 已出图：%s" % gif_path, flush=True)

        fig, anim_total = _make_total_anim()
        html_path = os.path.join(img_dir, "trajectory_interactive.html")
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(anim_total.to_jshtml())
        plt.close(fig)
        print("[analyze] 已出图：%s" % html_path, flush=True)

        print("[analyze] 全部完成。", flush=True)


def parse_args():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--duration", type=float, default=120.0,
                        help="采集时长（墙钟秒，默认 120 = 2 分钟）")
    parser.add_argument("--truth", choices=("topic", "formula"), default="topic",
                        help="真值来源：topic=订阅 /target/ground_truth/pose（默认）；formula=8 字公式回算")
    parser.add_argument("--out", default="",
                        help="输出目录（默认本脚本所在目录的上一级）")
    return parser.parse_args()


def main():
    args = parse_args()
    rospy.init_node("radar_chain_analyzer", anonymous=True, disable_signals=False)
    out_dir = args.out or os.path.abspath(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    analyzer = ChainAnalyzer(args)
    # 回调放独立线程，避免采集循环阻塞订阅
    threading.Thread(target=rospy.spin, daemon=True).start()
    try:
        analyzer.collect()
    except KeyboardInterrupt:
        print("[analyze] 收到 Ctrl+C，提前结束采集。", flush=True)
    analyzer.analyze(out_dir)


if __name__ == "__main__":
    main()
