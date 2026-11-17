"""全历史回填的离线回归：上市范围、跨年缺口、部分返回与可靠续跑。"""
import threading
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from etf_monitor.config import Settings
from etf_monitor.main import create_app
from etf_monitor.models import ETF, ShareRecord
from etf_monitor.services import TaskManager
from etf_monitor.storage import Repository

NOW = datetime(2025, 3, 28, 18, 30, tzinfo=ZoneInfo("Asia/Shanghai"))


class HistoryProvider:
    """仅提供确定性日历和份额的离线源，不接触当前真实数据库。"""
    source = "mock-history"

    def __init__(self):
        """功能：初始化可控故障；输入：无；输出：离线源。"""
        self.calls = []
        self.missing = set()
        self.block_code = None
        self.entered = threading.Event()
        self.release = threading.Event()

    def calendar(self, start, end):
        """功能：生成离线确定性交易日；输入：日期区间；输出：测试日历。"""
        self.calls.append(("calendar", start, end))
        assert (end - start).days + 1 <= 366
        return [start + timedelta(days=i) for i in range((end - start).days + 1)
                if (start + timedelta(days=i)).weekday() < 5 and start + timedelta(days=i) != date(2024, 1, 1)]

    def shares_partial(self, start, end, etfs):
        """功能：返回同市七日份额与缺码；输入：日期及成员；输出：部分成功契约。"""
        assert (end - start).days <= 6
        assert len({item.exchange for item in etfs}) == 1
        self.calls.append(("shares", start, end, [item.code for item in etfs]))
        if self.block_code in {item.code for item in etfs}:
            self.entered.set()
            self.release.wait(4)
        records = [ShareRecord(code=item.code, trade_date=day, shares=1000000,
                    source=self.source, fetched_at=NOW)
                   for item in etfs if item.code not in self.missing
                   for day in self.calendar_days(start, end)
                   if (item.listed_on is None or day >= item.listed_on)
                   and (item.delisted_on is None or day < item.delisted_on)]
        return {"records": records, "missing_codes": [item.code for item in etfs if item.code in self.missing]}

    @staticmethod
    def calendar_days(start, end):
        """功能：给离线份额匹配测试日历；输入：区间；输出：确定性交易日。"""
        return [start + timedelta(days=i) for i in range((end - start).days + 1)
                if (start + timedelta(days=i)).weekday() < 5 and start + timedelta(days=i) != date(2024, 1, 1)]

    def market(self, start, end):
        """功能：独立日任务用于不阻塞回归；输入：区间；输出：有效空结果。"""
        self.calls.append(("market", start, end))
        return []


def make_manager(tmp_path, etfs=None, provider=None, task_timeout=None):
    """功能：组装临时历史服务；输入：成员、源和预算；输出：服务。"""
    repository = Repository(tmp_path / "history.sqlite")
    repository.initialize()
    repository.sync_catalogue(etfs or [ETF(code="510990", name="测试", group="测试", exchange="sh", listed_on=date(2023, 5, 1))])
    return TaskManager(repository, provider or HistoryProvider(), Settings(data_dir=tmp_path), lambda: NOW, task_timeout=task_timeout)


def wait(manager, task):
    """功能：有界等待任务；输入：服务和任务；输出：持久终态。"""
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        current = manager.repository.document("tasks", task["id"])
        if current["status"] not in ("pending", "running"):
            return current
        threading.Event().wait(.01)
    raise AssertionError("历史任务超过离线测试预算")


@pytest.mark.parametrize("listed_on,expected", [(date(2023, 5, 1), date(2024, 1, 1)),
                                                (date(2024, 6, 10), date(2024, 6, 10)),
                                                (None, date(2024, 1, 1))])
def test_target_listing_boundaries_and_unknown_not_inferred(tmp_path, listed_on, expected):
    """功能：核验默认2024起点与上市范围；输入：三类上市信息；输出：范围和完整性。"""
    service = make_manager(tmp_path, [ETF(code="510990", name="测试", group="测试", exchange="sh", listed_on=listed_on)])
    service.start()
    try:
        task = wait(service, service.submit("shares_history", end=date(2024, 6, 14)))
        entry = task["history_progress"]["510990"]
        assert entry["target_start"] == str(expected)
        assert entry["gaps"] == [] and entry["pending"] == []
        assert task["status"] == ("completed" if listed_on else "partial")
        assert entry["listed_on"] == (str(listed_on) if listed_on else None)
        if listed_on is None:
            assert entry["listing_status"] == "pending_verification"
            assert "不作为上市日期" in entry["notice"]
        assert all(record.trade_date >= expected for record in service.repository.records("shares", limit=10000))
    finally:
        service.close()


def test_cross_366_defaults_manual_start_and_hole_not_latest(tmp_path):
    """功能：超366目标切片并优先填中间缺口；输入：已有最新数据；输出：完整历史与幂等。"""
    service = make_manager(tmp_path)
    service.repository.save_records({"shares": [ShareRecord(code="510990", trade_date=date(2025, 3, 27), shares=1000000,
        source="mock-history", fetched_at=NOW)]}, NOW)
    service.start()
    try:
        task = wait(service, service.submit("shares_history"))
        assert task["start"] == "2024-01-01" and (date.fromisoformat(task["end"]) - date.fromisoformat(task["start"])).days > 366
        assert task["status"] == "completed", task
        entry = task["history_progress"]["510990"]
        assert entry["earliest"] == "2024-01-02" and entry["latest"] == "2025-03-28"
        assert not entry["gaps"] and len(entry["coverage"]) > 50
        calls = len([item for item in service.provider.calls if item[0] == "shares"])
        retry = wait(service, service.resume(task["id"]))
        assert retry["status"] == "completed" and retry["count"] == 0
        assert len([item for item in service.provider.calls if item[0] == "shares"]) == calls
        assert service.repository.revision_count() == 0
        manual = wait(service, service.submit("shares_history", start=date(2025, 3, 1)))
        assert manual["history_progress"]["510990"]["target_start"] == "2025-03-01"
    finally:
        service.close()


def test_partial_empty_retains_other_data_bounded_and_resume(tmp_path):
    """功能：同市部分空不丢其它ETF且无无限重试；输入：缺码源；输出：原子进度、有限调用和续跑。"""
    provider = HistoryProvider()
    provider.missing = {"510991"}
    members = [ETF(code=code, name=code, group="测试", exchange="sh", listed_on=date(2023, 1, 1))
               for code in ("510990", "510991")]
    service = make_manager(tmp_path, members, provider)
    service.start()
    try:
        task = wait(service, service.submit("shares_history", end=date(2024, 2, 1)))
        assert task["status"] == "partial"
        assert task["history_progress"]["510990"]["status"] == "completed"
        assert task["history_progress"]["510991"]["status"] == "queryFailed"
        assert task["history_progress"]["510991"]["gaps"]
        assert {item.code for item in service.repository.records("shares")} == {"510990"}
        metadata = service.repository.document("metadata", "history_progress")["per_code"]
        assert metadata["510990"]["coverage"] and metadata["510991"]["diagnostics"]
        provider.calls.clear()
        again = wait(service, service.resume(task["id"]))
        assert again["status"] == "partial"
        calls = [item for item in provider.calls if item[0] == "shares"]
        assert len(calls) == 3 and all(item[3] == ["510991"] for item in calls)
        provider.missing.clear()
        result = wait(service, service.resume(task["id"]))
        assert result["status"] == "completed", result
        assert service.repository.revision_count() == 0
    finally:
        service.close()


@pytest.mark.parametrize("interrupt", ["cancel", "timeout"])
def test_cancel_timeout_resume_preserves_atomic_windows_and_daily_worker(tmp_path, interrupt):
    """功能：取消超时只丢在途窗口且不阻其它日任务；输入：可控阻塞源；输出：续跑和无迟到写入。"""
    provider = HistoryProvider()
    provider.block_code = "159990"
    members = [ETF(code="510990", name="沪", group="测试", exchange="sh", listed_on=date(2023, 1, 1)),
               ETF(code="159990", name="深", group="测试", exchange="sz", listed_on=date(2023, 1, 1))]
    service = make_manager(tmp_path, members, provider, task_timeout=3)
    service.history_timeout = .8 if interrupt == "timeout" else 3
    service.start()
    try:
        task = service.submit("shares_history", start=date(2025, 3, 24), end=date(2025, 3, 28))
        assert provider.entered.wait(2)
        day = wait(service, service.submit("market", start=date(2025, 3, 28)))
        assert day["status"] == "empty"
        if interrupt == "cancel":
            service.cancel(task["id"])
        result = wait(service, task)
        assert result["status"] == ("cancelled" if interrupt == "cancel" else "timeout")
        assert service.repository.document("metadata", "history_progress")["per_code"]["510990"]["pending"] == []
        assert {item.code for item in service.repository.records("shares")} == {"510990"}
        provider.release.set()
        service.history_pending.join()
        assert {item.code for item in service.repository.records("shares")} == {"510990"}
        provider.calls.clear()
        provider.block_code = None
        resumed = wait(service, service.resume(task["id"]))
        assert resumed["status"] == "completed", resumed
        assert all(call[3] == ["159990"] for call in provider.calls if call[0] == "shares")
    finally:
        provider.release.set()
        service.close()


def test_fallback_shares_holidays_and_explicit_catalogue_codes(tmp_path):
    """功能：兼容旧源、节假日和显式候选代码；输入：旧契约；输出：不误判空与有效完成。"""
    provider = HistoryProvider()
    partial = provider.shares_partial
    provider.shares = lambda start, end, etfs: partial(start, end, etfs)["records"]
    provider.shares_partial = None
    service = make_manager(tmp_path, [ETF(code="510990", name="候选", group="测试", exchange="sh",
        classification_status="candidate", enabled=False, listed_on=date(2023, 1, 1))], provider)
    service.start()
    try:
        with pytest.raises(ValueError):
            service.submit("shares_history")
        holiday = wait(service, service.submit("shares_history", codes=["510990"], start=date(2024, 1, 1), end=date(2024, 1, 1)))
        assert holiday["status"] == "completed" and holiday["count"] == 0
        assert not [call for call in provider.calls if call[0] == "shares"]
        task = wait(service, service.submit("shares_history", codes=["510990"], start=date(2024, 1, 2), end=date(2024, 1, 5)))
        assert task["status"] == "completed"
    finally:
        service.close()


def test_history_status_api_default_2024_published_end_and_resume(tmp_path):
    """功能：接口静态路由、2024默认范围与续跑契约；输入：临时客户端；输出：状态和历史日期。"""
    app = create_app(Settings(data_dir=tmp_path), HistoryProvider(), lambda: NOW)
    with TestClient(app, base_url="http://localhost:8765") as client:
        repo = app.state.repository
        with repo.connection() as db:
            db.execute("DELETE FROM catalogue")
        repo.sync_catalogue([ETF(code="510990", name="测试", group="测试", exchange="sh", listed_on=date(2023, 1, 1))])
        token = client.get("/api/session").json()["token"]
        headers = {"Origin": "http://localhost:8765", "X-ETF-Token": token}
        response = client.post("/api/tasks", headers=headers, json={"kind": "shares_history", "end": "2025-03-27"})
        assert response.status_code == 200, response.text
        task = wait(app.state.tasks, response.json())
        assert task["status"] == "completed"
        status = client.get("/api/shares/history/status?code=510990")
        assert status.status_code == 200 and status.json()["per_code"]["510990"]["status"] == "completed"
        result = client.get("/api/shares/history?code=510990").json()
        assert result["start"] == "2024-01-01" and result["end"] == "2025-03-27"
        assert result["date_selection"] == "latest_published" and result["calendar_complete"]
        resume = client.post(f"/api/tasks/{task['id']}/resume", headers=headers)
        assert resume.status_code == 200 and wait(app.state.tasks, resume.json())["count"] == 0
        assert client.post("/api/tasks/missing/resume", headers=headers).status_code == 404
        assert client.post("/api/tasks", json={"kind": "shares_history"}).status_code == 403
