"""基座自动更新调度器：cron 表达式驱动的后台 daemon 线程。

只做一件事：到点触发既有的更新动作（默认 rime-ice 的
BaseManager.update_and_rebuild = git 拉取 + 文件落库；辅码源走注入的
runner）。不引入任何脚本执行。默认关闭，在「上游基座」页开启。

同一套调度核心实例化两份（settings/upstream 相同，注入点不同）：
- rime-ice 基座：读 settings.base_auto_update / base_cron，到点跑
  update_and_rebuild，activity kind 为 base-auto（默认行为，一字未改）；
- 辅码源：构造时传 get_enabled/get_cron（settings.base_fu_*）与
  run=FuSource.run_scheduled，activity kind 为 fu-source（由 FuSource
  自记，调度器不重复写）。

设计要点：
- 线程每 TICK_SECONDS 醒一次调 check_once()，纯逻辑与线程分离，测试直接调
  check_once(注入时间) 验证到期/重排行为；
- (enabled, cron) 变化即重排下次执行时间；不追欠账——关了很久再打开，从
  「现在」起算下一次，而不是把错过的轮次补跑一遍；
- 执行结果写 store activity；失败不抛出（断网不能杀死线程），记录在
  last 里供页面展示；
- cron 字段按服务器本地墙钟匹配（裸 epoch 直接喂 croniter 会被按 UTC
  解析，「0 2 */2 * *」会变成本地上午 10 点触发，见 _compute_next）。
"""
from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import datetime, timezone

TICK_SECONDS = 30


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class BaseUpdateScheduler:
    """cron 调度核心。构造签名向后兼容：(settings, upstream, store) 位置参数
    即 rime-ice 基座调度；辅码源经关键字参数注入取配置与执行动作。"""

    def __init__(
        self, settings, upstream, store,
        *,
        get_enabled: Callable[[], bool] | None = None,
        get_cron: Callable[[], str] | None = None,
        run: Callable[[], dict] | None = None,
        thread_name: str = "base-auto-update",
    ):
        self.settings = settings
        self.upstream = upstream          # 上游对象：git 基座 BaseManager 或 FuSource
        self.store = store
        self._get_enabled = get_enabled if get_enabled is not None \
            else (lambda: settings.base_auto_update)
        self._get_cron = get_cron if get_cron is not None \
            else (lambda: settings.base_cron)
        self._run = run                    # None = rime-ice 默认更新路径
        self._thread_name = thread_name
        self._lock = threading.Lock()
        self._sig: tuple | None = None      # (enabled, cron)，变化即重排
        self._next_run: float | None = None
        self._last: dict | None = None      # {"time", "ok", "detail"}
        self._thread: threading.Thread | None = None

    # ---- 状态（页面展示） ---------------------------------------------------

    def status(self) -> dict:
        with self._lock:
            cron = self._get_cron()
            enabled = self._get_enabled()
            cron_ok = self._cron_ok(cron) if enabled else None
            return {
                "enabled": enabled,
                "cron": cron,
                "cron_ok": cron_ok,
                "next_run": self._next_run,
                "last": dict(self._last) if self._last else None,
            }

    # ---- 调度核心 ------------------------------------------------------------

    @staticmethod
    def _cron_ok(expr: str) -> bool:
        try:
            from croniter import croniter

            croniter(expr)
            return True
        except Exception:
            return False

    def _compute_next(self, now: float) -> float | None:
        cron = self._get_cron()
        if not self._get_enabled() or not self._cron_ok(cron):
            return None
        from croniter import croniter

        # croniter 对裸 float 时间戳按 UTC 匹配字段，必须先转本地时间再排期，
        # 触发比较仍在同一 epoch 空间进行，不受影响。
        local = datetime.fromtimestamp(now).astimezone()
        return croniter(cron, local).get_next(float)

    def check_once(self, now: float) -> dict | None:
        """推进一次时钟：到期则执行一次更新。返回执行结果，未到期返回 None。"""
        with self._lock:
            sig = (self._get_enabled(), self._get_cron())
            if sig != self._sig:  # 开关或表达式变了 → 按当前配置重排
                self._sig = sig
                self._next_run = self._compute_next(now)
            if self._next_run is None or now < self._next_run:
                return None
        result = self._run_once()
        with self._lock:
            self._last = {"time": _now_iso(), **result}
            self._next_run = self._compute_next(now)
        return result

    def _run_once(self) -> dict:
        if self._run is not None:
            # 注入路径（辅码源）：runner 自带失败兜底与 activity 记录；
            # 这里再兜一层意外异常，与默认路径同等保证「失败不杀死线程」。
            try:
                return self._run()
            except Exception as e:
                return {"ok": False, "detail": f"自动更新失败：{e}"}
        try:
            report = self.upstream.update_and_rebuild(force=False)
            rb = report["rebuild"]
            commit = report["git"]["commit"].split(" ", 1)[0][:12]
            detail = (f"自动更新基座 {commit}：新增 {rb['added']}，"
                      f"更新 {rb['updated']}，移除 {rb['removed']}")
            result = {"ok": True, "detail": detail}
        except Exception as e:  # GitError 或意外错误——断网不能杀死线程
            result = {"ok": False, "detail": f"自动更新失败：{e}"}
        self.store.activity("base-auto", result["detail"])
        return result

    # ---- 线程 -----------------------------------------------------------------

    def reconfigure(self) -> None:
        """设置被页面改动后调用：立即按当前配置重排，页面马上能看到下次执行时间。"""
        import time

        with self._lock:
            self._sig = None
            self._next_run = self._compute_next(time.time())

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._loop, name=self._thread_name, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        import time

        while True:
            time.sleep(TICK_SECONDS)
            try:
                self.check_once(time.time())
            except Exception:  # 任何意外都不能让调度线程死掉
                continue
