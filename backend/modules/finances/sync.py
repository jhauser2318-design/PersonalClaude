"""Pulling fresh data from SimpleFIN into the local database.

A sync runs when the app starts and when you open the Finances page (if the
last one is more than a few hours old), or when you click "Sync now".
SimpleFIN itself refreshes from your banks about once a day.

Every sync asks for the last 90 days (about all SimpleFIN keeps). That way a
stretch a bank missed (for example while its connection needed you to sign in
again) is filled in by the next sync, instead of being skipped for good.
Transactions already saved are updated, never duplicated, and your own
categories and notes are kept.
"""
import logging
import threading
from datetime import date, datetime, timedelta

from ...database import demo_on, get_db
from ..assistant.claude_client import AssistantError
from . import assistant, service, simplefin

SYNC_DAYS = 90         # how far back every sync reaches (SimpleFIN keeps about 90 days)
STALE_HOURS = 6

log = logging.getLogger(__name__)
_lock = threading.Lock()  # held while a sync runs, so two never overlap


def is_running() -> bool:
    return _lock.locked()


def is_stale() -> bool:
    with get_db() as conn:
        last = service.sync_status(conn)["last_sync"]
    if not last:
        return True
    try:
        return datetime.now() - datetime.fromisoformat(last[:19]) > timedelta(hours=STALE_HOURS)
    except ValueError:
        return True


def run_sync() -> dict:
    """Fetch, save, then let the AI sort any new merchants. Raises FinanceError on failure."""
    if demo_on():  # never pull real bank data into the demo
        return {"accounts": 0, "new": 0, "demo": True}
    if not _lock.acquire(blocking=False):
        return {"busy": True}
    try:
        return _sync()
    finally:
        _lock.release()


def _sync() -> dict:
    start = date.today() - timedelta(days=SYNC_DAYS)
    start_ts = datetime.combine(start, datetime.min.time()).timestamp()
    try:
        data = simplefin.fetch_accounts(start_ts)
    except simplefin.FinanceError as e:
        with get_db() as conn:
            service.save_sync_status(conn, ok=False, error=str(e))
            # A brief internet drop fixes itself (and "no sync in 2 days" catches it if not);
            # anything else needs you, so say so now.
            if not isinstance(e, simplefin.Unreachable):
                sync_alert(conn, "⚠️ Bank sync failed", str(e), "failed")
        raise
    with get_db() as conn:
        result = service.store_sync(conn, data["accounts"])
        service.save_sync_status(conn, ok=True, messages=data["messages"])
        for msg in data["messages"]:  # e.g. "Connection to Commerce Bank may need attention. Auth required"
            sync_alert(conn, "🏦 A bank needs attention", f"{msg} Sign in to SimpleFIN (Finances → SimpleFIN) to fix it.",
                       msg[:80])
    result["messages"] = data["messages"]
    try:
        result["categorized"] = assistant.categorize()
    except AssistantError as e:
        result["categorize_error"] = str(e)
    with get_db() as conn:
        result["alerts"] = budget_alerts(conn)
        from . import planning
        planning.sync_goal_progress(conn)
    return result


def sync_alert(conn, title: str, body: str, key: str) -> bool:
    """A notification about a bank sync problem: at most once a day per problem."""
    from ..followups import service as followups
    settings = followups.get_settings(conn)
    if settings["notify_finance"] != "1":
        return False
    return followups.add_notification(conn, "finance", title, body, "finances",
                                      dedupe=f"finsync:{date.today().isoformat()}:{key}")


def budget_alerts(conn) -> int:
    """Queue a notification the first time a category goes over its budget this month."""
    from ..followups import service as followups
    settings = followups.get_settings(conn)
    if settings["notify_enabled"] != "1" or settings["notify_budget"] != "1":
        return 0
    month = service.month_summary(conn)
    sent = 0
    for row in month["categories"]:
        if row.get("status") != "over":
            continue
        over = row["spent"] - row["budget"]
        sent += followups.add_notification(
            conn, "budget", f"💸 Over budget: {row['category']}",
            f"${row['spent']:,.0f} spent of ${row['budget']:,.0f} this month (${over:,.0f} over)",
            "finances", dedupe=f"budget:{month['month']}:{row['category']}")
    return sent


def sync_in_background(only_if_stale: bool = True) -> bool:
    """Start a sync without waiting for it. Returns True if one was started."""
    if demo_on() or not simplefin.is_connected() or (only_if_stale and not is_stale()):
        return False
    # Take the lock now (not in the thread), so the page sees "syncing" right away.
    if not _lock.acquire(blocking=False):
        return False

    def work():
        try:
            _sync()
        except Exception as e:  # noqa: BLE001 (already saved as last_error; never crash the app)
            log.warning("Finance sync failed: %s", e)
        finally:
            _lock.release()

    threading.Thread(target=work, daemon=True).start()
    return True
