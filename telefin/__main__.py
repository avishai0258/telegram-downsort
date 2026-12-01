"""Entry point: python -m telefin"""
from __future__ import annotations

import asyncio
import logging
import os
import sys

from . import __version__
from .config import load_or_exit, missing_required


def _drop_privileges(cfg) -> None:
    """When started as root with PUID/PGID, fix ownership of our own folders and switch user,
    so files in the library belong to the NAS user instead of root."""
    if os.name != "posix" or os.getuid() != 0 or cfg.puid is None:
        return
    gid = cfg.pgid if cfg.pgid is not None else cfg.puid
    for d in (cfg.config_dir, cfg.temp_dir):
        os.makedirs(d, exist_ok=True)
        for root, dirs, files in os.walk(d):
            for n in [root, *(os.path.join(root, x) for x in dirs + files)]:
                try:
                    os.chown(n, cfg.puid, gid)
                except OSError:
                    pass
    os.setgroups([gid])
    os.setgid(gid)
    os.setuid(cfg.puid)
    os.environ["HOME"] = cfg.config_dir


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(), stream=sys.stdout,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
    logging.getLogger("telethon").setLevel(logging.WARNING)
    log = logging.getLogger("telefin")
    log.info("telefin %s starting", __version__)
    if missing_required():               # first start: serve the setup page until it is filled in
        from .setup_web import wait_for_setup
        try:
            asyncio.run(wait_for_setup())
        except KeyboardInterrupt:
            return
    cfg = load_or_exit()
    from .bot import Bot  # import before dropping privileges
    os.umask(0o002)
    _drop_privileges(cfg)
    if os.name == "posix":
        log.info("running as uid %s gid %s", os.getuid(), os.getgid())
    try:
        asyncio.run(Bot(cfg).run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
