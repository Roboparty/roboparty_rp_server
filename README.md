# RoboParty RP Server

Protobuf (`roboparty.v1`) gateway for RK3588 with authenticated WebSocket control.
Legacy UDP / Bluetooth and direct CAN gamepad implementations remain in source
but cannot be enabled until they support shared control ownership. Serial is
opt-in and uses the same control lease as WebSocket clients.

> **Frontend UI moved to [Roboparty/roboparty_example](https://github.com/Roboparty/roboparty_example)**

---

## Architecture

```
proto/       roboparty.v1 contract (source of truth)   ← IDL
protocol/    generated bindings + codec + handler      ← core abstraction
transport/   WS / HTTP / Serial / Bluetooth / UDP      ← five transport channels
drivers/     motors / imu / joy / policy               ← hardware drivers
```

### Data Flow

```
App / native clients -> WS authentication -> control lease -> CommandHandler -> drivers
```

Every message is a `roboparty.v1.Envelope`. Bindings are generated from
`proto/` via `scripts/gen_proto.sh` (requires `python3-protobuf` 4.21.12 on the
board, `grpcio-tools` on the build host). The generated bindings under
`src/rp_server/protocol/gen/` are committed; CI
(`.github/workflows/proto.yml`) regenerates them and fails on drift.

---

## REST API

| Method | Path | Description |
|--------|------|-------------|
| GET | `/health` | Health check + hardware status |
| GET | `/identity` | Minimal public handshake view: `server`, `protocolVersion`, `features`, `spkiSha256`, `tlsSpkiSha256`, `tlsEnabled` (no SN/keys/model) |
| GET | `/public/about` | Unauthenticated limited robot about view (untrusted display data): `server`, `serverVersion`, `protocolVersion`, `features`, `model` |
| GET | `/api/about` | Authenticated full about view (`read` token): identity/software SN, public key fingerprints, deb package versions (`roboparty-*` / `robopi-*` via `dpkg-query`), hardware status, optional firmware version and product profile |
| GET | `/api/wifi/status` | Robot Wi-Fi status (`read`): station + AP + naming metadata from `rp-priv` |
| POST | `/api/wifi/scan` | Rescan robot `wlan0` Wi-Fi list (`control`) |
| POST | `/api/wifi/station/connect` | Connect robot `wlan0` to `{ssid, password?}` (`control`) |
| POST | `/api/wifi/station/disconnect` | Disconnect robot `wlan0` station (`control`) |
| PUT | `/api/wifi/ap` | Update robot AP (`custom_name?`, `password?`, `channel?`, `hw_mode?`, `country?`, `addr?`) and schedule restart (`control`) |
| POST | `/api/wifi/ap/restart` | Restart `robopi-wifi-ap.service` (`control`) |
| GET | `/api/pairing/apps` | Authenticated paired-device trust list (`read` token): `appKeyId`, `deviceName`, `scopes`, `createdAt`, `revoked`, `revokedAt`, `revokedReason` |
| DELETE | `/api/pairing/apps/{appKeyId}` | Revoke a paired app key (`control` token); revoked keys are rejected for HTTP/WS auth and reconnects |
| POST | `/auth/challenge` | App-key HTTP auth: `{appKeyId}` → `{challenge, expiresIn}` for paired/unrevoked keys |
| POST | `/auth/token` | App-key HTTP auth: `{appKeyId, signature}` over `<appKeyId>:<challenge>` → short-lived Bearer JWT |
| GET | `/api/status` | Full hardware snapshot |
| GET | `/sysinfo` | CPU / memory / load |
| POST | `/debug/notice` | Emit one notice into the live broadcast (code + fields); **404 unless `RP_DEBUG_API=1`** |
| POST | `/debug/fault` | Inject a fault condition/history event (`code`, `active`, `detail_key`, `fields`; or `event:true`); **404 unless `RP_DEBUG_API=1`** |
| POST | `/debug/policy/start` | Start inference by hand; **404 unless `RP_DEBUG_API=1`**, `409` while a software stop is latched |
| WS | `/ws` | Protobuf binary control/telemetry plus a JSON control plane; Bearer at connect **or** in-band app-key challenge |
| WS | `/ws-json` | App/diagnostic JSON control/telemetry; Bearer token or app-key challenge; v2 requires WSS |

### Pairing (6-digit code session / TLS pin)

- App: Settings → 授权与绑定 → start a pairing session with
  `POST /pair/session/start` `{appPublicKey, deviceName, method: "code"}`.
- Robot: the single active pairing session has a short TTL
  (`pairing.code_ttl_s`, default 120 s) and prints only the one-time 6-digit
  code to the rp-server service log. The code is never returned over HTTP.
- App submits `POST /pair/session/verify` with
  `{sessionId, code, appPublicKey, deviceName}`. On success the server registers
  the app key and returns a device-key-signed identity payload containing
  `tlsSpkiSha256`, device key/fingerprint, serial, softwareSn and machineId, so
  the app saves the TLS pin automatically and needs no manual pin entry.
- The pairing HTTP path is the only client-side TLS bootstrap (no pin exists
  yet); subsequent control/query connections pin the saved TLS SPKI and use the
  app-key challenge or Bearer auth. There is no pairing URI/QR entry point.
- Default `pairing.single_owner: false`: multiple paired handheld keys coexist
  and a new pairing keeps previous user app keys valid; previously paired
  devices authenticate directly with the app-key challenge without pairing
  again. Legacy `single_owner: true` still revokes old user keys
  (`replaced-by-new-pairing`) while preserving admin-scoped keys unless
  `preserve_admin: false`.
- Registered keys live in `/etc/rp-server/auth/apps.json` (0600):
  `rp-server-pair list` / `rp-server-pair revoke <appKeyId>`.
- Paired apps can authenticate over HTTPS via `POST /auth/challenge` +
  `POST /auth/token` (signed challenge, same pinned TLS requirement) and then
  use `GET /api/pairing/apps` / `DELETE /api/pairing/apps/{appKeyId}` to view
  and revoke trusted devices; revoked keys are rejected for future HTTP/WS
  authentication, in-band token renewal and subsequent session token checks.
  Already-established WebSocket connections are not proactively disconnected at
  revoke time.
- `GET /pair/apps`, `POST /pair/revoke` remain localhost-only for the robot's
  local operator CLI; session start/verify are LAN-facing and rate-limited.

### WSS / JSON gateway

- `/ws-json` is the legacy JSON endpoint, kept for local-service and MCP
  clients. It translates the old JSON packet shapes to `Envelope` internally.
  `left_stick_x/y` is mirrored onto `AXIS_RX/RY` when the right stick is centered,
  so the app's primary touch stick drives translation.
- Auth: a valid `Authorization: Bearer` (local service token or unrevoked App
  JWT) is accepted directly. Without a header, clients use `auth_request`
  (`device_id` = paired `appKeyId`) → `challenge` → `challenge_response`
  (ECDSA/Ed25519 signature over `<appKeyId>:<challenge>`) → `auth_result` with a
  short-lived JWT (EdDSA, scopes `read control`).
- Token renewal: the app renews its JWT in-band on the same socket
  (`auth_request` → `challenge` → `challenge_response` → `auth_result` with
  `"renew": true` and a relative `expires_in_ms`). Connection and control lease
  are untouched; old tokens stay valid until their own `exp`. The app renews at
  2/3 TTL and the server refuses earlier requests (one compensating renewal is
  allowed for a client still holding the previous token). TTLs below 60 s are
  clamped. TTL: `auth.token_ttl_s` / `RP_JWT_TTL`. Feature flag: `token-renew-v2`.
- `tls.enabled: true` runs uvicorn with `ssl_certfile`/`ssl_keyfile`. Generate a
  self-signed cert with `rp-server-gen-tls` (installed from
  `scripts/rp-server-gen-tls`); `/identity.tlsSpkiSha256` is the pin value.
- Android and MCP clients support explicit lease acquisition. Old clients must
  migrate before sending commands. UDP is disabled, including telemetry.

### Shared access and control ownership

- HTTP routes require `Authorization: Bearer <token>`: `read` for GET/HEAD and
  `admin` for writes (`control` for `/api/pairing/apps*` trust-list management
  and `/api/wifi/*` Wi-Fi configuration).
  `/health`, `/identity`, `/public/about` and the pairing/auth challenge routes
  are public; pairing session endpoints keep their local-operator/one-time-code
  checks and `/auth/token` requires a valid app-key signature. Forwarded client
  addresses are disabled in the bundled server entrypoint.
- `/ws` accepts the same Bearer header at connection time, and otherwise
  authenticates in-band over JSON text frames with the signed app-key challenge.
  A presented-but-invalid Bearer is still fatal: the server rejects the
  handshake before `accept()`, which clients see as HTTP 403. `roboparty.v2.proto`
  must be offered as a WebSocket subprotocol. The server authorises from the
  session token and ignores any `token` carried in an individual message — the
  one exception is the in-band renewal `auth_request`, whose `token` is the
  presented credential. Use a
  paired App JWT or configure a random `RP_SERVICE_TOKEN` of at least 32
  characters in the protected service environment. Native clients use the same
  token. Default `auth.service_scopes` are `[read, control, admin]` so the local
  MCP service can use `reset`; drop `admin` when it is not needed. This local
  service credential is trusted and may also call `/api/wifi/*`; paired Android
  apps use their normal `read`/`control` JWT scopes. Never put
  tokens in URLs. Use TLS for network deployment.
- `/ws-json` accepts a valid Bearer directly and keeps the signed challenge as a
  fallback. Tokens are session-bound; expiry, pairing revocation and reduced
  local permissions are rechecked during sessions.
- After authentication, send text JSON `{"type":"lease.acquire"}`. Both WS
  endpoints reply `{"type":"lease","status":"acquired","ttl_ms":3000,
  "input_timeout_ms":500}`. Only one session can hold the lease at a time;
  unpaired/revoked keys cannot authenticate or acquire it.
- When another paired session already holds control, its `lease.acquire`
  receives a structured error:
  `{"type":"error","code":"CONTROL_BUSY","reason":"CONTROL_BUSY_BY_OTHER",
  "owner":{"appKeyId","deviceName"},
  "takeover":{"request_id","status":"pending","expires_in_ms"}}`
  (`reason` is `CONTROL_BUSY_SAME_APP` for the same paired key,
  `CONTROL_BUSY_HANDOFF` during handoff; no display text is sent).
  The server sends the current owner a JSON text takeover request:
  `{"type":"takeover_request","request_id","from_app_key_id",
  "from_device_name","from_device","expires_in_ms"}`. Only that owning connection
  may answer `{"type":"takeover_response","request_id","accept":true|false}`
  (other sessions get `TAKEOVER_NOT_ALLOWED`; missing/expired/forged ids get
  `TAKEOVER_REQUEST_INVALID`). The requester receives
  `{"type":"takeover_result","request_id","status","reason"?,"role"?}` with status
  `accepted` (role=owner|requester; owner confirmed; owner's lease was released
  normally without stopping inference or clearing a latched software stop, so
  the next `lease.acquire` succeeds), `rejected` (owner keeps control),
  `expired` (`control.takeover_timeout_s`, default 15 s; reason=timeout),
  `released` (owner manually released/disconnected/timed out before confirmation,
  so no confirmation is needed), `superseded`, or `cancelled` (requester went
  away; reason=requester_gained_control|requester_released|requester_disconnected|
  owner_changed|superseded). The owner also receives a `takeover_result`
  acknowledgement for `accepted`/`rejected`.
- While a session holds an active control lease (including fresh/heartbeat TTL
  before timeout), `POST /pair/session/start` rejects new code **and** color
  pairing requests with HTTP 409
  `{"error":{"code":"PAIR_BUSY_CONTROLLING","message":"..."}}`; no pairing
  session is created, no code is printed and the LED board is not touched.
  After the owner releases, disconnects, or its lease expires, pairing works
  again. A rejected pairing attempt still counts toward HTTP rate limiting.
- Send `{"type":"heartbeat"}` to renew ownership TTL. Control/joystick/button
  frames must independently stay fresh once input starts. Heartbeats alone do
  not keep stale input active. Use `{"type":"lease.release"}` to release.
- Timeout, disconnect and credential loss revoke ownership and zero the virtual
  gamepad; inference keeps running, because an idle pad must not kill it. No
  motor error clearing occurs. Only an explicit software stop stops the policy
  process managed by this service. Clients must explicitly acquire again;
  reconnect alone never resumes control. This is a software action, not proof
  of hardware stop.
- JSON `stop {status:"request"}` and protobuf `StopRequest` require `control`,
  may stop another owner, and latch the software stop. While latched, new leases
  are rejected with `CONTROL_STOPPED`; clear it with `stop {status:"clear"}`
  (or `StopRequest.status="clear"`) and acquire control again. Protobuf policy
  STOP is a policy-only stop and does not latch. Administrative protobuf `reset`
  still clears errors and requires `admin` plus ownership; it is not an
  emergency-stop command.
- Legacy `transports.udp/bluetooth` and `can_gamepad.enabled` must be false.
  Enabling them fails startup rather than providing an unleased control bypass.
- `transports.serial` is opt-in. Read-only queries are always allowed; control
  commands require `lease_command` acquire/heartbeat, and the lease
  is shared with WebSocket clients.

The changes have offline mock tests; they have not been deployed to a robot.

### Device identity key

`/identity` exposes the device key's `spkiSha256` for the handshake; the
authenticated `/api/about` view exposes the public identity details:

- `keys.spkiSha256`: SHA-256 of the DER SubjectPublicKeyInfo (pin this in the app)
- `keys.devicePublicKey`: base64 DER SPKI
- `keys.tlsSpkiSha256`: TLS certificate SPKI pin

The private key lives at `/etc/rp-server/auth/device.key` (0600), generated on
first start. Provision one key per board; never commit it. If the key cannot be
read/generated, the fields are `null` and clients should treat identity as
degraded.

### Board management backend (`robopi-tui`)

rp_server proxies the `robopi-tui` public JSON-RPC protocol
(`robopi-tui rpc --protocol 1`). Motion and telemetry remain in rp_server;
only board snapshots/tasks are delegated. The Debian package depends on
`robopi-tui (>= 1.1.2)`; since 1.1.2 the TUI is `Architecture: all`, so the
same package installs on arm64 boards and x86 hosts (only `generic` plugins
are listed on non-arm64).

| Method | Path | Description |
|--------|------|-------------|
| GET | `/tui/health` | Backend availability and job policy |
| GET | `/tui/tasks` | `tasks.list` (packages-check / apt-upgrade / hpm-flash / can-check / pipeline) |
| GET | `/tui/tasks/{id}` | `tasks.describe` |
| GET | `/tui/snapshot` | `snapshot.get` (read-only board snapshot) |
| GET | `/tui/jobs` | `jobs.list` |
| GET | `/tui/jobs/active` | `jobs.active` |
| GET | `/tui/jobs/{id}` | `jobs.get` |
| POST | `/tui/jobs` | `jobs.start` (`{"taskId","requestId"?}`; needs `tui.allow_jobs: true`) |
| POST | `/tui/jobs/{id}/acknowledge` | `jobs.acknowledge` (needs `tui.allow_jobs: true`) |

Motor errors are also delegated: `Query(WHAT_ERRORS)` over WebSocket and
`/api/status.motor_errors` call TUI's read-only `motors.get` (create drivers +
read feedback; never enable or transmit). Results are cached for
`tui.motor_cache_s` (default 2s) so polling does not spawn a TUI process each
time. If the TUI backend is disabled or fails, rp_server falls back to its
direct motor driver.

Proxied results carry a `server` field (`tui.server`, default `rp_server`,
injected as `RP_TUI_SERVER`) so clients can tell which fronting server produced
them; calling `robopi-tui` directly reports `robopi-tui`.

`tui.enabled` defaults to `true`; `tui.allow_jobs` defaults to `false` because
`apt-upgrade` and `hpm-flash` are destructive. Set `RP_TUI_BIN` or
`tui.executable` if `robopi-tui` is not on `PATH`. Reading the proxy requires
`read`; job submission/acknowledgement additionally requires `admin` and the
existing `tui.allow_jobs` gate.

---

## Protocol (`roboparty.v1`, protocol_version = 2)

Wire format is Protocol Buffers; see `proto/roboparty/v1/*.proto`. Each
transport frames one `Envelope`:

| Transport | Framing |
|-----------|---------|
| WebSocket | one `Envelope` per binary frame |
| UDP | `0x52` + version `0x01` + `Envelope` |
| Serial / Bluetooth | varint length-delimited `Envelope` stream |

**Commands (`Envelope` body):**

| Body | Description |
|------|-------------|
| `query` (`WHAT_CONN/SYSINFO/POLICY/ERRORS`) | read-only queries |
| `button` / `joystick` / `control` | gamepad input |
| `policy_command` | start/stop inference |
| `lease_command` | serial/stream lease acquire/release/heartbeat/stop/clear |
| `reset` | administrative reset: zero joystick + clear errors + stop policy; admin + lease |
| `skill_action` | skill request (logged) |

**Responses:** `conn`, `button_ack`, `sysinfo`, `policy_response`,
`motor_errors`, `reset_response`, `lease_response`, `error`.

**Status / notices:** `status` (`RobotStatus`: route, gamepad, inference) is a
full snapshot sent on connect and on every change; `notice` is a one-shot event
with a monotonic `seq` and a 32-entry history persisted under
`$STATE_DIRECTORY` (replayed on connect, sticky ones only through `status`).
Gamepad input routing is decided by rp_server and published to the bridge via
`/dev/shm/roboparty-joy-route`: while a gamepad (or its wireless receiver) is
plugged in it owns `/joy` and the pad is blocked; unplugging hands `/joy` back
to the pad immediately.

**Deployment:** the rp-server package owns the ROS stack end to end — the
units start `rp-server`, `rp-joy-bridge` and `rp-ros-bridge`, and rp_server starts inference
itself (`robot.auto_start_policy`). Nothing else publishes `/joy`: a second
publisher such as `joy_node` from a legacy start script defeats the route
arbitration and is unsupported.

**WebSocket telemetry (auto-broadcast):** `imu` (10Hz), `battery` (1Hz),
`motors` (1Hz), `motor_error_push` (10Hz).

### Python protocol wheel (`roboparty-proto`)

`scripts/build_proto_wheel.py` packages
`src/rp_server/protocol/gen/roboparty` as
`roboparty_proto-1.0.0-py3-none-any.whl`. CI attaches it to the GitHub release
(alongside the `.deb`) so downstream clients such as the MCP server can install
the published bindings instead of vendoring a copy. The wheel version tracks
`roboparty.v1`, not the rp_server package version, so the
`releases/latest/download/...` URL stays stable.

**Legacy session (UDP, currently disabled):** `auth_request` → `challenge` → `challenge_response` →
`auth_result`, plus `heartbeat` and token-authenticated `stop`/`stop_ack`
(`status=""` request, `"received"` ack confirmation, `"clear"` release latch).

---

## Control Mapping

| Direction | Joystick input | Effect |
|-----------|----------------|--------|
| Forward | Right stick ↑ (`AXIS_RY` = -1) | Move forward |
| Backward | Right stick ↓ (`AXIS_RY` = 1) | Move backward |
| Left turn | Right stick ← (`AXIS_RX` = -1) | Turn left |
| Right turn | Right stick → (`AXIS_RX` = 1) | Turn right |

### Operation Sequence

```
X (enable) → A (reset) → B (inference) → joystick → robot moves
```

---

## Quick Start (mock mode)

```bash
scripts/dev_run.sh --mock --port 9000
```

`scripts/dev_run.sh` uses the system fastapi/pydantic 1.x and only borrows
`google.protobuf` from the user site when needed. This avoids the common local
conflict where a pip-installed pydantic 2.x shadows the Debian fastapi 0.63.

---

## Production Deployment

### Install

Install the deb package (see [Install (deb)](#install-deb) below). Its `postinst`
enables and starts `rp-server.service`. The legacy `rp-btwifi.service` is left
installed but disabled, and is gated by `/etc/rp-server/enable-btwifi`; it is
not part of the product provisioning flow.

### Service Management

```bash
systemctl status rp-server rp-priv
journalctl -u rp-server -f
journalctl -u rp-priv -f
systemctl restart rp-server rp-priv
```

`rp-priv.service` runs as root and owns `/run/roboparty/rp-priv.sock`
(`root:robo 0660`); `rp-server` stays `User=robo` and talks to it over that
local Unix socket. AP configuration is written to
`/etc/roboparty/robopi-wifi-ap` (via `roboparty_ap_setting` when installed) and
applied by `robopi-wifi-ap.service`; station operations use NetworkManager on
`wlan0`.

### Environment Variables (`/etc/default/rp-server`)

| Variable | Meaning |
|----------|---------|
| `RP_HOST` / `RP_PORT` | Listen address (default `0.0.0.0:9000`) |
| `RP_LOG_LEVEL` | Logging level (CLI > env > `server.yaml`) |
| `RP_UDP_SECRET` | UDP auth shared secret (required in production) |
| `RP_STOP_SCRIPT` | Software-stop script path |
| `RP_MOCK` | Force mock mode (DO NOT set in production) |
| `RP_DEBUG_API` | `1` enables the write-capable `/debug/*` endpoints; unset in production |
| `RP_STATE_DIR` | Mutable state (`rp_server.sqlite3` fault history, autostart marker); defaults to `STATE_DIRECTORY` |
| `RP_JOY_ROUTE_FLAG` | Route flag the bridge reads (default `/dev/shm/roboparty-joy-route`) |
| `RP_PRIV_SOCKET` | Unix socket used by `rp-server` and `rp-priv` (default `/run/roboparty/rp-priv.sock`) |
| `ROS_SETUP` / `ROS_DISTRO` | Which `/opt/ros/*/setup.bash` the readiness probe sources |

### Config Notes (`config/server.yaml`)

- `wifi.priv_socket`: optional override for the `rp-priv` Unix socket (defaults to `RP_PRIV_SOCKET` or `/run/roboparty/rp-priv.sock`)
- `server.mock`: must be `false` in production
- `hardware.required`: default `["motors", "imu"]` for direct hardware. In the
  default `telemetry.imu_source: ros` mode only motors are required. The
  `rp-ros-bridge.service` subscribes to `/imu` (best effort, depth 1) and
  forwards orientation and angular velocity to `127.0.0.1:9124`. No serial
  access or polling: `hardware.imu` reflects recent packets and expires after
  1 s of silence, including while inference is paused. This measures stream
  availability, not sensor freshness. Only select `hardware` on systems where
  rp_server has exclusive IMU access. `imu_ws_hz` and `battery_ws_hz` limit
  WebSocket output after recording; sampling and recording remain independent
  of these limits.
- `robot.launch_cmd`: inference launch command. The ROS package name is
  `roboparty_inference` (underscore, not the Debian package name); `{policy}`
  is replaced by the validated `PolicyCommand.name`.
- `robot.auto_start_policy`: start inference once per boot (empty disables it);
  also used as the fallback when a client starts inference without a policy
  name (WS `PolicyCommand`, `/debug/policy/start`). `robot.auto_start_delay_s`
  waits for the ROS graph, `robot.ready_timeout_s` bounds the readiness probe.
- `route.poll_s` / `route.debounce_s`: gamepad polling and unplug debounce.
  `route.flag_path` is the flag the bridge reads; `route.device` pins one
  device path and is empty for auto-scan.
- Logs: `rp_server.log` / `packets.log` rotate daily
  (`logging.backup_count` days); `policy.log` (the inference child's stdout) is
  rotated by `/etc/logrotate.d/roboparty-rp-server`. That rule hard-codes the
  default `StateDirectory` path, so a custom `RP_LOG_DIR` needs the rule
  updated too.

### Self-Check

- [ ] WS receives `+CONN` and `@IMU`/`@BAT`
- [ ] After reboot: `systemctl is-active rp-server` → `active`

---

## RDK X5 (D-Robotics) Deployment

X5 uses ROS 2 colcon workspace under `~/atom01_deploy`. Point `RP_ROBOT_CONFIG`
(in `/etc/default/rp-server`) at the workspace config, then install the deb
package.

- Symlink pybind modules into `dist-packages`
- X5 has no BMS — `hardware.required: ["motors", "imu"]`
- For `python3-evdev` use the official deb — do NOT pip install
- rp_server and `start_robot.sh` compete for CAN bus — only one at a time
- `rp-server` runs as `robo` (same user as `rp-joy-bridge` / inference) and
  needs `CAP_NET_RAW` for CAN read probing plus `LimitRTPRIO`/`LimitMEMLOCK`
  for the CAN threads; `/etc/rp-server/auth` must be owned by `robo` —
  `debian/postinst` fixes the ownership on install/upgrade

---

## Install (deb)

```bash
dpkg-buildpackage -us -uc -b
sudo dpkg -i ../roboparty-rp-server_*.deb
```

### Python dependencies

The Debian package declares its Python dependencies in `debian/control`
(`Depends`/`Recommends`). pip and Debian names differ, so
`scripts/check_python_depends.py` scans the source imports and verifies each
third-party module is covered:

```bash
python3 scripts/check_python_depends.py          # fail if an import is missing
python3 scripts/check_python_depends.py --list   # show import -> Debian mapping
```

If a local `~/.local` pydantic 2.x shadows the Debian fastapi 0.63, use
`scripts/dev_run.sh` for mock/dev runs; it selects pydantic 1.x and the system
protobuf-compatible path. Production/board installs should use the Debian
package and its declared dependencies.

Core mapping: `fastapi`→`python3-fastapi`, `uvicorn`→`python3-uvicorn`,
`websockets`→`python3-websockets`, `google`→`python3-protobuf`,
`yaml`→`python3-yaml`, `psutil`→`python3-psutil`, `evdev`→`python3-evdev`,
`serial_asyncio`→`python3-serial-asyncio`, `bluetooth`→`python3-bluez`
(optional, in `Recommends`). Hardware pybind modules (`motors_py`, `imu_py`) come from the
`roboparty-*` packages, not PyPI. The check runs
before `dh_auto_configure` in `debian/rules`.

---

## Logging

The server writes both file logs and console output for production troubleshooting.

### Log files

| File | Purpose |
|------|---------|
| `rp_server.log` | Main log (system, errors, connection state) |
| `packets.log` | Packet log (raw data received over UDP/WebSocket) |
| `policy.log` | inference/ros2 subprocess stdout+stderr |
| `log-spool.sqlite3` | Durable structured-event spool for log_server upload |

The directory defaults to `logs/` under the process working directory and is
selected with `--log-dir`. The packaged unit runs as `robo` and passes
`--log-dir "$RP_LOG_DIR"`, where `RP_LOG_DIR` defaults to
`/var/lib/roboparty-rp-server/logs` (systemd's `StateDirectory=`); it can be
overridden in `/etc/default/rp-server`. Telemetry segments and the upload spool
live in the same tree.

### Startup arguments

```bash
python3 -m rp_server --config config/server.yaml --mock --log-level DEBUG --log-dir logs
```

| Argument | Description | Default |
|----------|-------------|---------|
| `--log-level` | Log level | `INFO` |
| `--log-dir` | Log file directory | `logs` |

### Configuration

Configure logging in `config/server.yaml`:

```yaml
logging:
  level: "INFO"           # DEBUG/INFO/WARNING/ERROR/CRITICAL
  dir: "logs"             # log file directory
  file: "rp_server.log"   # main log file
  packet_file: "packets.log"  # packet log file
  backup_count: 7         # keep N days of rotated logs
```

**Priority**: command-line arguments > config file > defaults.

### Structured log upload

`config/server.yaml` has a `log_server` section (enabled by default) that sends
`rp_server` logger records to the local `roboparty-log-server` at
`http://127.0.0.1:8092`. Events are first written to
`<log-dir>/log-spool.sqlite3`, so an offline or restarted log server does not
lose them. `RP_LOG_SERVER_URL`, `RP_LOG_TOKEN`, `RP_LOG_DEVICE_ID`,
`RP_DEVICE_MODEL` and `RP_FIRMWARE_VERSION` override the config.

Schema v1 fields: `schema_version`, `event_type`, `session_id`, `boot_id`,
`software_version`, `firmware_version`, `device_model`, plus the existing
`event_id/device_id/service/timestamp/level/message/fields`.

### Log levels

| Level | Use |
|-------|-----|
| `DEBUG` | Detailed debugging (protocol messages, UDP packets) |
| `INFO` | Normal operation (connections, service status) |
| `WARNING` | Warnings (hardware anomalies, failed commands) |
| `ERROR` | Errors (hardware init failure, degraded service) |
| `CRITICAL` | Severe errors (service cannot start) |

### Sample output

System lifecycle:

```text
2026-08-08 10:00:00 [rp_server] INFO 日志系统初始化完成 level=INFO dir=logs file=rp_server.log
2026-08-08 10:00:01 [rp_server.transport] INFO mock: skipping hardware driver init
2026-08-08 10:00:01 [rp_server.transport] INFO rp_server ready mock=True port_cfg={'host': '0.0.0.0', 'port': 9000}
```

Connection management:

```text
2026-08-08 10:01:00 [rp_server.transport] INFO WebSocket 连接建立: 192.168.1.100
2026-08-08 10:01:05 [rp_server.transport] INFO WebSocket 连接断开: 192.168.1.100 (时长: 5.0s)
2026-08-08 10:02:00 [rp_server.udp] INFO UDP listener ready on 10.43.21.32:9000
```

Protocol messages (DEBUG level):

```text
2026-08-08 10:01:02 [rp_server.transport] INFO WS_RECV src=192.168.1.100 body=button size=12
2026-08-08 10:01:02 [rp_server.protocol] DEBUG unhandled command body: none
2026-08-08 10:01:03 [rp_server.udp] INFO UDP_RECV src=192.168.1.100:54321 size=40 body=control
```

Hardware status:

```text
2026-08-08 10:00:01 [rp_server.drivers.motors] INFO motors initialised: 4
2026-08-08 10:00:01 [rp_server.drivers.imu] INFO IMU initialised
2026-08-08 10:05:00 [rp_server.drivers.motors] WARNING motor_mit_cmd[0] failed: timeout
```

Packet log (`packets.log`) — message body + byte size:

```text
2026-08-08 10:01:02 [rp_server.packets] WS_RECV src=192.168.1.100 body=button size=12
2026-08-08 10:01:03 [rp_server.packets] WS_RECV src=192.168.1.100 body=joystick size=10
2026-08-08 10:02:00 [rp_server.packets] UDP_RECV src=192.168.1.100:54321 size=40 body=control
2026-08-08 10:02:01 [rp_server.packets] UDP_RECV src=192.168.1.100:54321 size=38 body=control
```

### Viewing logs

Live tail:

```bash
tail -f logs/rp_server.log
```

Searching:

```bash
grep "ERROR" logs/rp_server.log
grep "192.168.1.100" logs/rp_server.log
grep "WS_RECV" logs/packets.log
```

### Rotation

Log files rotate once a day and the date goes into the file name:

```text
logs/
├── rp_server.log             # current
├── rp_server.log.2026-12-13  # previous day, gzip'd after the next rotation
├── packets.log
└── policy.log                # the inference child's stdout, rotated by logrotate
```

### systemd deployment

The unit runs as `robo`, the same user as `rp-joy-bridge` and the inference
nodes (FastDDS discovers local participants over per-uid shared memory). It is
granted `CAP_NET_RAW` for CAN read probing and keeps its mutable data in
`/var/lib/roboparty-rp-server`. Logs are also written to the journal:

```bash
journalctl -u rp-server -f
tail -f /var/lib/roboparty-rp-server/logs/rp_server.log
```

---

## License

GPL-3.0 — Copyright (C) 2026 mustaf-osman (https://github.com/mustaf-osman) / wentywenty (https://github.com/wentywenty)
