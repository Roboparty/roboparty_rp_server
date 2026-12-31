# RoboParty RP Server

[中文版](README_cn.md) | English

Protobuf (`roboparty.v1`) gateway for RK3588 robots with authenticated
WebSocket/HTTP control and telemetry. Source code and configuration are the
source of truth; this README is only a map.

Frontend UI: [Roboparty/roboparty_example](https://github.com/Roboparty/roboparty_example)

## Architecture

```
proto/                    roboparty.v1 contract (IDL, source of truth)
src/rp_server/protocol/   generated bindings, codec, command handler
src/rp_server/transport/  HTTP / WS / serial / Bluetooth / UDP transports
src/rp_server/drivers/    motors / IMU / joystick / policy drivers
```

Every message is a `roboparty.v1.Envelope`. Bindings are generated from
`proto/` by `scripts/gen_proto.sh` and committed; CI fails on drift.

## Where to Look

| Topic | Source of truth |
|-------|-----------------|
| Protocol contract | `proto/roboparty/v1/` |
| HTTP / WS APIs and auth | `src/rp_server/transport/http/`, `src/rp_server/transport/ws/` |
| Command handling, control lease | `src/rp_server/protocol/` |
| Runtime configuration | `config/server.yaml` |
| Services and environment | `etc/systemd/system/`, `etc/default/rp-server` |
| Packaging | `debian/` |
| Scripts | `scripts/` (run with `--help`) |
| Tests | `tests/` |

## Quick Start (mock mode)

```bash
scripts/dev_run.sh --mock --port 9000
```

## Build and Install (deb)

```bash
dpkg-buildpackage -us -uc -b
sudo dpkg -i ../roboparty-rp-server_*.deb
```

## Deployment

### Service Management

```bash
systemctl status rp-server rp-priv
journalctl -u rp-server -f
journalctl -u rp-priv -f
systemctl restart rp-server rp-priv
```

`postinst` enables and starts `rp-server.service`. `rp-priv.service` runs as root
and owns `/run/roboparty/rp-priv.sock` (`root:robo 0660`); `rp-server` runs as
`User=robo` and calls it over that local Unix socket. AP configuration is written
to `/etc/roboparty/robopi-wifi-ap` and applied by `robopi-wifi-ap.service`;
station operations use NetworkManager on `wlan0`.

### Environment Variables (`/etc/default/rp-server`)

Secrets belong in `/etc/rp-server/rp-server.env` (0600), not in the template.

| Variable | Meaning |
|----------|---------|
| `RP_HOST` / `RP_PORT` | Listen address (default `0.0.0.0:9000`) |
| `RP_LOG_LEVEL` | Logging level (CLI > env > `server.yaml`) |
| `RP_LOG_DIR` | Log/segment/spool directory (default `StateDirectory/logs`) |
| `RP_ROBOT_CONFIG` | Robot YAML, defaults under `$ROBOOS_PREFIX/share/roboparty_inference` |
| `RP_SERVER_CONFIG` | Config YAML, defaults under `$ROBOOS_PREFIX/share/roboparty-rp-server` |
| `RP_STOP_SCRIPT` | Software-stop script path |
| `RP_SERVICE_TOKEN` | Native WS/HTTP Bearer token (>= 32 chars) |
| `RP_DEVICE_KEY` | Per-robot Ed25519 key (default `/etc/rp-server/auth/device.key`) |
| `RP_PRIV_SOCKET` | `rp-priv` Unix socket (default `/run/roboparty/rp-priv.sock`) |
| `RP_VIRTUAL_JOY`, `RP_JOY_UDP_PORT`, `RP_IMU_UDP_PORT` | Joystick/IMU bridge ports |
| `RP_ROS_BRIDGE_SOCKET` | Shared Unix socket for `rp-ros-bridge` |
| `JOY_SOURCE` | Joystick source for `start_robot.sh`: `physical` or `app` |

### Config Notes (`config/server.yaml`)

- `server.mock`: must be `false` in production.
- `hardware.required`: defaults to `["motors", "imu"]`; in `telemetry.imu_source: ros`
  mode only motors are required. `rp-ros-bridge.service` subscribes to `/imu` and
  forwards orientation/angular velocity to `127.0.0.1:9124`; `hardware.imu`
  reflects recent packets and expires after 1 s of silence. Only select
  `hardware` where rp_server has exclusive IMU access. `imu_ws_hz` /
  `battery_ws_hz` limit WebSocket output after recording.
- `robot.launch_cmd`: inference launch command (`{policy}` is replaced by the
  validated `PolicyCommand.name`); `robot.auto_start_policy` starts inference
  once per boot (empty disables it) and is the fallback for unnamed policy starts.
- `route.*`: gamepad poll/debounce, route flag read by the bridge, and device
  path (empty for auto-scan).
- `wifi.priv_socket`: optional override of the `rp-priv` socket.
- `tls.enabled`: WSS/TLS with cert/key under `/etc/rp-server/auth/` (self-signed
  generated on first start if missing).
- `logging`: `rp_server.log` / `packets.log` rotate daily (`backup_count` days);
  `policy.log` is rotated by `/etc/logrotate.d/roboparty-rp-server`, which
  hard-codes the default `StateDirectory` path — a custom `RP_LOG_DIR` needs
  that rule updated too.

### RDK X5 (D-Robotics) Deployment

X5 uses the ROS 2 colcon workspace under `~/atom01_deploy`. Point
`RP_ROBOT_CONFIG` at the workspace config, then install the deb package.

- Symlink pybind modules into `dist-packages`.
- X5 has no BMS — set `hardware.required: ["motors", "imu"]`.
- Install `python3-evdev` from the official deb; do NOT pip install.
- `rp_server` and `start_robot.sh` compete for the CAN bus — run only one at a time.
- `rp-server` runs as `robo` and needs `CAP_NET_RAW` for CAN read probing plus
  `LimitRTPRIO` / `LimitMEMLOCK` for CAN threads; `/etc/rp-server/auth` must be
  owned by `robo` (`debian/postinst` fixes it on install/upgrade).

### Self-Check

- [ ] `systemctl is-active rp-server` → `active`
- [ ] Health endpoint answers and telemetry arrives on the live connection

## Tests

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 -m pytest -p pytest_asyncio.plugin tests/ -q
```

## License

GPL-3.0, see [LICENSE](LICENSE).
