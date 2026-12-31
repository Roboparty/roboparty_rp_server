# RoboParty RP Server

中文 | [English](README.md)

面向 RK3588 机器人的 Protobuf（`roboparty.v1`）网关，提供带鉴权的
WebSocket/HTTP 控制与遥测。代码和配置是唯一真源，本 README 只做入口索引。

前端 UI：[Roboparty/roboparty_example](https://github.com/Roboparty/roboparty_example)

## 架构

```
proto/                    roboparty.v1 协议契约（IDL，唯一真源）
src/rp_server/protocol/   生成的绑定、编解码、命令处理器
src/rp_server/transport/  HTTP / WS / 串口 / 蓝牙 / UDP 传输
src/rp_server/drivers/    电机 / IMU / 手柄 / 策略驱动
```

所有消息都是 `roboparty.v1.Envelope`。绑定由 `scripts/gen_proto.sh` 从
`proto/` 生成并提交；CI 检查生成结果是否漂移。

## 去哪里看

| 主题 | 真源 |
|------|------|
| 协议契约 | `proto/roboparty/v1/` |
| HTTP / WS 接口与鉴权 | `src/rp_server/transport/http/`、`src/rp_server/transport/ws/` |
| 命令处理、控制租约 | `src/rp_server/protocol/` |
| 运行配置 | `config/server.yaml` |
| 服务与环境变量 | `etc/systemd/system/`、`etc/default/rp-server` |
| 打包 | `debian/` |
| 脚本 | `scripts/`（用法看 `--help`） |
| 测试 | `tests/` |

## 快速开始（mock 模式）

```bash
scripts/dev_run.sh --mock --port 9000
```

## 构建与安装（deb）

```bash
dpkg-buildpackage -us -uc -b
sudo dpkg -i ../roboparty-rp-server_*.deb
```

## 部署

### 服务管理

```bash
systemctl status rp-server rp-priv
journalctl -u rp-server -f
journalctl -u rp-priv -f
systemctl restart rp-server rp-priv
```

`postinst` 会启用并启动 `rp-server.service`。`rp-priv.service` 以 root 运行并持有
`/run/roboparty/rp-priv.sock`（`root:robo 0660`）；`rp-server` 以 `User=robo` 运行，
通过该本机 Unix socket 调用它。AP 配置写入 `/etc/roboparty/robopi-wifi-ap`，
由 `robopi-wifi-ap.service` 应用；station 操作走 `wlan0` 上的 NetworkManager。

### 环境变量（`/etc/default/rp-server`）

密钥放在 `/etc/rp-server/rp-server.env`（0600），不要写进模板。

| 变量 | 含义 |
|------|------|
| `RP_HOST` / `RP_PORT` | 监听地址（默认 `0.0.0.0:9000`） |
| `RP_LOG_LEVEL` | 日志级别（CLI > env > `server.yaml`） |
| `RP_LOG_DIR` | 日志/遥测分段/spool 目录（默认 `StateDirectory/logs`） |
| `RP_ROBOT_CONFIG` | 机器人 YAML，默认在 `$ROBOOS_PREFIX/share/roboparty_inference` 下 |
| `RP_SERVER_CONFIG` | 配置 YAML，默认在 `$ROBOOS_PREFIX/share/roboparty-rp-server` 下 |
| `RP_STOP_SCRIPT` | 软件停止脚本路径 |
| `RP_SERVICE_TOKEN` | 原生 WS/HTTP 的 Bearer token（至少 32 字符） |
| `RP_DEVICE_KEY` | 每台机器人独立的 Ed25519 密钥（默认 `/etc/rp-server/auth/device.key`） |
| `RP_PRIV_SOCKET` | `rp-priv` Unix socket（默认 `/run/roboparty/rp-priv.sock`） |
| `RP_VIRTUAL_JOY`、`RP_JOY_UDP_PORT`、`RP_IMU_UDP_PORT` | 手柄/IMU 桥接端口 |
| `RP_ROS_BRIDGE_SOCKET` | `rp-ros-bridge` 共用的 Unix socket |
| `JOY_SOURCE` | `start_robot.sh` 的手柄来源：`physical` 或 `app` |

### 配置要点（`config/server.yaml`）

- `server.mock`：生产环境必须为 `false`。
- `hardware.required`：默认 `["motors", "imu"]`；在 `telemetry.imu_source: ros`
  模式下只要求电机。`rp-ros-bridge.service` 订阅 `/imu`，把姿态与角速度转发到
  `127.0.0.1:9124`；`hardware.imu` 反映最近收到的数据包，静默 1 秒后过期。
  只有 rp_server 独占 IMU 时才选 `hardware`。记录之后，`imu_ws_hz` /
  `battery_ws_hz` 限制 WebSocket 输出频率。
- `robot.launch_cmd`：推理启动命令（`{policy}` 替换为校验过的
  `PolicyCommand.name`）；`robot.auto_start_policy` 每次开机启动一次推理（留空
  关闭），也是未指定策略时的兜底。
- `route.*`：手柄轮询/去抖、桥读取的路由标志文件与设备路径（留空自动扫描）。
- `wifi.priv_socket`：可选的 `rp-priv` socket 覆盖。
- `tls.enabled`：WSS/TLS，证书/密钥在 `/etc/rp-server/auth/`（缺失时首次启动
  自动生成自签证书）。
- `logging`：`rp_server.log` / `packets.log` 按天轮转（保留 `backup_count` 天）；
  `policy.log` 由 `/etc/logrotate.d/roboparty-rp-server` 轮转，该规则写死了默认
  `StateDirectory` 路径，自定义 `RP_LOG_DIR` 时需要同步改规则。

### RDK X5（D-Robotics）部署

X5 使用 `~/atom01_deploy` 下的 ROS 2 colcon 工作区。把 `RP_ROBOT_CONFIG` 指向
工作区配置后再安装 deb 包。

- 把 pybind 模块软链进 `dist-packages`。
- X5 没有 BMS —— 设置 `hardware.required: ["motors", "imu"]`。
- `python3-evdev` 用官方 deb 安装，不要 pip install。
- `rp_server` 与 `start_robot.sh` 竞争 CAN 总线，同一时间只能跑一个。
- `rp-server` 以 `robo` 运行，CAN 读探测需要 `CAP_NET_RAW`，CAN 线程需要
  `LimitRTPRIO` / `LimitMEMLOCK`；`/etc/rp-server/auth` 必须归 `robo` 所有
  （`debian/postinst` 在安装/升级时修正）。

### 自检

- [ ] `systemctl is-active rp-server` → `active`
- [ ] 健康检查接口可访问，真实连接能收到遥测

## 测试

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 -m pytest -p pytest_asyncio.plugin tests/ -q
```

## 许可证

GPL-3.0，见 [LICENSE](LICENSE)。
