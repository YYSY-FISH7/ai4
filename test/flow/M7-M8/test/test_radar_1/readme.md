# 雷达链路逐级延时与误差分析（test_radar_1）

分析旧静态仿真下雷达链路 M1（聚类）/ M2（航迹）/ M3（导航指令）三级的：
- **逐级处理延时**（按扫描时刻对齐，比较各级发出时间）；
- **逐级算法误差**（各级预测位置 vs 该扫描时刻的目标机真值位置）。

## 快速使用

前置：**旧静态仿真 + 业务节点已在跑**（`start_mounted_radar.sh gui:=false` + `run_m7_m8.py`）。

```bash
cd /home/demo/桌面/ai4
source /opt/ros/noetic/setup.bash
source catkin_ws/devel/setup.bash
source data/radar/<run_dir>/connection.bash
/usr/bin/python3 test/flow/M7-M8/test/test_radar_1/python/analyze_radar_chain.py \
    --duration 120 --truth topic
```

脚本会**采集 2 分钟（墙钟）**，期间每 10 秒打印一次进度；采集结束后自动出 CSV 和三张图。

### 参数

| 参数 | 说明 | 默认 |
|---|---|---|
| `--duration` | 采集时长（墙钟秒） | 120 |
| `--truth` | 真值来源：`topic`（订阅真值）/ `formula`（8 字公式回算） | `topic` |
| `--out` | 输出目录 | 本目录（`test_radar_1/`） |

## 输出

| 文件 | 内容 |
|---|---|
| `log/radar_chain.csv` | 原始数据：扫描时刻、各层发出时间、各层位置、真值位置、逐级延时、逐级误差（3D + 分轴） |
| `image/delay_hist.png` | 各层处理延时分布直方图（3 个子图） |
| `image/error_timeline.png` | 各层算法误差随扫描时刻变化的折线图 |
| `image/trajectory.png` | x-y 平面三条轨迹：当前真值 / 扫描时刻真值 / M3 预测 |

## 原理

- 用「扫描时刻（数据源时刻，`header.stamp`）」分组，M1/M2/M3 的 `stamp` 相同才算**同一批数据**；
- 各级「发出时间」用接收时刻（`rospy.Time.now()`）近似；
- 处理延时：`M1 = t1 − 扫描时刻`，`M2 = t2 − t1`，`M3 = t3 − t2`；
- 算法误差 = 各级预测位置 − 该扫描时刻的真值位置（3D 欧氏距离 + 分轴 x/y/z）。
