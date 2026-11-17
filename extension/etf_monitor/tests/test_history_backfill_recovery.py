"""历史任务额外恢复和事务边界的离线测试。"""
from datetime import date

import pytest

from etf_monitor.models import ETF, ShareRecord
from etf_monitor.services import TaskManager
from test_history_backfill import HistoryProvider, NOW, make_manager, wait


def test_restart_resume_reads_committed_coverage_not_latest_only(tmp_path):
    """功能：进程重启使用已有窗口续点；输入：模拟中断任务；输出：重启恢复失败后仅补缺口。"""
    provider = HistoryProvider()
    service = make_manager(tmp_path, provider=provider)
    original = service.submit("shares_history", start=date(2025, 3, 17), end=date(2025, 3, 28))
    etfs = service.repository.catalogue(limit=5000)
    records = provider.shares_partial(date(2025, 3, 17), date(2025, 3, 23), etfs)["records"]
    service.repository.save_records({"shares": records}, NOW,
        calendar=HistoryProvider.calendar_days(date(2025, 3, 17), date(2025, 3, 28)),
        calendar_request=(date(2025, 3, 17), date(2025, 3, 28), provider.source),
        history={"etfs": etfs, "start": date(2025, 3, 17), "end": date(2025, 3, 28), "task_id": original["id"],
                 "window": {"start": "2025-03-17", "end": "2025-03-23"},
                 "diagnostics": {"510990": {"status": "completed"}}})
    restarted = TaskManager(service.repository, provider, service.settings, lambda: NOW)
    restarted.start()
    provider.calls.clear()
    try:
        assert service.repository.document("tasks", original["id"])["status"] == "failed"
        resumed = wait(restarted, restarted.resume(original["id"]))
        assert resumed["status"] == "completed"
        calls = [item for item in provider.calls if item[0] == "shares"]
        assert len(calls) == 1 and calls[0][1] == date(2025, 3, 24)
    finally:
        restarted.close()


def test_window_records_calendar_and_history_metadata_rollback_together(tmp_path):
    """功能：窗口证据错误时不出现数据或日历半提交；输入：非法历史上下文；输出：全事务回滚。"""
    service = make_manager(tmp_path)
    records = [ShareRecord(code="510990", trade_date=date(2025, 3, 24), shares=1, source="mock", fetched_at=NOW)]
    with pytest.raises(KeyError):
        service.repository.save_records({"shares": records}, NOW, calendar=[date(2025, 3, 24)],
            calendar_request=(date(2025, 3, 24), date(2025, 3, 24), "mock"), history={"etfs": service.repository.catalogue(limit=5000)})
    assert service.repository.records("shares") == []
    assert service.repository.calendar_days() == []
    assert service.repository.document("metadata", "history_progress") is None


def test_history_pending_does_not_disable_existing_daily_scheduler(tmp_path):
    """功能：未执行历史任务不阻自动日更；输入：历史排队、真实日历；输出：原calendar日任务仍能入队。"""
    service = make_manager(tmp_path)
    service.settings.scheduler_enabled = True
    service.clock = lambda: NOW.replace(hour=10)
    service.submit("shares_history", end=date(2025, 3, 27))
    assert service.schedule_once()
    assert service.repository.documents("tasks")[0]["kind"] == "calendar"


def test_background_schedule_race_observed_once_without_retry_budget_consumption(tmp_path):
    """功能：后台抢先入队仍可被显式检查认领一次；输入：确定性并发次序；输出：不重复入队与消耗预算。"""
    service = make_manager(tmp_path)
    service.settings.scheduler_enabled = True
    service.clock = lambda: NOW.replace(hour=10)
    assert service._schedule_tick()
    task = service.repository.documents("tasks")[0]
    attempts = service.repository.document("metadata", "schedule_attempt:" + task["schedule_key"])
    assert attempts["attempts"] == 1
    assert not service._schedule_tick()
    assert service.schedule_once()
    assert not service.schedule_once()
    assert service.repository.documents("tasks")[0]["id"] == task["id"]
    assert service.repository.document("metadata", "schedule_attempt:" + task["schedule_key"])["attempts"] == 1


def test_manual_start_listing_and_delisting_no_pre_listing_records(tmp_path):
    """功能：人工起点仍服从上市和退出范围；输入：上市之后及退出之后目标；输出：仅生命周期记录。"""
    service = make_manager(tmp_path, [ETF(code="510990", name="测试", group="测试", exchange="sh",
        listed_on=date(2025, 3, 20), delisted_on=date(2025, 3, 27))])
    service.start()
    try:
        task = wait(service, service.submit("shares_history", start=date(2025, 3, 17), end=date(2025, 3, 28)))
        assert task["status"] == "completed"
        entry = task["history_progress"]["510990"]
        assert entry["target_start"] == "2025-03-20" and entry["target_end"] == "2025-03-26"
        assert all(date(2025, 3, 20) <= record.trade_date < date(2025, 3, 27) for record in service.repository.records("shares"))
    finally:
        service.close()
