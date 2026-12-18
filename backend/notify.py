"""Desktop notifications: the part that runs even when the app is closed.

Windows Task Scheduler runs notifier.pyw once a minute (after you turn
notifications on in the app). Each run:
  1. turns due reminders into notifications (tasks, follow-ups, routines
     that aren't done yet, the morning briefing),
  2. shows any new notifications as Windows notifications (clicking one
     opens the app on the right page),
  3. once each morning, syncs your bank accounts (if Finances is connected)
     so budget alerts arrive even if you don't open the app.

This file deliberately loads only the database helpers (no web server, no
AI), so a run takes a fraction of a second.
"""
import logging
import os
import sqlite3
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from xml.sax.saxutils import escape

from . import config
from .database import connect, get_setting, set_setting

ROOT = config.PROJECT_ROOT
APP_ID = "LifeControlCenter.App"            # how Windows knows our notifications
POWERSHELL_APP_ID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
TASK_NAME = "Life Control Center reminders"
PROTOCOL = "lifecc"                          # lifecc://open/<page> opens the app on that page
NO_WINDOW = 0x08000000 if os.name == "nt" else 0
MAX_AGE = timedelta(hours=24)                # older undelivered notifications are skipped, not shown

log = logging.getLogger("notify")


def _now_iso(now: datetime) -> str:
    return now.isoformat(timespec="seconds")


def _add(conn, kind, title, body="", link="", ref_id=None, dedupe=None, now=None):
    conn.execute(
        "INSERT OR IGNORE INTO notifications (kind, ref_id, title, body, link, dedupe, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (kind, ref_id, title[:200], body[:500], link, dedupe, _now_iso(now or datetime.now())))


# ---------------------------------------------------------------------------
# 1. Which reminders are due?
# ---------------------------------------------------------------------------

def _habit_open_today(conn, h, today: date) -> bool:
    """True if a routine should still be done today (scheduled and not done yet)."""
    if not h["active"]:
        return False

    def done(day_iso):
        log_row = conn.execute("SELECT amount FROM habit_logs WHERE habit_id = ? AND date = ?",
                               (h["id"], day_iso)).fetchone()
        if not log_row:
            return False
        return not h["target_amount"] or log_row["amount"] is None or log_row["amount"] >= h["target_amount"]

    if done(today.isoformat()):
        return False
    if h["frequency"] == "weekdays":
        return str(today.weekday()) in (h["days"] or "").split(",")
    if h["frequency"] == "times_per_week":
        monday = today - timedelta(days=today.weekday())
        count = sum(1 for i in range(today.weekday() + 1) if done((monday + timedelta(days=i)).isoformat()))
        return count < (h["times_per_week"] or 1)
    return True


def _fmt_time(hhmm: str) -> str:
    h, m = map(int, hhmm.split(":"))
    return f"{(h % 12) or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"


def collect(conn, now: datetime) -> int:
    """Create notifications for everything that's due. Returns how many."""
    before = conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0]
    now_s = now.strftime("%Y-%m-%dT%H:%M")
    today = now.date()

    # One-off reminders on tasks and follow-ups.
    for r in conn.execute("SELECT * FROM reminders WHERE repeat = 'once' AND fired_at IS NULL AND at <= ?",
                          (now_s,)).fetchall():
        conn.execute("UPDATE reminders SET fired_at = ? WHERE id = ?", (_now_iso(now), r["id"]))
        late = datetime.fromisoformat(r["at"]) < now - timedelta(minutes=30)
        when = f" (was due {datetime.fromisoformat(r['at']).strftime('%a %b %d')}, {_fmt_time(r['at'][11:])})" if late else ""
        if r["kind"] == "task":
            t = conn.execute("SELECT title, done, due_date FROM tasks WHERE id = ?", (r["ref_id"],)).fetchone()
            if t and not t["done"]:
                due = ""
                if t["due_date"]:
                    due = "due today" if t["due_date"] == today.isoformat() else (
                        "overdue" if t["due_date"] < today.isoformat() else f"due {t['due_date']}")
                _add(conn, "task", f"⏰ {t['title']}", "Task reminder" + (f" · {due}" if due else "") + when,
                     "tasks", r["ref_id"], f"rem:{r['id']}:{r['at']}", now)
        elif r["kind"] == "followup":
            f = conn.execute("SELECT title, person, direction, done FROM followups WHERE id = ?",
                             (r["ref_id"],)).fetchone()
            if f and not f["done"]:
                who = f" · {f['person']}" if f["person"] else ""
                body = ("Waiting on" if f["direction"] == "waiting" else "Follow up") + who + when
                _add(conn, "followup", f"↩ {f['title']}", body, "followups", r["ref_id"],
                     f"rem:{r['id']}:{r['at']}", now)

    # Daily routine reminders: only if the routine is still to do today.
    for r in conn.execute("SELECT * FROM reminders WHERE repeat = 'daily' AND at <= ? "
                          "AND (last_date IS NULL OR last_date < ?)",
                          (now.strftime("%H:%M"), today.isoformat())).fetchall():
        conn.execute("UPDATE reminders SET last_date = ? WHERE id = ?", (today.isoformat(), r["id"]))
        h = conn.execute("SELECT * FROM habits WHERE id = ?", (r["ref_id"],)).fetchone()
        if h and _habit_open_today(conn, h, today):
            target = f" · {h['target_amount']:g} {h['unit'] or ''}".rstrip() if h["target_amount"] else ""
            _add(conn, "routine", f"🔁 {h['title']}", f"Not checked off yet today{target}", "routines",
                 h["id"], f"routine:{h['id']}:{today.isoformat()}", now)

    # Morning briefing, once a day at the chosen time.
    brief_at = get_setting(conn, "notify_briefing") or ""
    if brief_at and now.strftime("%H:%M") >= brief_at and get_setting(conn, "notify_briefing_last") != today.isoformat():
        set_setting(conn, "notify_briefing_last", today.isoformat())
        body = briefing(conn, today)
        if body:
            _add(conn, "briefing", "☀️ Your day", body, "dashboard", None, f"briefing:{today.isoformat()}", now)

    # Schedule blocks with "notify me" on, and Google Calendar events (if alerts are on).
    for check in (_block_reminders, _calendar_alerts):
        try:
            check(conn, now, today)
        except Exception as e:  # noqa: BLE001 (tables missing, Google unreachable...): try next minute
            log.debug("%s skipped: %s", check.__name__, e)

    # Birthdays, reach-out nudges, home upkeep, expiring documents, bills, weekly review.
    if now.strftime("%H:%M") >= "09:00":
        for check in (_birthdays, _reach_out, _maintenance, _important_dates, _bills, _finance_stale):
            try:
                check(conn, now, today)
            except sqlite3.OperationalError:  # that module's tables don't exist yet
                pass
    for check in (_weekly_review, _journal):
        try:
            check(conn, now, today)
        except sqlite3.OperationalError:
            pass

    return conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0] - before


def _block_reminders(conn, now, today):
    """Schedule blocks with a reminder: at the start, or N minutes before."""
    now_min = now.hour * 60 + now.minute
    for b in conn.execute("SELECT * FROM schedule_blocks WHERE date = ? AND remind IS NOT NULL AND done = 0",
                          (today.isoformat(),)).fetchall():
        h, m = map(int, b["start"].split(":"))
        start = h * 60 + m
        if start - b["remind"] <= now_min <= start + 15:  # skip stale ones (e.g. the PC was asleep)
            when = "Starting now" if now_min >= start else f"In {start - now_min} min"
            _add(conn, "block", f"🗓 {b['title']}", f"{when} · {_fmt_time(b['start'])}–{_fmt_time(b['end'])}"
                 + (f" · {b['notes']}" if b["notes"] else ""), "schedule", b["id"],
                 f"block:{b['id']}:{today.isoformat()}:{b['start']}", now)


def _calendar_alerts(conn, now, today):
    """Google Calendar events: an alert N minutes before (Follow-ups → Notifications)."""
    lead = int(get_setting(conn, "notify_calendar") or 0)
    if not lead or not (ROOT / "data" / "google_token.json").exists():
        return
    import json as _json
    cached = get_setting(conn, "calendar_alert_cache")
    data = _json.loads(cached) if cached else {}
    if not data or data.get("fetched", "") < (now - timedelta(minutes=15)).isoformat(timespec="minutes") \
            or data.get("day") != today.isoformat():
        from .modules.calendar import service as cal  # only loaded when alerts are on
        events = [e for e in cal.list_events(today, 2) if not e["all_day"]]
        data = {"fetched": now.isoformat(timespec="minutes"), "day": today.isoformat(),
                "events": [{"id": e["id"], "title": e["title"], "start": e["start"], "end": e["end"],
                            "location": e.get("location") or ""} for e in events]}
        set_setting(conn, "calendar_alert_cache", _json.dumps(data))
    for e in data["events"]:
        start = datetime.fromisoformat(e["start"][:16])
        if start - timedelta(minutes=lead) <= now <= start + timedelta(minutes=5):
            mins = int((start - now).total_seconds() // 60)
            when = "Starting now" if mins <= 0 else f"In {mins} min"
            _add(conn, "event", f"📅 {e['title']}", f"{when} · {_fmt_time(e['start'][11:16])}"
                 + (f" · {e['location']}" if e["location"] else ""), "calendar", None,
                 f"event:{e['id']}:{e['start']}", now)


def _birthdays(conn, now, today):
    for p in conn.execute("SELECT id, name, birthday FROM people WHERE birthday IS NOT NULL").fetchall():
        m, d = int(p["birthday"][5:7]), int(p["birthday"][8:10])
        for ahead, text in ((0, "is today 🎂"), (7, "is in a week")):
            day = today + timedelta(days=ahead)
            if (day.month, day.day) == (m, d) or (not _leap(day.year) and (m, d) == (2, 29) and (day.month, day.day) == (3, 1)):
                y = int(p["birthday"][:4])
                age = f" (turning {day.year - y})" if y else ""
                _add(conn, "birthday", f"🎂 {p['name']}'s birthday {text}", f"{day.strftime('%a %b %d')}{age}",
                     "people", p["id"], f"bday:{p['id']}:{day.isoformat()}:{ahead}", now)


def _leap(year: int) -> bool:
    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)


def _reach_out(conn, now, today):
    """Once a week at most per person: it's been longer than you wanted."""
    week = (today - timedelta(days=today.weekday())).isoformat()
    for p in conn.execute("SELECT id, name, cadence_days FROM people WHERE cadence_days > 0").fetchall():
        last = conn.execute("SELECT MAX(date) FROM interactions WHERE person_id = ?", (p["id"],)).fetchone()[0]
        days = (today - date.fromisoformat(last)).days if last else None
        if days is None or days >= p["cadence_days"]:
            body = f"Last contact {days} days ago" if days is not None else "No contact logged yet"
            _add(conn, "people", f"👋 Reach out to {p['name']}", body, "people", p["id"], f"reach:{p['id']}:{week}", now)


def _maintenance(conn, now, today):
    from .modules.home.service import add_interval
    for it in conn.execute("SELECT * FROM maintenance WHERE last_done IS NULL AND due_date IS NOT NULL").fetchall():
        due = date.fromisoformat(it["due_date"])  # one-time jobs (recurring items have no due_date)
        if due <= today + timedelta(days=3):
            when = "due today" if due == today else ("overdue since " + due.strftime("%b %d") if due < today
                                                     else "due " + due.strftime("%a %b %d"))
            _add(conn, "home", f"🔧 {it['name']}", when[0].upper() + when[1:], "home", it["id"], f"job:{it['id']}:{due.isoformat()}", now)
    for it in conn.execute("SELECT * FROM maintenance WHERE last_done IS NOT NULL AND COALESCE(one_time, 0) = 0").fetchall():
        due = add_interval(date.fromisoformat(it["last_done"]), it["every_n"], it["every_unit"])
        if due <= today + timedelta(days=3):
            when = "due today" if due == today else ("overdue since " + due.strftime("%b %d") if due < today
                                                     else "due " + due.strftime("%a %b %d"))
            _add(conn, "home", f"🔧 {it['name']}", when[0].upper() + when[1:], "home", it["id"], f"maint:{it['id']}:{due.isoformat()}", now)


def _important_dates(conn, now, today):
    for d in conn.execute("SELECT * FROM important_dates WHERE done = 0").fetchall():
        when = date.fromisoformat(d["date"])
        left = (when - today).days
        stage = "day" if left <= 0 else "early" if left <= d["remind_days"] else None
        if stage:
            body = "Expires/due today" if left == 0 else f"Expired {-left} days ago" if left < 0 else f"Expires {when.strftime('%b %d, %Y')} ({left} days)"
            _add(conn, "home", f"📄 {d['name']}", body, "home", d["id"], f"date:{d['id']}:{d['date']}:{stage}", now)


def _bills(conn, now, today):
    if (get_setting(conn, "notify_bills") or "1") != "1":
        return
    from .modules.finances import planning  # only when there are bills to check
    if not conn.execute("SELECT (SELECT COUNT(*) FROM fin_bills) + (SELECT COUNT(*) FROM fin_accounts)").fetchone()[0]:
        return
    due_day = today + timedelta(days=2)
    for b in planning.bills_due(conn, due_day):
        auto = " · autopay" if b["autopay"] else ""
        _add(conn, "bill", f"💳 {b['name']} due {due_day.strftime('%a %b %d')}", f"${b['amount']:,.2f}{auto}",
             "finances/bills", None, f"bill:{b['name']}:{b['date']}", now)


def _finance_stale(conn, now, today):
    """Bank data hasn't updated in 2 days (the PC was off, the internet was down, or syncing keeps failing)."""
    from .database import demo_on
    if demo_on() or not (ROOT / "data" / "simplefin.json").exists():
        return
    if (get_setting(conn, "notify_finance") or "1") != "1":
        return
    last = get_setting(conn, "fin_last_sync") or ""
    if last and datetime.fromisoformat(last[:19]) > now - timedelta(days=2):
        return
    error = get_setting(conn, "fin_last_error") or ""
    since = f"since {datetime.fromisoformat(last[:19]).strftime('%a %b %d')}" if last else "yet"
    _add(conn, "finance", "⚠️ Bank data isn't updating", f"No successful sync {since}." + (f" Last error: {error}" if error else
         " Open Finances and tap Sync now."), "finances", None, f"finstale:{today.isoformat()}", now)


def _weekly_review(conn, now, today):
    if (get_setting(conn, "notify_review") or "1") != "1" or today.weekday() != 6 or now.strftime("%H:%M") < "18:00":
        return
    week = (today - timedelta(days=6)).isoformat()
    row = conn.execute("SELECT completed_at FROM weekly_reviews WHERE week_start = ?", (week,)).fetchone()
    if row and row["completed_at"]:
        return
    _add(conn, "review", "📝 Time for your weekly review", "10 minutes: look back at the week and pick next week's priorities",
         "review", None, f"review:{week}", now)


def _journal(conn, now, today):
    """A nudge at night to write today's journal entry (if it isn't written yet)."""
    at = get_setting(conn, "journal_remind")
    at = "21:30" if at is None else at
    if not at or now.strftime("%H:%M") < at:
        return
    if conn.execute("SELECT 1 FROM journal_entries WHERE date = ?", (today.isoformat(),)).fetchone():
        return
    _add(conn, "journal", "📓 Time to journal", "A few lines about today, before bed",
         "journal", None, f"journal:{today.isoformat()}", now)


def briefing(conn, today: date) -> str:
    t = today.isoformat()
    parts = []
    due = conn.execute("SELECT COUNT(*) FROM tasks WHERE done = 0 AND due_date = ?", (t,)).fetchone()[0]
    overdue = conn.execute("SELECT COUNT(*) FROM tasks WHERE done = 0 AND due_date < ?", (t,)).fetchone()[0]
    if due or overdue:
        parts.append(f"{due} task{'s' if due != 1 else ''} due" + (f" ({overdue} overdue)" if overdue else ""))
    routines = sum(1 for h in conn.execute("SELECT * FROM habits WHERE active = 1").fetchall()
                   if _habit_open_today(conn, h, today))
    if routines:
        parts.append(f"{routines} routine{'s' if routines != 1 else ''} to do")
    try:
        blocks = conn.execute("SELECT start, title FROM schedule_blocks WHERE date = ? ORDER BY start", (t,)).fetchall()
        if blocks:
            parts.append(f"{len(blocks)} block{'s' if len(blocks) != 1 else ''} planned (first: {blocks[0]['start']} {blocks[0]['title']})")
    except sqlite3.OperationalError:
        pass
    fu = conn.execute("SELECT COUNT(*) FROM followups WHERE done = 0 AND due_date <= ?", (t,)).fetchone()[0]
    if fu:
        parts.append(f"{fu} follow-up{'s' if fu != 1 else ''} due")
    try:
        yesterday = (today - timedelta(days=1)).isoformat()
        from .modules.finances import service as fin  # only loaded once a day
        y = fin.totals(conn, yesterday, yesterday)
        if y["income"] > 0:
            parts.append(f"yesterday +${y['income']:,.0f} in, ${y['spending']:,.0f} out")
        elif y["spending"] > 0:
            parts.append(f"${y['spending']:,.0f} spent yesterday")
    except Exception:  # noqa: BLE001 (Finances not set up, or anything else: skip that line)
        pass
    return " · ".join(parts)


# ---------------------------------------------------------------------------
# 2. Showing notifications
# ---------------------------------------------------------------------------

def toast_xml(title: str, body: str, link: str, reminder: bool) -> str:
    target = escape(f"{PROTOCOL}://open/{link or 'dashboard'}", {'"': "&quot;"})
    actions = (f'<actions><action content="Open" activationType="protocol" arguments="{target}"/>'
               '<action content="Dismiss" activationType="system" arguments="dismiss"/></actions>') if reminder else ""
    scenario = ' scenario="reminder"' if reminder else ""  # reminders stay on screen until dismissed
    return (f'<toast activationType="protocol" launch="{target}"{scenario}>'
            f'<visual><binding template="ToastGeneric"><text>{escape(title)}</text><text>{escape(body)}</text>'
            f'</binding></visual>{actions}</toast>')


TOAST_PS = r"""
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml($env:LCC_TOAST_XML)
$toast = New-Object Windows.UI.Notifications.ToastNotification $xml
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($env:LCC_APP_ID).Show($toast)
"""


def send_toast(title: str, body: str, link: str = "", reminder: bool = False) -> None:
    """Show one notification on this computer. Raises RuntimeError if it couldn't."""
    if os.name == "nt":
        register_app()
        xml = toast_xml(title, body, link, reminder)
        for app_id in (APP_ID, POWERSHELL_APP_ID):
            result = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", TOAST_PS],
                env={**os.environ, "LCC_TOAST_XML": xml, "LCC_APP_ID": app_id},
                capture_output=True, text=True, timeout=30, creationflags=NO_WINDOW)
            if result.returncode == 0:
                return
            log.warning("Toast via %s failed: %s", app_id, result.stderr.strip()[:500])
        raise RuntimeError("Windows didn't accept the notification.")
    if sys.platform == "darwin":
        script = f"display notification {_applescript(body)} with title {_applescript(title)}"
        subprocess.run(["osascript", "-e", script], check=True, timeout=15)
        return
    try:
        subprocess.run(["notify-send", "-a", "Life Control Center", title, body], check=True, timeout=15)
    except FileNotFoundError:
        raise RuntimeError("This computer has no notification tool (notify-send).")


def _applescript(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


URGENT = ("task", "followup", "routine", "block", "event")  # timed reminders: pop up right away on the phone too


def _phone_url(link: str) -> str:
    return f"/#/{link or 'dashboard'}"


def deliver(conn, now: datetime, sender=None, pusher=None) -> int:
    """Show undelivered notifications on this computer and send them to phones. Returns how many."""
    sender = sender or send_toast
    desktop = (get_setting(conn, "notify_desktop") or "1") == "1"
    rows = conn.execute("SELECT * FROM notifications WHERE delivered_at IS NULL ORDER BY id").fetchall()
    stamp = _now_iso(now)
    fresh = [r for r in rows if datetime.fromisoformat(r["created_at"]) >= now - MAX_AGE]
    for r in rows:
        conn.execute("UPDATE notifications SET delivered_at = ? WHERE id = ?", (stamp, r["id"]))
    conn.commit()  # mark first, so a crash never repeats notifications every minute
    if not fresh:
        return 0
    if len(fresh) > 4:  # don't flood the screen: one summary instead
        titles = ", ".join(r["title"] for r in fresh[:4])
        shown = [{"title": f"{len(fresh)} reminders", "body": f"{titles}…", "link": "followups", "urgent": False,
                  "tag": "summary"}]
    else:
        shown = [{"title": r["title"], "body": r["body"], "link": r["link"], "urgent": r["kind"] in URGENT,
                  "tag": f"{r['kind']}-{r['ref_id'] or r['id']}"} for r in fresh]
    if desktop:
        for m in shown:
            try:
                sender(m["title"], m["body"], m["link"], m["urgent"])
            except Exception as e:  # noqa: BLE001 (still send to phones)
                log.warning("Desktop notification failed: %s", e)
    _to_phones(conn, shown, pusher)
    return len(shown)


def _to_phones(conn, shown: list[dict], pusher=None) -> int:
    """Send to every phone that turned on notifications (Web Push)."""
    try:
        from . import push
        unread = conn.execute("SELECT COUNT(*) FROM notifications WHERE read_at IS NULL").fetchone()[0]
        messages = [{"title": m["title"], "body": m["body"][:180], "url": _phone_url(m["link"]), "tag": m["tag"],
                     "urgent": m["urgent"], "badge": unread} for m in shown]
        return push.send_all(conn, messages, pusher)
    except Exception as e:  # noqa: BLE001 (no internet, cryptography missing...): desktop still works
        log.warning("Phone notifications failed: %s", e)
        return 0


# ---------------------------------------------------------------------------
# 3. The once-a-minute run (notifier.pyw)
# ---------------------------------------------------------------------------

def run_once(now: datetime | None = None, sender=None) -> dict:
    now = now or datetime.now()
    if not config.DATABASE_PATH.exists():  # always your real data, even while demo mode is on
        return {"skipped": "no database yet"}
    conn = connect(real=True)
    try:
        if get_setting(conn, "notify_enabled") != "1":
            return {"skipped": "notifications are off"}
        created = collect(conn, now)
        conn.commit()
        from .database import demo_on
        # While demo mode is on, hold your real reminders (they'd show your own
        # information on screen); they appear once demo mode is turned off.
        shown = 0 if demo_on() else deliver(conn, now, sender)
    except sqlite3.OperationalError as e:  # e.g. tables not created yet (app never started since the update)
        return {"skipped": str(e)}
    finally:
        conn.close()
    synced = morning_finance_sync(now)
    try:
        from . import backup  # once a day: a copy of your data, and old history tidied
        backup.daily()
    except Exception as e:  # noqa: BLE001
        log.warning("Daily backup failed: %s", e)
    return {"created": created, "shown": shown, "synced": synced}


def morning_finance_sync(now: datetime) -> bool:
    """Once each morning, refresh bank data so budget alerts don't wait for you to open the app."""
    from .database import demo_on
    if now.hour < 6 or demo_on() or not (ROOT / "data" / "simplefin.json").exists():
        return False
    conn = connect(real=True)
    try:
        last = get_setting(conn, "fin_last_sync") or ""
        tried = get_setting(conn, "fin_auto_sync_day") or ""
        if last[:10] == now.date().isoformat() or tried == now.date().isoformat():
            return False
        set_setting(conn, "fin_auto_sync_day", now.date().isoformat())  # at most one try a day
        conn.commit()
    finally:
        conn.close()
    try:
        from .modules.finances import sync  # the full app code: loaded only for this
        sync.run_sync()
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("Morning bank sync failed: %s", e)
        return False


# ---------------------------------------------------------------------------
# Turning it on and off (Windows)
# ---------------------------------------------------------------------------

def pythonw() -> str:
    exe = Path(sys.executable)
    candidate = exe.with_name("pythonw.exe")
    return str(candidate if candidate.exists() else exe)


def register_app() -> None:
    """Tell Windows our app's name and icon (for the notification header), and
    register lifecc:// so clicking a notification opens the app."""
    if os.name != "nt":
        return
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\AppUserModelId\{APP_ID}") as key:
        winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, "Life Control Center")
        winreg.SetValueEx(key, "IconUri", 0, winreg.REG_SZ, str(ROOT / "frontend" / "icon.png"))
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\{PROTOCOL}") as key:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, "URL:Life Control Center")
        winreg.SetValueEx(key, "URL Protocol", 0, winreg.REG_SZ, "")
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\{PROTOCOL}\shell\open\command") as key:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, f'"{pythonw()}" "{ROOT / "launcher.pyw"}" "%1"')


TASK_PS = r"""
$ErrorActionPreference = 'Stop'
$action = New-ScheduledTaskAction -Execute $env:LCC_PYW -Argument ('"' + $env:LCC_SCRIPT + '"') -WorkingDirectory $env:LCC_ROOT
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
  -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
Register-ScheduledTask -TaskName $env:LCC_TASK -Action $action -Trigger $trigger -Settings $settings `
  -Description 'Shows Life Control Center reminders. Runs a quick check once a minute.' -Force | Out-Null
"""


def install_task() -> None:
    """Create (or update) the once-a-minute scheduled task. Raises RuntimeError on failure."""
    if os.name != "nt":
        raise RuntimeError("Desktop notifications in the background are set up for Windows only.")
    register_app()
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", TASK_PS],
        env={**os.environ, "LCC_PYW": pythonw(), "LCC_SCRIPT": str(ROOT / "notifier.pyw"),
             "LCC_ROOT": str(ROOT), "LCC_TASK": TASK_NAME},
        capture_output=True, text=True, timeout=60, creationflags=NO_WINDOW)
    if result.returncode != 0:
        log.warning("Couldn't create the scheduled task: %s", result.stderr.strip()[:800])
        raise RuntimeError("Windows didn't let the app schedule its reminder check. "
                           "Details are in data\\app.log.")


def remove_task() -> None:
    if os.name != "nt":
        return
    subprocess.run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"], capture_output=True, timeout=30,
                   creationflags=NO_WINDOW)


def task_installed() -> bool | None:
    """True/False on Windows; None where background reminders aren't supported."""
    if os.name != "nt":
        return None
    result = subprocess.run(["schtasks", "/Query", "/TN", TASK_NAME], capture_output=True, timeout=30,
                            creationflags=NO_WINDOW)
    return result.returncode == 0


# ---------------------------------------------------------------------------
# Is the PC set to sleep? (Reminders can't be sent while it's asleep.)
# ---------------------------------------------------------------------------

def sleep_status() -> dict:
    """Minutes until Windows puts the PC to sleep: {"supported", "ac", "dc"} (0 = never)."""
    if os.name != "nt":
        return {"supported": False}
    import re
    try:
        out = subprocess.run(["powercfg", "/query", "SCHEME_CURRENT", "SUB_SLEEP", "STANDBYIDLE"], capture_output=True,
                             text=True, timeout=20, creationflags=NO_WINDOW).stdout
        hexes = re.findall(r"0x([0-9a-fA-F]{8})", out)
        ac, dc = (int(h, 16) // 60 for h in hexes[-2:])  # the last two values are "plugged in" and "on battery"
        return {"supported": True, "ac": ac, "dc": dc}
    except Exception as e:  # noqa: BLE001 (older Windows, unusual output): just don't warn
        log.warning("Couldn't read the sleep setting: %s", e)
        return {"supported": False}


def keep_awake_when_plugged_in() -> None:
    """Windows setting 'When plugged in, put my device to sleep after: Never' (battery setting unchanged)."""
    if os.name != "nt":
        raise RuntimeError("This only applies to Windows.")
    r = subprocess.run(["powercfg", "/change", "standby-timeout-ac", "0"], capture_output=True, text=True,
                       timeout=20, creationflags=NO_WINDOW)
    if r.returncode != 0:
        raise RuntimeError("Windows didn't allow the change. Open Settings → System → Power & battery → Screen and sleep, "
                           "and set “When plugged in, put my device to sleep after” to Never.")
