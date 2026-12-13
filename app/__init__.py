"""rime_server 应用工厂。"""
from __future__ import annotations

import time
from pathlib import Path

from flask import Flask, jsonify

from .api import SERVER_VERSION, api_bp
from .console import console_bp
from .settings import Settings
from .services.fu_source import FuSource
from .services.scheduler import BaseUpdateScheduler
from .services.store import FileStore
from .services.upstream import BaseManager
from .services.userdb import UserDbStore

__version__ = SERVER_VERSION


def create_app(
    settings_path: Path | None = None,
    root_dir: Path | None = None,
    run_scheduler: bool = True,
) -> Flask:
    root = Path(root_dir) if root_dir else Path(__file__).resolve().parent.parent
    settings = Settings(settings_path if settings_path else root / "config" / "server.json")

    store = FileStore(root / "store")
    userdb = UserDbStore(root / "sync")
    upstream = BaseManager(store, root / "store" / "base", settings.base_repo_url)
    fu_source = FuSource(store, settings)
    # 同一套调度核心实例化两份：rime-ice 基座走默认更新路径，辅码源注入
    # settings.base_fu_* 取配置、FuSource.run_scheduled 执行
    scheduler = BaseUpdateScheduler(settings, upstream, store)
    fu_scheduler = BaseUpdateScheduler(
        settings, fu_source, store,
        get_enabled=lambda: settings.base_fu_auto_update,
        get_cron=lambda: settings.base_fu_cron,
        run=fu_source.run_scheduled,
        thread_name="fu-auto-update",
    )

    app = Flask(__name__)
    app.secret_key = settings.secret_key
    app.config["MAX_CONTENT_LENGTH"] = settings.max_upload_bytes
    app.config["STARTED"] = time.time()
    app.json.ensure_ascii = False

    app.register_blueprint(
        api_bp(store, userdb, upstream, fu_source, settings.token_ok,
               settings.record_token_use, root)
    )
    app.register_blueprint(
        console_bp(store, userdb, upstream, settings, root)
    )
    # 服务对象挂到 extensions，便于测试与后续扩展
    app.extensions["store"] = store
    app.extensions["userdb"] = userdb
    app.extensions["upstream"] = upstream
    app.extensions["fu_source"] = fu_source
    app.extensions["settings"] = settings
    app.extensions["scheduler"] = scheduler
    app.extensions["fu_scheduler"] = fu_scheduler
    if run_scheduler:  # 测试传 False，避免后台线程搅局
        scheduler.start()
        fu_scheduler.start()

    @app.errorhandler(404)
    def _not_found(e):
        if request_wants_json():
            return jsonify({"ok": False, "error": "not found"}), 404
        return e

    return app


def request_wants_json() -> bool:
    from flask import request

    return request.path.startswith("/api/")
