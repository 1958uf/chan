"""任务串行互斥、有限排队、可见取消/超时/恢复与本地日历调度。"""
import queue
import threading
import time
import uuid
from datetime import date, timedelta


class TaskInterrupted(Exception):
    """任务已取消、关闭或超时，禁止提交任何任务结果。"""


class TaskManager:
    """单worker提交业务数据，外部调用有界等待且超时后不并发新调用。"""

    def __init__(self, repository, provider, settings, clock, queue_size=16, task_timeout=None):
        """功能：组装任务服务；输入：仓储、可注入源、配置、时钟和边界；输出：服务。"""
        self.repository, self.provider, self.settings, self.clock = repository, provider, settings, clock
        self.pending = queue.Queue(maxsize=queue_size)
        # 历史回填单独串行，不占用原日更worker或改变自动日更逻辑。
        self.history_pending = queue.Queue(maxsize=queue_size)
        self.history_worker = None
        self.history_call_lock = threading.Lock()
        self.task_timeout = task_timeout if task_timeout is not None else getattr(settings, "task_timeout_seconds", 600)
        self.history_timeout = task_timeout if task_timeout is not None else getattr(settings, "history_task_timeout", 600)
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.cancel_events = {}
        self.worker = None
        self.scheduler = None
        self.last_scheduled = None
        self.scheduled_notice = None

    def start(self):
        """功能：恢复中断并启动本地线程；输入：无；输出：无。"""
        with self.lock:
            recovery_message = "进程中断，任务已恢复为失败；可重新提交"
            recovered = False
            for task in self.repository.documents("tasks", limit=10000):
                if task["status"] in ("pending", "running"):
                    task.update(status="failed", message=recovery_message, finished_at=self.clock().isoformat(), error="interrupted")
                    self.repository.put_document("tasks", task["id"], task)
                    recovered = True
            if recovered:
                self.alert("", "task_recovered", "warning", "发现中断任务", recovery_message)
            self.worker = threading.Thread(target=self._work, daemon=True, name="etf-task-worker")
            self.worker.start()
            self.history_worker = threading.Thread(target=self._work, args=(self.history_pending,), daemon=True, name="etf-history-worker")
            self.history_worker.start()
            self.scheduler = threading.Thread(target=self._schedule, daemon=True, name="etf-calendar-scheduler")
            self.scheduler.start()
            self._maintenance_check()

    def close(self):
        """功能：有界关闭并取消未完成任务；输入：无；输出：无。"""
        self.stop_event.set()
        with self.lock:
            for identifier in list(self.cancel_events):
                self.cancel(identifier)
        if self.worker:
            self.worker.join(timeout=2)
        if self.history_worker:
            self.history_worker.join(timeout=2)
        if self.scheduler:
            self.scheduler.join(timeout=2)

    def _maintenance_check(self):
        """功能：启动时检查周维护周期；输入：无；输出：到期则后台线程执行，失败下次启动重试。"""
        try:
            if self.settings.mode != "live":
                return
            from .maintenance import MAINTENANCE_INTERVAL_DAYS
            saved = self.repository.document("metadata", "weekly_maintenance") or {}
            last = date.fromisoformat(saved["last_run"]) if saved.get("last_run") else None
            if last is not None and (self.clock().date() - last).days < MAINTENANCE_INTERVAL_DAYS:
                return
            # 先占位防重复触发；执行失败时回滚为6天前，下次启动即重试。
            self.repository.put_document("metadata", "weekly_maintenance",
                                         {"last_run": self.clock().date().isoformat()})
            threading.Thread(target=self._run_maintenance, daemon=True, name="etf-weekly-maintenance").start()
        except Exception:
            return  # 维护检查失败不影响服务启动。

    def _run_maintenance(self):
        """功能：后台执行周维护并处理失败回滚；输入：无；输出：告警报告或回滚时间戳。"""
        from .maintenance import run_weekly_maintenance
        try:
            run_weekly_maintenance(self)
        except Exception as exc:
            try:
                self.repository.put_document("metadata", "weekly_maintenance",
                                             {"last_run": (self.clock().date() - timedelta(days=6)).isoformat()})
                self.alert("", "weekly_maintenance", "warning", "每周维护失败",
                           f"{type(exc).__name__}: {exc}；下次启动服务将自动重试")
            except Exception:
                pass

    def submit(self, kind, start=None, end=None, codes=None, *, quotes_only=False, interval="day",
               group=None, asset_class=None, schedule_key=None):
        """功能：有界创建兼容行情或目录份额任务；输入：类别、日期、成员筛选及周期；输出：持久化任务。"""
        if kind not in ("refresh", "backfill", "market", "calendar", "catalogue", "shares", "shares_history", "navs", "index"):
            raise ValueError("未知任务类型")
        if kind == "shares_history":
            return self._submit_history(start, end, codes, interval=interval, group=group, asset_class=asset_class)
        if kind == "navs":
            return self._submit_navs(start, end, codes)
        if kind == "index":
            return self._submit_index(start, end)
        if interval not in ("day", "1m", "5m"):
            raise ValueError("周期只能为day/1m/5m")
        minute = interval != "day"
        if minute and (kind not in ("refresh", "backfill") or quotes_only):
            raise ValueError("分钟周期仅适用于refresh/backfill标的行情任务")
        today = self.clock().date()
        for value, maximum in ((group, 40), (asset_class, 30)):
            if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > maximum):
                raise ValueError("分类筛选非法")
        end = end or today
        explicit_start = start is not None
        start = start or (end if minute or kind == "catalogue" else end - timedelta(days=40 if kind in ("refresh", "shares") else 7))
        if start > end or end > today or (end - start).days + 1 > self.settings.max_backfill_days:
            raise ValueError("日期区间颠倒、包含未来或超出回补上限")
        if (group is not None or asset_class is not None) and kind != "shares":
            raise ValueError("分类筛选仅适用于纯份额任务")
        if kind == "catalogue" and codes is not None:
            raise ValueError("目录发现不接受观察池代码筛选")
        etfs = (self.repository.catalogue(classification_status="confirmed", enabled=True, group=group,
                                          asset_class=asset_class, limit=5000) if kind == "shares" else self.repository.etfs())
        if codes is not None and (len(codes) > (5000 if kind == "shares" else 200) or any(not isinstance(code, str) or len(code) != 6 or not code.isascii() or not code.isdigit() for code in codes)):
            raise ValueError("任务代码非法或超出上限")
        known = {etf.code for etf in etfs}
        if codes is not None and (not codes or len(codes) != len(set(codes)) or not set(codes).issubset(known)):
            raise ValueError("标的列表为空、重复或不存在")
        selected = sorted(codes) if codes is not None else [etf.code for etf in etfs if etf.enabled]
        if kind == "catalogue":
            selected = []
        if kind == "shares" and not selected:
            raise ValueError("目录没有符合筛选的已确认且启用成员")
        if len(selected) > (5000 if kind == "shares" else 200):
            raise ValueError("任务成员超出上限")
        if kind == "shares" and not explicit_start:
            latest = self.repository.share_latest_dates(selected, end)
            # 新成员补40自然日，已有成员最近7自然日重复采集，接受上游修订。
            start = min(max(start, latest[code] - timedelta(days=7)) if code in latest else start for code in selected)
        if minute and (codes is None or not selected or len(selected) > 3 or (end - start).days + 1 > 7):
            raise ValueError("分钟任务最多3个ETF、7个自然日，必须明确选择标的")
        task = {"id": uuid.uuid4().hex, "kind": kind, "status": "pending", "progress": 0,
                "message": "等待执行", "created_at": self.clock().isoformat(), "finished_at": None,
                "start": start.isoformat(), "end": end.isoformat(), "codes": selected,
                "errors": [], "count": 0, "interval": interval, "group": group, "asset_class": asset_class,
                "incremental": kind == "shares" and not explicit_start, "schedule_key": schedule_key,
                "scope": kind if kind in ("catalogue", "shares") else "minute" if minute else "quotes" if quotes_only else "full"}
        with self.lock:
            if kind in ("catalogue", "shares", "calendar"):
                for existing in self.repository.documents("tasks", limit=10000):
                    if existing.get("status") in ("pending", "running") and all(existing.get(key) == task.get(key) for key in
                            ("kind", "start", "end", "codes", "scope", "group", "asset_class", "schedule_key")):
                        return existing
            if self.stop_event.is_set():
                raise RuntimeError("任务服务已关闭")
            if self.pending.full():
                raise OverflowError("任务队列已满，请稍后重试")
            self.repository.put_document("tasks", task["id"], task)
            self.cancel_events[task["id"]] = threading.Event()
            self.pending.put_nowait(task["id"])
        return task

    def history_end(self, etfs, *, published=False):
        """功能：选择非未来披露截止；输入：成员、是否仅采用已存披露日；输出：日期，不猜交易日。"""
        now = self.clock()
        cutoff = now.date() if now.hour * 60 + now.minute >= self.settings.daily_update_hour * 60 + self.settings.daily_update_minute else now.date() - timedelta(days=1)
        if published:
            dates = self.repository.share_published_dates([item.code for item in etfs], now.date())
            days = set(self.repository.calendar_days(end=now.date(), limit=10000))
            known = [day for day in dates.values() if day in days]
            if known:
                return max(known)
        days = self.repository.calendar_days(end=cutoff, limit=10000)
        return days[-1] if days and self.repository.calendar_covers(days[-1], cutoff) else cutoff

    def _history_members(self, codes=None, group=None, asset_class=None):
        """功能：选择显式目录代码或确认启用成员；输入：筛选；输出：ETF列表，显式代码优先。"""
        for value, maximum in ((group, 40), (asset_class, 30)):
            if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > maximum):
                raise ValueError("分类筛选非法")
        items = self.repository.catalogue(classification_status=None if codes is not None else "confirmed",
            enabled=None if codes is not None else True, group=group, asset_class=asset_class, limit=5000)
        if codes is not None:
            if not codes or len(codes) > 5000 or len(codes) != len(set(codes)) or any(not isinstance(code, str) or len(code) != 6 or not code.isascii() or not code.isdigit() for code in codes):
                raise ValueError("历史任务代码为空、重复、非法或超出上限")
            known = {item.code for item in items}
            if not set(codes).issubset(known):
                raise ValueError("历史任务成员不在目录或不符合筛选")
            items = [item for item in items if item.code in codes]
        if not items:
            raise ValueError("目录没有符合筛选的历史任务成员")
        return items

    def _submit_index(self, start, end):
        """功能：创建基准指数采集任务；输入：日期区间；输出：持久任务。

        遍历indexes.py全部配置指数（约21个），每指数一次新浪全历史请求；
        断点：指数已采到end前3日内即跳过。
        """
        from ..providers.indexes import INDEX_MAP
        today = self.clock().date()
        right = end or today
        left = start or (right - timedelta(days=6))
        if type(left) is not date or type(right) is not date or left > right or right > today or (right - left).days > 3660:
            raise ValueError("指数任务日期非法、颠倒、包含未来或超过3660日上限")
        task = {"id": uuid.uuid4().hex, "kind": "index", "scope": "index", "status": "pending",
                "start": left.isoformat(), "end": right.isoformat(), "codes": sorted(INDEX_MAP),
                "interval": "day", "group": None, "asset_class": None, "progress": 0, "count": 0, "errors": [],
                "created_at": self.clock().isoformat(), "finished_at": None, "message": "基准指数采集等待执行"}
        with self.lock:
            for existing in self.repository.documents("tasks", limit=10000):
                if existing.get("kind") == "index" and existing.get("status") in ("pending", "running"):
                    raise OverflowError("已有指数任务在执行，请等待完成")
            self.repository.put_document("tasks", task["id"], task)
            self.cancel_events[task["id"]] = threading.Event()
            self.history_pending.put_nowait(task["id"])
        return task

    def _submit_navs(self, start, end, codes):
        """功能：创建净值采集任务走历史队列；输入：日期区间与可选成员；输出：持久任务。

        默认最近7个自然日滚动窗口（覆盖晚出净值与跨境T-1）；历史回填显式传更早start，
        上限3660日。断点逻辑：每只已采到end前3日内即跳过，超时后resume续跑。
        """
        today = self.clock().date()
        right = end or today
        left = start or (right - timedelta(days=6))
        if type(left) is not date or type(right) is not date or left > right or right > today or (right - left).days > 3660:
            raise ValueError("净值任务日期非法、颠倒、包含未来或超过3660日上限")
        etfs = self.repository.catalogue(classification_status="confirmed", enabled=True, limit=5000)
        if codes is not None:
            known = {item.code for item in etfs}
            if not codes or len(codes) != len(set(codes)) or not set(codes).issubset(known):
                raise ValueError("净值任务标的为空、重复或不在启用池中")
            etfs = [item for item in etfs if item.code in set(codes)]
        if not etfs:
            raise ValueError("目录没有已确认且启用的净值任务成员")
        task = {"id": uuid.uuid4().hex, "kind": "navs", "scope": "navs", "status": "pending",
                "start": left.isoformat(), "end": right.isoformat(), "codes": [item.code for item in etfs],
                "interval": "day", "group": None, "asset_class": None, "progress": 0, "count": 0, "errors": [],
                "created_at": self.clock().isoformat(), "finished_at": None, "message": "净值采集等待执行"}
        with self.lock:
            for existing in self.repository.documents("tasks", limit=10000):
                if existing.get("kind") == "navs" and existing.get("status") in ("pending", "running"):
                    raise OverflowError("已有净值任务在执行，请等待完成")
            self.repository.put_document("tasks", task["id"], task)
            self.cancel_events[task["id"]] = threading.Event()
            self.history_pending.put_nowait(task["id"])
        return task

    def _submit_history(self, start, end, codes, *, interval="day", group=None, asset_class=None, resumed_from=None):
        """功能：创建独立历史目标不受短期366日限制；输入：目标、成员和续跑来源；输出：持久任务。"""
        if interval != "day":
            raise ValueError("历史份额仅支持day周期")
        etfs = self._history_members(codes, group, asset_class)
        left = start or getattr(self.settings, "history_start", date(2024, 1, 1))
        right = end or self.history_end(etfs)
        if type(left) is not date or type(right) is not date or left > right or right > self.clock().date() or (right - left).days > 10000:
            raise ValueError("历史目标日期非法、颠倒、包含未来或超过10000日安全边界")
        task = {"id": uuid.uuid4().hex, "kind": "shares_history", "scope": "shares_history", "status": "pending",
                "start": str(left), "end": str(right), "codes": [item.code for item in etfs], "interval": "day",
                "group": group, "asset_class": asset_class, "progress": 0, "count": 0, "errors": [],
                "created_at": self.clock().isoformat(), "finished_at": None, "message": "历史缺口待核验",
                "resumed_from": resumed_from}
        with self.lock:
            if self.stop_event.is_set():
                raise RuntimeError("任务服务已关闭")
            for existing in self.repository.documents("tasks", limit=10000):
                if existing.get("status") in ("pending", "running") and all(existing.get(key) == task.get(key) for key in ("kind", "start", "end", "codes")):
                    return existing
            if self.history_pending.full():
                raise OverflowError("历史任务队列已满，请稍后重试")
            self.repository.save_records({}, self.clock(), history={"etfs": etfs, "start": left, "end": right, "task_id": task["id"]})
            task["history_progress"] = self.repository.history_progress(etfs, left, right)["per_code"]
            self.repository.put_document("tasks", task["id"], task)
            self.cancel_events[task["id"]] = threading.Event()
            self.history_pending.put_nowait(task["id"])
        return task

    def resume(self, identifier):
        """功能：按原历史目标重新检查并续缺口；输入：任务ID；输出：新任务或原运行任务。"""
        task = self.repository.document("tasks", identifier)
        if task is None:
            raise LookupError("任务不存在")
        if task.get("kind") != "shares_history":
            raise ValueError("仅历史份额任务支持续跑")
        if task["status"] in ("pending", "running"):
            return task
        return self._submit_history(date.fromisoformat(task["start"]), date.fromisoformat(task["end"]), task["codes"],
            group=task.get("group"), asset_class=task.get("asset_class"), resumed_from=identifier)

    def cancel(self, identifier):
        """功能：幂等取消；输入：任务ID；输出：是否存在。"""
        with self.lock:
            task = self.repository.document("tasks", identifier)
            if not task:
                return False
            if task["status"] in ("pending", "running"):
                event = self.cancel_events.get(identifier)
                if event:
                    event.set()
                task.update(status="cancelled", message="已取消；已安全提交的分市结果保留，后续结果不再提交" if task.get("kind") in ("shares", "catalogue", "shares_history") else "已取消；未提交采集结果", finished_at=self.clock().isoformat())
                self.repository.put_document("tasks", identifier, task)
            return True

    def _update(self, identifier, **values):
        """功能：互斥更新任务状态；输入：ID与变更；输出：当前任务。"""
        with self.lock:
            task = self.repository.document("tasks", identifier)
            if task["status"] == "cancelled":
                raise TaskInterrupted("已取消")
            task.update(values)
            self.repository.put_document("tasks", identifier, task)
            return task

    def _check(self, event, deadline):
        """功能：校验执行预算；输入：取消事件与单调截止；输出：无或中断异常。"""
        if self.stop_event.is_set() or event.is_set():
            raise TaskInterrupted("已取消")
        if time.monotonic() >= deadline:
            raise TimeoutError("任务执行超时")

    def _invoke(self, identifier, name, args, event, deadline, *, callback=None):
        """功能：隔离外部阻塞并保证互斥；输入：方法及预算；输出：源结果或真实异常。"""
        result = queue.Queue(maxsize=1)

        def call():
            """功能：执行注入源；输入：闭包方法参数；输出：结果进入队列。"""
            try:
                result.put((True, (callback or getattr(self.provider, name))(*args)))
            except Exception as exc:
                result.put((False, exc))

        caller = threading.Thread(target=call, daemon=True, name="etf-provider-call")
        caller.start()
        while caller.is_alive():
            try:
                self._check(event, deadline)
            except (TaskInterrupted, TimeoutError) as exc:
                if isinstance(exc, TimeoutError):
                    self._update(identifier, status="timeout", message=str(exc), error=str(exc), finished_at=self.clock().isoformat())
                    self._source(name, False, str(exc))
                # 无法安全终止Python线程。状态立即可见，保持单worker互斥直至外部有界调用结束。
                while caller.is_alive() and not self.stop_event.wait(.05):
                    pass
                raise
            caller.join(timeout=.05)
        self._check(event, deadline)
        success, value = result.get_nowait()
        if not success:
            raise value
        if not isinstance(value, list):
            raise ValueError(f"{name}返回非列表，违背provider契约")
        return value

    def _source(self, source, success, message="", count=0):
        """功能：保存源健康与本地故障告警；输入：状态和消息；输出：无。"""
        previous = self.repository.document("sources", source) or {}
        state = {"source": source, "status": "ok" if success and count else "empty" if success else "error",
                 "last_success": self.clock().isoformat() if success and count else previous.get("last_success"),
                 "checked_at": self.clock().isoformat(), "error": "" if success else message,
                 "message": message or ("有效空结果" if success and count == 0 else "采集成功"), "count": count}
        self.repository.put_document("sources", source, state)
        if not success:
            self.alert("", "source_error", "error", f"{source}数据源失败", message, source)

    def alert(self, code, kind, severity, title, message, suffix=""):
        """功能：发送带冷却去重的本地告警；输入：业务信息；输出：是否新建。"""
        value = {"id": uuid.uuid4().hex, "code": code, "kind": kind, "severity": severity,
                 "title": title, "message": message, "created_at": self.clock().isoformat(), "acknowledged": False}
        return self.repository.emit_alert(value, f"{code}:{kind}:{suffix}", self.settings.alert_cooldown_seconds)

    def _work(self, pending=None):
        """功能：串行消费各自队列；输入：可选历史队列；输出：持久化状态和原子业务写入。"""
        pending = pending if pending is not None else self.pending
        while not self.stop_event.is_set():
            try:
                identifier = pending.get(timeout=.1)
            except queue.Empty:
                continue
            try:
                self._execute(identifier)
            except TaskInterrupted:
                pass
            except Exception as exc:
                task = self.repository.document("tasks", identifier)
                if task and task["status"] not in ("cancelled", "timeout"):
                    self._update(identifier, status="timeout" if isinstance(exc, TimeoutError) else "failed", message=str(exc), error=str(exc), finished_at=self.clock().isoformat())
                    self.alert("", "task_error", "error", "后台任务失败", str(exc), task["kind"])
            finally:
                with self.lock:
                    self.cancel_events.pop(identifier, None)
                pending.task_done()

    def _execute(self, identifier):
        """功能：构建采集计划并原子提交；输入：任务ID；输出：任务完成状态。"""
        from datetime import date
        task = self._update(identifier, status="running", message="正在采集", started_at=self.clock().isoformat())
        event = self.cancel_events[identifier]
        if task["kind"] == "shares_history":
            return self._execute_history(task, event, time.monotonic() + self.history_timeout)
        if task["kind"] == "navs":
            return self._execute_navs(task, event, time.monotonic() + self.history_timeout)
        if task["kind"] == "index":
            return self._execute_index(task, event, time.monotonic() + self.history_timeout)
        deadline = time.monotonic() + self.task_timeout
        start, end = date.fromisoformat(task["start"]), date.fromisoformat(task["end"])
        if task["kind"] in ("shares", "catalogue"):
            return self._execute_shares_mainline(task, start, end, event, deadline)
        etfs = [item for item in self.repository.etfs() if item.code in task["codes"]]
        plan = []
        kind = task["kind"]
        if task.get("scope") == "minute":
            plan.extend(("bars", (etf, start, end, task["interval"])) for etf in etfs)
        elif kind == "refresh" and task.get("scope") == "quotes":
            plan.append(("quotes", (etfs,)))
        elif kind in ("refresh", "backfill"):
            # 完整刷新和回补必须自行闭环日历，不要求用户先手工初始化。
            plan.append(("calendar", (start, end)))
            plan.append(("shares", (start, end, etfs)))
            if kind == "refresh":
                plan.append(("quotes", (etfs,)))
            for etf in etfs:
                plan.append(("bars", (etf, start, end)))
            plan.append(("market", (start, end)))
        else:
            plan.append((kind, (start, end)))
        batches, errors, calendar = {}, [], None
        for index, (name, args) in enumerate(plan):
            self._check(event, deadline)
            try:
                records = self._invoke(identifier, name, args, event, deadline)
                if name == "calendar":
                    if any(not isinstance(day, date) or not start <= day <= end for day in records):
                        raise ValueError("日历源返回非法或区间外日期")
                    calendar = records
                else:
                    # 提前校验可见失败；整批写入前不允许未规范模型混入。
                    from ..storage.repository import RECORD_MODELS
                    records = [RECORD_MODELS[name].model_validate(record.model_dump() if hasattr(record, "model_dump") else record) for record in records]
                    if task.get("scope") == "minute" and len(records) > 1680:
                        raise ValueError("分钟源单标的返回超过7日×240条的有界上限")
                    allowed_codes = {item.code for item in etfs}
                    for record in records:
                        if not record.source.strip() or len(record.source) > 200 or (hasattr(record, "code") and not record.code.isascii()):
                            raise ValueError("源返回缺失来源或非法代码")
                        if hasattr(record, "code") and record.code not in allowed_codes:
                            raise ValueError("源返回非请求标的")
                        record_date = getattr(record, "trade_date", None)
                        if record_date and not start <= record_date <= end:
                            raise ValueError("源返回区间外日期")
                        stamp = getattr(record, "time", getattr(record, "quote_time", None))
                        if stamp and stamp.date() > self.clock().date():
                            raise ValueError("源返回未来行情")
                        if name == "bars" and not start <= record.time.date() <= end:
                            raise ValueError("源返回区间外K线")
                        if name == "bars" and record.interval != task.get("interval", "day"):
                            raise ValueError("源返回K线周期与任务请求不匹配")
                        if name == "bars" and record.interval != "day" and record.time > self.clock():
                            raise ValueError("源返回尚未发生的分钟K线")
                        if self.settings.mode == "live" and record.quality == "demo":
                            raise ValueError("真实模式禁止写入演示源记录")
                    batches.setdefault(name, []).extend(records)
                self._source(name, True, count=len(records))
                for source in {record.source for record in records if hasattr(record, "source")}:
                    self._source(source, True, count=sum(record.source == source for record in records))
            except (TaskInterrupted, TimeoutError):
                raise
            except Exception as exc:
                source = getattr(exc, "source", name)
                if getattr(exc, "status", "error") == "empty":
                    self._source(source, True, str(exc), count=0)
                else:
                    message = f"{name}: {exc}"
                    errors.append({"source": source, "message": message})
                    self._source(source, False, message)
            self._update(identifier, progress=round((index + 1) / max(1, len(plan)) * 90),
                         message=f"完成 {index + 1}/{len(plan)} 个采集步骤", errors=errors)
        for source in {error["source"] for error in errors}:
            self._source(source, False, "；".join(error["message"] for error in errors if error["source"] == source))
        with self.lock:
            self._check(event, deadline)
            calendar_request = (start, end, getattr(self.provider, "source", "provider.calendar")) if calendar is not None else None
            changed = self.repository.save_records(batches, self.clock(), calendar=calendar, calendar_request=calendar_request)
            total = sum(map(len, batches.values())) + len(calendar or [])
            status = "partial" if errors and total else "failed" if errors else "empty" if total == 0 else "completed"
            self._update(identifier, status=status, progress=100, count=total, changed=changed,
                         message="；".join(error["message"] for error in errors) if errors else "有效空结果" if total == 0 else "采集完成",
                         errors=errors, finished_at=self.clock().isoformat())
        self.check_share_alerts(etfs)

    def _invoke_history(self, task, name, args, event, deadline):
        """功能：调用历史源并兼容部分返回契约；输入：任务、方法和预算；输出：records/missing_codes字典。"""
        def callback(*values):
            """功能：隔离历史源串行和契约适配；输入：调用参数；输出：供既有调用器校验的单元素列表。"""
            with self.history_call_lock:
                self._check(event, deadline)
                if name == "calendar":
                    return self.provider.calendar(*values)
                if callable(getattr(self.provider, "shares_partial", None)):
                    result = self.provider.shares_partial(*values)
                    if not isinstance(result, dict) or not isinstance(result.get("records"), list) or not isinstance(result.get("missing_codes"), list):
                        raise ValueError("shares_partial返回违背records/missing_codes契约")
                else:
                    result = {"records": self.provider.shares(*values), "missing_codes": []}
                    if not isinstance(result["records"], list):
                        raise ValueError("shares返回非列表")
                return [result]
        result = self._invoke(task["id"], "calendar" if name == "calendar" else "shares_history", args, event, deadline, callback=callback)
        return result if name == "calendar" else result[0]

    def _execute_index(self, task, event, deadline):
        """功能：逐组采集基准指数日线；输入：任务与预算；输出：断点保存。"""
        from ..providers.indexes import INDEX_MAP
        identifier = task["id"]
        start, end = date.fromisoformat(task["start"]), date.fromisoformat(task["end"])
        errors, saved, processed = [], 0, 0
        for group in sorted(INDEX_MAP):
            self._check(event, deadline)
            processed += 1
            try:
                latest = self.repository.records("index", group, end=end, limit=1, newest=True)
                if latest and latest[0].trade_date >= end - timedelta(days=3):
                    continue
                records = self._invoke(identifier, "index_bars", (group, start, end), event, deadline)
                with self.lock:
                    self._check(event, deadline)
                    self.repository.save_records({"index": records}, self.clock())
                    saved += len(records)
                    self._update(identifier, count=saved, progress=round(processed / len(INDEX_MAP) * 95),
                                 message=f"指数已处理 {processed}/{len(INDEX_MAP)} 组，新增 {saved} 条")
            except (TaskInterrupted, TimeoutError):
                raise
            except Exception as exc:
                errors.append({"source": "sina:index", "code": group, "message": str(exc)[:200]})
        with self.lock:
            self._update(identifier, status="completed" if not errors else "partial", progress=100,
                         count=saved, errors=errors,
                         message=f"基准指数采集完成：{len(INDEX_MAP)} 组，新增 {saved} 条",
                         finished_at=self.clock().isoformat())

    def _execute_navs(self, task, event, deadline):
        """功能：逐只采集净值并双源交叉校验；输入：任务与预算；输出：断点保存与校验告警。"""
        from ..models import NavRecord
        identifier = task["id"]
        start, end = date.fromisoformat(task["start"]), date.fromisoformat(task["end"])
        etfs = [item for item in self.repository.catalogue(classification_status="confirmed", enabled=True, limit=5000)
                if item.code in set(task["codes"])]
        errors, saved, processed = [], 0, 0
        for etf in etfs:
            self._check(event, deadline)
            processed += 1
            try:
                # 断点：区间头尾都有数据才视为已采（防止仅尾部兜底记录导致整段误跳）。
                latest = self.repository.records("navs", etf.code, end=end, limit=1, newest=True)
                if latest and latest[0].trade_date >= end - timedelta(days=3):
                    earliest = self.repository.records("navs", etf.code, start=start, limit=1)
                    if earliest and earliest[0].trade_date <= start + timedelta(days=7):
                        continue
                records = self._invoke(identifier, "navs", (etf, start, end), event, deadline)
                with self.lock:
                    self._check(event, deadline)
                    self.repository.save_records({"navs": records}, self.clock())
                    saved += len(records)
                    self._update(identifier, count=saved, progress=round(processed / max(1, len(etfs)) * 90),
                                 message=f"净值已处理 {processed}/{len(etfs)} 只，新增 {saved} 条")
            except (TaskInterrupted, TimeoutError):
                raise
            except Exception as exc:
                errors.append({"source": getattr(exc, "source", "navs"), "code": etf.code, "message": str(exc)[:200]})
        # 双源交叉校验：同花顺快照比对最新日净值，不一致告警，东财缺失时兜底写入。
        mismatches, fallback_saved = [], 0
        try:
            self._check(event, deadline)
            snapshot = self._invoke(identifier, "navs_snapshot", (), event, deadline,
                                    callback=lambda: [self.provider.navs_snapshot()])[0]
            fallbacks = []
            for etf in etfs:
                latest = self.repository.records("navs", etf.code, limit=1, newest=True)
                sample = snapshot.get(etf.code)
                if not latest or not sample:
                    continue
                nav, day, _ = sample
                if latest[0].trade_date == day:
                    if abs(latest[0].nav - nav) / nav > 0.005:
                        mismatches.append(f"{etf.code}（{day}）东财{latest[0].nav} vs 同花顺{nav}")
                elif day > latest[0].trade_date:
                    fallbacks.append(NavRecord(code=etf.code, trade_date=day, nav=nav,
                        source="ths:navs", fetched_at=self.clock(), quality="valid"))
            if fallbacks:
                with self.lock:
                    self._check(event, deadline)
                    self.repository.save_records({"navs": fallbacks}, self.clock())
                    fallback_saved = len(fallbacks)
        except (TaskInterrupted, TimeoutError):
            raise
        except Exception as exc:
            errors.append({"source": "ths:navs", "message": f"双源校验失败: {str(exc)[:150]}"})
        message = (f"净值采集完成：{len(etfs)} 只，新增 {saved} 条"
                   + (f"，同花顺兜底 {fallback_saved} 条" if fallback_saved else "")
                   + (f"，双源不一致 {len(mismatches)} 项待核验" if mismatches else ""))
        if mismatches:
            self.alert("", "nav_mismatch", "warning", "净值双源不一致待核验", "；".join(mismatches[:10]))
        with self.lock:
            self._update(identifier, status="completed" if not errors else "partial", progress=100,
                         count=saved, errors=errors, message=message, finished_at=self.clock().isoformat())

    def _execute_history(self, task, event, deadline):
        """功能：逐市七日补齐上市后全历史并持久续点；输入：历史任务和预算；输出：逐ETF真实完成/部分/查询失败。"""
        from ..models import ShareRecord
        identifier = task["id"]
        start, end = date.fromisoformat(task["start"]), date.fromisoformat(task["end"])
        etfs = self._history_members(task["codes"], task.get("group"), task.get("asset_class"))
        context = {"etfs": etfs, "start": start, "end": end, "task_id": identifier}
        count, changed, errors, windows = 0, 0, [], []
        try:
            # 日历按有界区间闭环；日历失败不猜工作日且保留所有待补窗口。
            cursor = min((max(start, item.listed_on) if item.listed_on else start for item in etfs), default=start)
            calendar_chunk = min(366, self.settings.max_backfill_days)
            while cursor <= end:
                right = min(end, cursor + timedelta(days=calendar_chunk - 1))
                self._check(event, deadline)
                if not self.repository.calendar_covers(cursor, right):
                    try:
                        days = self._invoke_history(task, "calendar", (cursor, right), event, deadline)
                        if any(type(day) is not date or not cursor <= day <= right for day in days):
                            raise ValueError("历史日历源返回非法或区间外日期")
                        with self.lock:
                            self._check(event, deadline)
                            self.repository.save_records({}, self.clock(), calendar=days,
                                calendar_request=(cursor, right, getattr(self.provider, "source", "provider.calendar")), history=context)
                    except (TaskInterrupted, TimeoutError):
                        raise
                    except Exception as exc:
                        errors.append({"source": "calendar", "message": str(exc)})
                        with self.lock:
                            self.repository.save_records({}, self.clock(), history={**context,
                                "window": {"start": str(cursor), "end": str(right)},
                                "diagnostics": {item.code: {"status": "queryFailed", "message": f"日历未闭环：{exc}"} for item in etfs}})
                        break
                cursor = right + timedelta(days=1)
            else:
                progress = self.repository.history_progress(etfs, start, end)["per_code"]
                plan = []
                for exchange in ("sh", "sz"):
                    members = [item for item in etfs if item.exchange == exchange]
                    if not members:
                        continue
                    left = min(date.fromisoformat(progress[item.code]["target_start"]) for item in members)
                    while left <= end:
                        right = min(end, left + timedelta(days=min(7, self.settings.max_backfill_days) - 1))
                        needed = [item for item in members if any(left <= date.fromisoformat(day) <= right for day in progress[item.code]["gaps"])]
                        if needed:
                            plan.append((exchange, left, right, needed))
                        left = right + timedelta(days=1)
                empty_streak = {"sh": 0, "sz": 0}
                current = progress.copy()
                for index, (exchange, left, right, members) in enumerate(plan):
                    self._check(event, deadline)
                    if empty_streak[exchange] >= 3:
                        continue
                    diagnostics, values = {}, []
                    try:
                        result = self._invoke_history(task, "shares", (left, right, members), event, deadline)
                        allowed = {item.code: item for item in members}
                        missing_codes = result["missing_codes"]
                        if any(not isinstance(code, str) or code not in allowed for code in missing_codes):
                            raise ValueError("历史源missing_codes含非请求成员")
                        if len(result["records"]) > len(members) * 7 * 4:
                            raise ValueError("历史份额响应超过七日窗口安全上限")
                        identities, trading = set(), set(self.repository.calendar_days(start=left, end=right))
                        for raw in result["records"]:
                            code = getattr(raw, "code", None) if hasattr(raw, "model_dump") else raw.get("code") if isinstance(raw, dict) else None
                            try:
                                item = ShareRecord.model_validate(raw.model_dump() if hasattr(raw, "model_dump") else raw)
                                member = allowed.get(item.code)
                                identity = (item.code, item.trade_date, item.source)
                                if member is None or item.trade_date not in trading or identity in identities:
                                    raise ValueError("非请求成员、非交易日或重复业务键")
                                if (member.listed_on and item.trade_date < member.listed_on) or (member.delisted_on and item.trade_date >= member.delisted_on):
                                    raise ValueError("记录超出成员上市范围")
                                if not item.source.strip() or len(item.source) > 200 or item.fetched_at > self.clock() or (self.settings.mode == "live" and item.quality == "demo"):
                                    raise ValueError("来源、采集时刻或真实模式质量非法")
                                identities.add(identity)
                                values.append(item)
                            except Exception as exc:
                                if code in allowed:
                                    diagnostics[code] = {"status": "queryFailed", "message": str(exc)}
                                else:
                                    errors.append({"source": f"shares_history.{exchange}", "message": str(exc)})
                        for member in members:
                            valid = {item.trade_date for item in values if item.code == member.code and item.quality in ("valid", "demo")}
                            required = {day for day in trading if (member.listed_on is None or day >= member.listed_on) and (member.delisted_on is None or day < member.delisted_on)}
                            diagnostics.setdefault(member.code, {"status": "queryFailed" if member.code in missing_codes or not valid else "completed" if required <= valid else "partial",
                                "count": len(valid), "message": "源没有返回有效记录，缺口保留待续跑" if not valid else "窗口数据已保存，完整性按数据库重新核验"})
                        valid_count = sum(item.quality in ("valid", "demo") for item in values)
                        empty_streak[exchange] = 0 if valid_count else empty_streak[exchange] + 1
                    except (TaskInterrupted, TimeoutError):
                        raise
                    except Exception as exc:
                        empty_streak[exchange] += 1
                        diagnostics = {item.code: {"status": "queryFailed", "message": str(exc)} for item in members}
                    with self.lock:
                        self._check(event, deadline)
                        batch_changed = self.repository.save_records({"shares": values}, self.clock(), history={**context,
                            "etfs": members, "window": {"exchange": exchange, "start": str(left), "end": str(right)}, "diagnostics": diagnostics})
                        count += len(values)
                        changed += batch_changed
                        windows.append({"exchange": exchange, "start": str(left), "end": str(right), "count": len(values), "diagnostics": diagnostics})
                        errors.extend({"source": f"shares_history.{exchange}", "code": code, "message": value["message"]}
                                      for code, value in diagnostics.items() if value["status"] == "queryFailed")
                        current.update(self.repository.history_progress(members, start, end)["per_code"])
                        self._update(identifier, progress=round((index + 1) / max(1, len(plan)) * 90), count=count, changed=changed,
                            history_progress=current, errors=errors, exchanges=windows, message=f"已安全处理历史窗口{index + 1}/{len(plan)}；连续三次空返回停止该市，需手动续跑")
            with self.lock:
                self._check(event, deadline)
                self.repository.save_records({}, self.clock(), history=context)
                progress = self.repository.history_progress(etfs, start, end)["per_code"]
                completed = all(item["status"] == "completed" for item in progress.values())
                available = any(item["available_count"] for item in progress.values())
                status = "completed" if completed else "partial" if available or any(item["listing_status"] == "pending_verification" for item in progress.values()) else "failed"
                self._update(identifier, status=status, progress=100, count=count, changed=changed, history_progress=progress,
                    errors=errors, exchanges=windows, finished_at=self.clock().isoformat(),
                    message="历史目标已完整核验" if completed else "历史仍有缺口或上市日期待核验；可手动resume续跑，已提交窗口保留")
        finally:
            # 取消/超时/进程关闭时也发布数据库真实进度，不覆盖既有终态。
            with self.lock:
                current = self.repository.document("tasks", identifier)
                if current:
                    current.update(history_progress=self.repository.history_progress(etfs, start, end)["per_code"], count=count, changed=changed)
                    self.repository.put_document("tasks", identifier, current)

    def _execute_shares_mainline(self, task, start, end, event, deadline):
        """功能：逐市短窗口独立提交目录或纯份额；输入：任务、边界和预算；输出：终态，失败不丢已提交数据。"""
        from datetime import date
        from ..models import ETF, ShareRecord
        identifier, kind = task["id"], task["kind"]
        errors, results, changed, count = [], [], 0, 0
        if kind == "shares":
            etfs = [item for item in self.repository.catalogue(classification_status="confirmed", enabled=True,
                    group=task.get("group"), asset_class=task.get("asset_class"), limit=5000) if item.code in task["codes"]]
            if not etfs:
                raise ValueError("执行时目录没有仍确认且启用的请求成员")
            # 日历先闭环；未知或失败时不猜工作日、不继续份额采集。
            if not self.repository.calendar_covers(start, end):
                try:
                    days = self._invoke(identifier, "calendar", (start, end), event, deadline)
                    if any(type(day) is not date or not start <= day <= end for day in days):
                        raise ValueError("日历源返回非法或区间外日期")
                    with self.lock:
                        self._check(event, deadline)
                        self.repository.save_calendar(days, start=start, end=end,
                            source=getattr(self.provider, "source", "provider.calendar"), fetched_at=self.clock())
                    self._source("calendar", True, count=len(days))
                except (TaskInterrupted, TimeoutError):
                    raise
                except Exception as exc:
                    self._source(getattr(exc, "source", "calendar"), False, str(exc))
                    raise ValueError(f"交易日历未闭环，停止纯份额采集：{exc}") from exc
        else:
            etfs = []
        plan = []
        for exchange in ("sh", "sz"):
            members = [item for item in etfs if item.exchange == exchange]
            if kind == "catalogue":
                plan.append((exchange, end, end, []))
                continue
            if not members:
                continue
            left = start
            if task.get("incremental"):
                latest = self.repository.share_latest_dates([item.code for item in members], end)
                left = min(max(start, latest[item.code] - timedelta(days=7)) if item.code in latest else start for item in members)
            while left <= end:
                right = min(end, left + timedelta(days=6))
                window_members = [item for item in members if item.listed_on is None or right >= item.listed_on]
                if window_members and self.repository.calendar_days(start=left, end=right):
                    plan.append((exchange, left, right, window_members))
                left = right + timedelta(days=1)
        for index, (exchange, left, right, members) in enumerate(plan):
            self._check(event, deadline)
            source = f"{kind}.{exchange}"
            try:
                if kind == "catalogue":
                    if hasattr(self.provider, "catalogue"):
                        callback = self.provider.catalogue
                    else:
                        from ..providers.catalogue import fetch_catalogue
                        def callback(as_of, market):
                            """功能：调用逐市目录契约；输入：截止日、交易所；输出：规范目录列表。"""
                            return fetch_catalogue(self.provider, as_of, exchange=market)
                    values = self._invoke(identifier, source, (end, exchange), event, deadline, callback=callback)
                    values = [ETF.model_validate(item.model_dump() if hasattr(item, "model_dump") else item) for item in values]
                    if len(values) > 5000:
                        raise ValueError("目录源响应超过5000上限")
                    for item in values:
                        if item.exchange != exchange or not item.code.isascii() or not ((exchange == "sh" and item.code.startswith(("5", "6"))) or (exchange == "sz" and item.code.startswith("1"))):
                            raise ValueError("目录源代码与请求交易所不匹配")
                        if not item.catalogue_source or not item.catalogue_source.strip() or item.discovered_at is None or item.discovered_at.tzinfo is None or item.discovered_at > self.clock():
                            raise ValueError("目录缺少来源或有效发现时刻")
                        if self.settings.mode == "live" and item.catalogue_source.startswith("demo"):
                            raise ValueError("真实模式禁止演示目录")
                    with self.lock:
                        self._check(event, deadline)
                        batch_changed = self.repository.sync_catalogue(values)
                else:
                    values = self._invoke(identifier, source, (left, right, members), event, deadline, callback=self.provider.shares)
                    if len(values) > len(members) * 7 * 4:
                        raise ValueError("份额源单窗口响应超过有界上限")
                    values = [ShareRecord.model_validate(item.model_dump() if hasattr(item, "model_dump") else item) for item in values]
                    allowed = {item.code for item in members}
                    identities = set()
                    trading_days = set(self.repository.calendar_days(start=left, end=right))
                    for item in values:
                        identity = (item.code, item.trade_date, item.source)
                        if identity in identities:
                            raise ValueError("份额源返回重复业务键")
                        identities.add(identity)
                        if item.trade_date not in trading_days:
                            raise ValueError("份额源返回非已确认交易日记录")
                        if item.code not in allowed or not item.code.isascii() or not left <= item.trade_date <= right:
                            raise ValueError("份额源返回非请求成员或区间外日期")
                        if not item.source.strip() or len(item.source) > 200 or item.fetched_at > self.clock():
                            raise ValueError("份额来源或采集时刻非法")
                        if self.settings.mode == "live" and item.quality == "demo":
                            raise ValueError("真实模式禁止写入演示份额")
                    with self.lock:
                        self._check(event, deadline)
                        batch_changed = self.repository.save_records({"shares": values}, self.clock())
                changed += batch_changed
                count += len(values)
                results.append({"exchange": exchange, "start": str(left), "end": str(right), "status": "ok" if values else "empty", "count": len(values), "changed": batch_changed})
                self._source(source, True, count=len(values))
                if kind == "catalogue":
                    batch_sources = {getattr(item, "catalogue_source", None) for item in values} - {None}
                else:
                    batch_sources = {item.source for item in values}
                if not values:
                    raise ValueError("交易日请求返回空结果，不能标记日更成功")
                if kind == "shares":
                    expected = self.repository.calendar_days(start=left, end=right)[-1]
                    available = {(item.code, item.trade_date) for item in values if item.quality in ("valid", "demo")}
                    required = {(member.code, day) for member in members for day in trading_days
                                if member.listed_on is None or day >= member.listed_on}
                    if not required.issubset(available):
                        raise ValueError(f"窗口交易日缺少{len(required - available)}个有效成员日记录（末日{expected}）；已保存可用记录")
                for actual_source in batch_sources:
                    self._source(actual_source, True, count=len(values))
            except (TaskInterrupted, TimeoutError):
                raise
            except Exception as exc:
                actual_source = getattr(exc, "source", source)
                message = f"{exchange} {left}~{right}: {exc}"
                errors.append({"exchange": exchange, "start": str(left), "end": str(right), "source": actual_source, "message": message})
                results.append({"exchange": exchange, "start": str(left), "end": str(right), "status": "error", "message": message})
                self._source(actual_source, False, message)
            self._update(identifier, progress=round((index + 1) / max(1, len(plan)) * 90),
                         count=count, changed=changed, errors=errors, exchanges=results,
                         message=f"已安全处理{index + 1}/{len(plan)}个分市窗口")
        for failed_source in {item["source"] for item in errors}:
            self._source(failed_source, False, "；".join(item["message"] for item in errors if item["source"] == failed_source))
        with self.lock:
            self._check(event, deadline)
            status = "partial" if errors and count else "failed" if errors else "completed" if count or not plan else "empty"
            if status == "completed" and kind == "shares":
                self.repository.put_document("metadata", "shares_last_success", {"date": str(end),
                    "task_id": identifier, "codes": task["codes"], "completed_at": self.clock().isoformat()})
            if status == "completed" and task.get("schedule_key"):
                self.repository.put_document("metadata", "schedule_success:" + task["schedule_key"],
                    {"key": task["schedule_key"], "date": str(end), "kind": kind, "task_id": identifier, "completed_at": self.clock().isoformat()})
            self._update(identifier, status=status, progress=100, count=count, changed=changed,
                         errors=errors, exchanges=results, finished_at=self.clock().isoformat(),
                         message="；".join(item["message"] for item in errors) if errors else "分市采集并提交完成" if plan else "日历确认区间内无交易日")
        if kind == "shares":
            self.check_share_alerts(etfs)

    def check_share_alerts(self, etfs):
        """功能：只对相邻已核交易日有效份额告警；输入：目录成员；输出：日变化或异常提示。"""
        for etf in etfs:
            records = self.repository.records("shares", etf.code, end=self.clock().date(), limit=100, newest=True)
            if not records:
                continue
            latest = records[0]
            if latest.quality not in ("valid", "demo"):
                continue
            days = self.repository.calendar_days(end=latest.trade_date)
            if len(days) < 2 or days[-1] != latest.trade_date or not self.repository.calendar_covers(days[-2], latest.trade_date):
                continue
            previous = next((record for record in records if record.trade_date == days[-2] and record.source == latest.source), None)
            if not previous or previous.quality not in ("valid", "demo") or previous.shares <= 0:
                continue
            ratio = latest.shares / previous.shares
            if ratio >= 2 or ratio <= .5:
                self.alert(etf.code, "share_anomaly", "warning", "ETF份额异常跳变待核验",
                           f"{latest.trade_date} 与{previous.trade_date}份额比{ratio:.3f}，可能拆分/合并或大额申赎，不直接认定资金流。", str(latest.trade_date))
                continue
            change = (ratio - 1) * 100
            if abs(change) >= self.settings.shares_alert_pct:
                self.alert(etf.code, "share_change", "warning", "ETF相邻交易日份额变化超过阈值",
                           f"{previous.trade_date}→{latest.trade_date} 份额变化 {change:.2f}%；来源 {latest.source}，不代表实时申赎或机构身份", str(latest.trade_date))

    def schedule_once(self):
        """功能：幂等执行或确认后台刚提交的调度；输入：真实时钟；输出：本轮是否观察到入队，不等于成功。"""
        with self.lock:
            now = self.clock()
            # 后台可能在显式检查前先入队。只确认一次同一时钟轮次的结果，不再提交或消耗预算。
            if self.scheduled_notice is not None:
                noticed = self.scheduled_notice == now.isoformat()
                self.scheduled_notice = None
                if noticed and self.settings.scheduler_enabled and self.settings.mode == "live":
                    return True
            return self._schedule_once()

    def _schedule_once(self):
        """功能：18:17纯份额日更及次日有限核对；输入：真实时钟和持久结果；输出：是否新入队，入队不等于成功。"""
        if not self.settings.scheduler_enabled or self.settings.mode != "live":
            return False
        now = self.clock()
        minutes = now.hour * 60 + now.minute
        daily_minute = self.settings.daily_update_hour * 60 + self.settings.daily_update_minute
        intraday = self.settings.intraday_enabled and (570 <= minutes <= 690 or 780 <= minutes <= 900)
        with self.lock:
            if any(task.get("status") in ("pending", "running") and task.get("kind") != "shares_history"
                   for task in self.repository.documents("tasks", limit=10000)):
                return False
            # 明确覆盖之前只安排有界日历闭环，不用weekday伪造交易日。
            if not self.repository.calendar_covers(now.date() - timedelta(days=40), now.date()):
                if minutes < 540 or minutes > 1380:
                    return False
                return self._schedule_bounded("calendar", now.date(), "calendar:" + str(now.date()),
                                              start=now.date() - timedelta(days=40))
            if intraday and self.repository.is_trading_day(now.date()):
                if self.last_scheduled and (now - self.last_scheduled).total_seconds() < self.settings.quote_interval:
                    return False
                self.submit("refresh", quotes_only=True)
                self.last_scheduled = now
                return True
            if daily_minute <= minutes <= 1380:
                if not self.repository.is_trading_day(now.date()):
                    return False
                target, phase = now.date(), "daily"
            elif 540 <= minutes < 720:
                days = self.repository.calendar_days(end=now.date() - timedelta(days=1))
                if not days or (now.date() - days[-1]).days > 7:
                    return False
                target, phase = days[-1], "verify"
            else:
                return False
            # 每日发现先执行；失败重试次数用尽后仍允许已有确认目录采份额。
            for kind in ("catalogue", "shares"):
                key = f"{phase}:{now.date()}:{target}:{kind}"
                if self.repository.document("metadata", "schedule_success:" + key):
                    continue
                if self._schedule_bounded(kind, target, key):
                    return True
            return False

    def _schedule_bounded(self, kind, end, key, start=None):
        """功能：持久化调度尝试及退避；输入：任务类型、业务日、幂等键；输出：是否成功入队，不写业务成功标记。"""
        from datetime import datetime
        now = self.clock()
        attempts = self.repository.document("metadata", "schedule_attempt:" + key) or {"attempts": 0}
        if attempts["attempts"] >= 3:
            return False
        if attempts.get("last_attempt") and (now - datetime.fromisoformat(attempts["last_attempt"])).total_seconds() < 900:
            return False
        try:
            self.submit(kind, start=start, end=end, schedule_key=key)
        except ValueError as exc:
            self.alert("", "scheduler_error", "warning", "日更任务尚不可执行", str(exc), key)
            # 目录暂无成员同样有限重试，避免秒级告警与无限尝试。
            self.repository.put_document("metadata", "schedule_attempt:" + key,
                {"attempts": attempts["attempts"] + 1, "last_attempt": now.isoformat(), "error": str(exc)})
            return False
        self.repository.put_document("metadata", "schedule_attempt:" + key,
            {"attempts": attempts["attempts"] + 1, "last_attempt": now.isoformat()})
        self.last_scheduled = now
        return True

    def _schedule_tick(self):
        """功能：后台互斥调度并保留一次入队通知；输入：无；输出：是否新入队，不清掉未确认通知。"""
        with self.lock:
            now = self.clock()
            if self._schedule_once():
                self.scheduled_notice = now.isoformat()
                return True
            return False

    def _schedule(self):
        """功能：可关闭本地日历轮询；输入：内部事件；输出：按配置有限任务。"""
        while not self.stop_event.wait(1):
            try:
                self._schedule_tick()
            except Exception as exc:
                self.alert("", "scheduler_error", "error", "调度失败", str(exc))
