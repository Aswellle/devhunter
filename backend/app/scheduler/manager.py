"""
app/scheduler/manager.py
SchedulerManager：封装 APScheduler 的初始化、Job 注册/移除/暂停/恢复。
使用 BackgroundScheduler（独立线程），与 FastAPI asyncio event loop 完全隔离。
"""
import datetime
import logging
import threading

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.core.config import settings

logger = logging.getLogger(__name__)


class SchedulerManager:
    """
    封装 APScheduler 操作，对外暴露简洁接口。
    策略：以数据库 tasks 表为 Single Source of Truth，
    启动时清空 JobStore 并重新从 DB 加载所有 active 任务。
    """

    def __init__(self) -> None:
        db_url = f"sqlite:///{settings.db_path}"
        self._scheduler = BackgroundScheduler(
            jobstores={
                "default": SQLAlchemyJobStore(url=db_url)
            },
            executors={
                "default": ThreadPoolExecutor(max_workers=settings.scheduler_max_workers)
            },
            job_defaults={
                "coalesce": True,               # 错过多次只补执行一次
                "max_instances": 1,             # 同一 Job 最多 1 个并发实例
                "misfire_grace_time": settings.scheduler_misfire_grace_time,
            },
        )
        self._lock = threading.Lock()
        self._started = False
        # 最近一次对账报告（可观测）：启动对账与周期对账都会刷新
        self._last_reconcile: dict | None = None

    def start(self) -> None:
        if self._started:
            return
        self._scheduler.start()
        self._started = True
        logger.info("Scheduler started (max_workers=%d)", settings.scheduler_max_workers)

    def shutdown(self, wait: bool = True) -> None:
        if not self._started:
            return
        self._scheduler.shutdown(wait=wait)
        self._started = False
        logger.info("Scheduler shut down")

    def restore_jobs(self) -> None:
        """
        从 tasks 表重新加载所有 active 任务并注册 Job。
        启动时调用，确保 Scheduler 与 DB 状态一致。
        """
        # R1: 进程重启恢复 — 先将所有 stale 'running' 记录标记为 'interrupted'
        try:
            from app.repositories.execution_repo import execution_repo
            recovered = execution_repo.recover_stale_executions()
            if recovered:
                logger.info("Recovery: %d stale executions marked as interrupted", recovered)
        except Exception as e:
            logger.error("Failed to recover stale executions: %s", e)

        from app.repositories.task_repo import task_repo

        # 先清空 JobStore（避免旧 Job 与新配置不一致）
        for job in self._scheduler.get_jobs():
            job.remove()

        active_tasks = task_repo.list_active()
        for task in active_tasks:
            try:
                self._add_job(task["id"], task["cron_expression"])
            except Exception as e:
                logger.error("Failed to restore job for task %s: %s", task["id"], e)

        # 注册系统清理 Job：每天凌晨 3:00 UTC 清理 30 天前的软删除数据
        try:
            from app.scheduler.cleanup import cleanup_old_data
            self._scheduler.add_job(
                cleanup_old_data,
                trigger=CronTrigger(hour=3, minute=0, timezone=datetime.timezone.utc),
                id="__system_cleanup__",
                replace_existing=True,
                name="Auto Cleanup (30d)",
            )
        except Exception as e:
            logger.error("Failed to register cleanup job: %s", e)

        # 注册热点增量合并 Job：每小时第 17 分钟执行一次。
        # 采集管线只在写入新条目时聚类，两个不同批次各自创建的单条
        # Thread 不会互相比较；定时合并让热点随报道增多持续收敛。
        try:
            from app.scheduler.jobs import consolidate_threads_job
            self._scheduler.add_job(
                consolidate_threads_job,
                trigger=CronTrigger(minute=17, hour="*", timezone=datetime.timezone.utc),
                id="__system_thread_consolidate__",
                replace_existing=True,
                name="Thread Consolidation (hourly)",
            )
        except Exception as e:
            logger.error("Failed to register thread consolidation job: %s", e)

        # Reddit TTL 清理（PROD-004）：每日 04:10 UTC 删除超期 Reddit 条目
        try:
            from app.scheduler.reddit_retention import reddit_retention_job
            self._scheduler.add_job(
                reddit_retention_job,
                trigger=CronTrigger(hour=4, minute=10, timezone=datetime.timezone.utc),
                id="__system_reddit_retention__",
                replace_existing=True,
                name="Reddit Retention (daily)",
            )
        except Exception as e:
            logger.error("Failed to register reddit retention job: %s", e)

        # 通知投递（PROD-003）：每 5 分钟投递到期待发通知
        try:
            from app.notifications.service import dispatch_deliveries_job
            self._scheduler.add_job(
                dispatch_deliveries_job,
                trigger=IntervalTrigger(minutes=5, timezone=datetime.timezone.utc),
                id="__system_notifications__",
                replace_existing=True,
                name="Notification Delivery (5min)",
            )
        except Exception as e:
            logger.error("Failed to register notification job: %s", e)

        # SCHED: 周期性对账（10 分钟）——DB 是期望状态，JobStore 是投影，
        # add/reschedule/remove 任一失败留下的漂移在这里收敛
        try:
            self._scheduler.add_job(
                scheduler_reconcile_job,
                trigger=IntervalTrigger(minutes=10, timezone=datetime.timezone.utc),
                id="__system_scheduler_reconcile__",
                replace_existing=True,
                name="Scheduler Reconcile (10min)",
            )
        except Exception as e:
            logger.error("Failed to register reconcile job: %s", e)

        # 启动对账：restore 阶段失败的任务立即重试，漂移进入报告
        try:
            self.reconcile()
        except Exception as e:
            logger.error("Scheduler reconcile failed on startup: %s", e)

        logger.info("Restored %d scheduler jobs from DB", len(active_tasks))

    def add_job(self, task_id: str, cron_expression: str) -> None:
        """注册新 Job，若已存在则先移除"""
        with self._lock:
            self._add_job(task_id, cron_expression)

    def _add_job(self, task_id: str, cron_expression: str) -> None:
        """内部：不加锁版本"""
        from app.scheduler.jobs import execute_task

        # 若已存在则先移除（避免重复）
        existing = self._scheduler.get_job(task_id)
        if existing:
            existing.remove()

        trigger = _parse_cron_trigger(cron_expression)
        self._scheduler.add_job(
            execute_task,
            trigger=trigger,
            id=task_id,
            args=[task_id],
            replace_existing=True,
        )
        logger.debug("Job added: %s (cron=%s)", task_id, cron_expression)

    def remove_job(self, task_id: str) -> None:
        with self._lock:
            job = self._scheduler.get_job(task_id)
            if job:
                job.remove()
                logger.debug("Job removed: %s", task_id)

    def pause_job(self, task_id: str) -> None:
        with self._lock:
            job = self._scheduler.get_job(task_id)
            if job:
                job.pause()
                logger.debug("Job paused: %s", task_id)

    def resume_job(self, task_id: str) -> None:
        with self._lock:
            job = self._scheduler.get_job(task_id)
            if job:
                job.resume()
                logger.debug("Job resumed: %s", task_id)

    def reschedule_job(self, task_id: str, cron_expression: str) -> None:
        with self._lock:
            job = self._scheduler.get_job(task_id)
            if job:
                trigger = _parse_cron_trigger(cron_expression)
                job.reschedule(trigger=trigger)
                logger.debug("Job rescheduled: %s → %s", task_id, cron_expression)
            else:
                # Job 不存在则新增
                self._add_job(task_id, cron_expression)

    def trigger_now(self, task_id: str) -> None:
        """
        立即触发一次执行（手动触发）。

        C7: 此 job 使用独立 id（f"{task_id}_manual"），不能复用 task_id ——
        那是常规调度 job 的 id，若替换会连带覆盖其 CronTrigger，导致后续
        定时执行永久失效。因此 APScheduler 的 max_instances=1（按 job id
        生效）不会覆盖"定时执行"与"手动触发"之间的并发场景；真正的互斥保护
        是 jobs.py 中基于 task_id 的进程内锁（acquire_task_lock /
        is_task_running），该锁与 job id 无关，对两种触发方式都有效。
        """
        from app.scheduler.jobs import execute_task
        from apscheduler.triggers.date import DateTrigger
        from datetime import datetime, timezone, timedelta

        run_at = datetime.now(timezone.utc) + timedelta(seconds=1)
        with self._lock:
            self._scheduler.add_job(
                execute_task,
                trigger=DateTrigger(run_date=run_at),
                args=[task_id],
                id=f"{task_id}_manual",
                replace_existing=True,
            )
        logger.info("Manual trigger queued for task %s", task_id)

    def reconcile(self) -> dict:
        """
        对账 DB 期望状态（active tasks）与 Scheduler 实际投影（Jobs）。

        启动时与周期性调用：补注册缺失 Job、重排 Cron 未同步的 trigger、
        移除幽灵 Job；所有失败留在报告里（可观测），不抛异常。
        手动触发残留 Job（*_manual）与系统 Job（__system_*）不在对账范围。
        """
        from app.repositories.task_repo import task_repo

        report: dict = {"added": [], "removed": [], "rescheduled": [], "errors": []}
        try:
            active_tasks = task_repo.list_active()
        except Exception as e:
            report["errors"].append(f"load tasks failed: {e}")
            self._last_reconcile = {**report,
                                    "reconciled_at": datetime.datetime.now(datetime.timezone.utc).isoformat()}
            return report
        active_by_id = {t["id"]: t for t in active_tasks}

        try:
            jobs = {j.id: j for j in self._scheduler.get_jobs()}
        except Exception as e:
            report["errors"].append(f"list jobs failed: {e}")
            self._last_reconcile = {**report,
                                    "reconciled_at": datetime.datetime.now(datetime.timezone.utc).isoformat()}
            return report

        for task_id, task in active_by_id.items():
            job = jobs.get(task_id)
            if job is None:
                try:
                    self._add_job(task_id, task["cron_expression"])
                    report["added"].append(task_id)
                except Exception as e:
                    report["errors"].append(f"{task_id}: add failed: {e}")
                continue
            # Cron 改了但 trigger 未同步（reschedule 曾失败）→ 重排
            try:
                expected = _parse_cron_trigger(task["cron_expression"])
                if str(getattr(job, "trigger", "")) != str(expected):
                    job.reschedule(trigger=expected)
                    report["rescheduled"].append(task_id)
            except Exception as e:
                report["errors"].append(f"{task_id}: reschedule failed: {e}")

        for job_id in jobs:
            if job_id.startswith("__system_") or job_id.endswith("_manual"):
                continue
            if job_id not in active_by_id:
                try:
                    self.remove_job(job_id)
                    report["removed"].append(job_id)
                except Exception as e:
                    report["errors"].append(f"{job_id}: remove failed: {e}")

        self._last_reconcile = {
            **report,
            "reconciled_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        return report

    @property
    def last_reconcile_report(self) -> dict | None:
        return self._last_reconcile

    def drift_report(self) -> dict:
        """当前漂移快照：active 但无 Job 的任务（供 UI 展示"启用但未调度"）。"""
        from app.repositories.task_repo import task_repo

        missing: list[dict] = []
        try:
            active_tasks = task_repo.list_active()
            existing_ids = {j.id for j in self._scheduler.get_jobs()}
            missing = [
                {"task_id": t["id"], "name": t["name"]}
                for t in active_tasks if t["id"] not in existing_ids
            ]
        except Exception as e:
            missing = []
            return {
                "missing_jobs": missing,
                "last_reconcile": self._last_reconcile,
                "scheduler_running": self._started,
                "error": str(e),
            }
        return {
            "missing_jobs": missing,
            "last_reconcile": self._last_reconcile,
            "scheduler_running": self._started,
        }

    def is_running(self, task_id: str) -> bool:
        """检查 Job 是否正在执行（通过内存锁判断）"""
        from app.scheduler.jobs import is_task_running
        return is_task_running(task_id)


def _parse_cron_trigger(cron_expression: str) -> CronTrigger:
    """
    将 5 段 Cron 表达式解析为 APScheduler CronTrigger。
    格式：minute hour day month day_of_week

    C8: 字段数错误、字段值非法（如 "99 * * * *"）均转换为 InvalidCronError
    （400），而不是让 ValueError / APScheduler 自身异常以未处理形式冒泡到
    路由层，变成用户看不懂的 500。
    """
    from app.core.exceptions import InvalidCronError

    parts = cron_expression.strip().split()
    if len(parts) != 5:
        raise InvalidCronError(
            f"Cron 表达式需为 5 段（分 时 日 月 周），实际: {cron_expression!r}"
        )
    minute, hour, day, month, day_of_week = parts
    try:
        return CronTrigger(
            minute=minute,
            hour=hour,
            day=day,
            month=month,
            day_of_week=day_of_week,
            timezone=datetime.timezone.utc,  # stdlib UTC: no pytz pickle dependency
        )
    except ValueError as e:
        raise InvalidCronError(f"Cron 表达式字段值非法: {e}") from e


# 全局单例
scheduler_manager = SchedulerManager()


def scheduler_reconcile_job() -> None:
    """周期对账 Job 的模块级入口。

    APScheduler 的 SQLAlchemyJobStore 会把 Job 的 func 连同绑定对象一起
    pickle；直接注册 self.reconcile 会把整个 SchedulerManager（含
    threading.Lock、已启动的调度器线程）写进 JobStore，序列化失败后任务
    静默不存在。模块级函数只按名字序列化，可正常持久化与恢复。
    """
    scheduler_manager.reconcile()

