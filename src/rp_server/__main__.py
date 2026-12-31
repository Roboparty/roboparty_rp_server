# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 mustaf-osman (https://github.com/mustaf-osman)
# Copyright (C) 2026 wentywenty (https://github.com/wentywenty)

import argparse
import logging
import os

import uvicorn
import yaml

from .log_config import setup_logging
from .log_upload import attach_log_server
from .auth.tls import ensure_self_signed
from .transport.ws_server import create_app

ROBOOS_PREFIX = os.environ.get("ROBOOS_PREFIX", "/opt/roboparty")


def _load_dotenv() -> None:
    """Load KEY=VALUE from repo-root .env into os.environ (no overwrite if set)."""
    candidates = [
        os.path.join(os.path.dirname(__file__), "..", "..", ".env"),
        os.path.join(os.getcwd(), ".env"),
    ]
    for path in candidates:
        path = os.path.abspath(path)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                for raw in f:
                    line = raw.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, _, val = line.partition("=")
                    key, val = key.strip(), val.strip().strip('"').strip("'")
                    if key and key not in os.environ:
                        os.environ[key] = val
            logging.getLogger("rp_server").info("loaded env file: %s", path)
        except OSError as exc:
            logging.getLogger("rp_server").warning("failed to load .env: %s", exc)
        break


def _load_config(config_path: str = "") -> dict:
    if not config_path:
        config_path = os.environ.get(
            "RP_ROBOT_CONFIG",
            os.path.join(ROBOOS_PREFIX, "share/roboparty_inference/robots/rpo/robot.yaml"),
        )
    config: dict = {}
    if os.path.isfile(config_path):
        with open(config_path, encoding="utf-8") as f:
            config = yaml.safe_load(f) or {}
    else:
        logging.getLogger("rp_server").warning(
            "robot config not found: %s (continuing with server.yaml only)", config_path
        )

    server_cfg = os.environ.get(
        "RP_SERVER_CONFIG",
        os.path.join(ROBOOS_PREFIX, "share/roboparty-rp-server/config/server.yaml"),
    )
    candidates = [
        server_cfg,
        os.path.join(os.path.dirname(config_path), "server.yaml") if config_path else "",
        os.path.join(os.path.dirname(__file__), "..", "..", "config", "server.yaml"),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                sc = yaml.safe_load(f)
            if sc:
                config.update(sc)
            break

    if os.environ.get("RP_MOCK", "") in ("1", "true", "TRUE"):
        config.setdefault("server", {})["mock"] = True
    # Internal wiring for rp_server only; not a user-facing config key.
    config["_robot_config_path"] = config_path
    return config


def main():
    parser = argparse.ArgumentParser(description="RoboParty RP Server")
    parser.add_argument("--config", default="", help="path to inference robot.yaml")
    parser.add_argument("--host", default="")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--log-level", default="")
    parser.add_argument("--log-dir", default="", help="日志目录")
    parser.add_argument("--mock", action="store_true", help="run without hardware drivers")
    parser.add_argument(
        "--require-hardware",
        action="store_true",
        help="fail startup unless all configured required hardware is ready",
    )
    args = parser.parse_args()

    # 加载配置
    _load_dotenv()
    config = _load_config(args.config)

    # 配置日志系统 (命令行参数 > 环境变量 > 配置文件 > 默认值)
    log_cfg = config.get("logging", {})
    log_level = (
        args.log_level
        or os.environ.get("RP_LOG_LEVEL", "")
        or log_cfg.get("level", "INFO")
    )
    log_dir = args.log_dir or log_cfg.get("dir", "logs")
    config.setdefault("logging", {})["dir"] = log_dir
    setup_logging(
        log_level=log_level,
        log_dir=log_dir,
        log_file=log_cfg.get("file", "rp_server.log"),
        packet_log_file=log_cfg.get("packet_file", "packets.log"),
        backup_count=log_cfg.get("backup_count", 7),
        console=True,
    )

    if args.mock:
        config.setdefault("server", {})["mock"] = True
        os.environ["RP_MOCK"] = "1"
    if args.require_hardware:
        config.setdefault("hardware", {})["fail_startup_if_unavailable"] = True

    host = args.host or os.environ.get("RP_HOST") or config.get("server", {}).get("host", "0.0.0.0")
    port = args.port or int(os.environ.get("RP_PORT") or 0) or config.get("server", {}).get("port", 9000)

    tls_cfg = dict(config.get("tls", {}))
    if "RP_TLS_ENABLED" in os.environ:
        tls_cfg["enabled"] = os.environ["RP_TLS_ENABLED"].lower() in ("1", "true", "yes")
    config["tls"] = tls_cfg
    tls_kwargs = {}
    if tls_cfg.get("enabled"):
        cert = os.environ.get("RP_TLS_CERTFILE") or tls_cfg.get("certfile", "")
        key = os.environ.get("RP_TLS_KEYFILE") or tls_cfg.get("keyfile", "")
        if not cert or not key:
            raise SystemExit("tls.enabled is set but certfile/keyfile are empty")
        if not ensure_self_signed(cert, key):
            raise SystemExit("tls.enabled is set but certfile/keyfile are missing and generation failed")
        tls_kwargs = {"ssl_certfile": cert, "ssl_keyfile": key}
    app = create_app(config)
    server = uvicorn.Server(uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level=str(log_level).lower(),
        proxy_headers=False,  # Local-only pairing must use the actual socket peer.
        **tls_kwargs,
    ))
    # uvicorn's logging config clears existing handlers; attach after it runs.
    log_upload = attach_log_server(config)
    try:
        server.run()
    finally:
        if log_upload is not None:
            log_upload.close()
    if not server.started:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
