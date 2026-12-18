"""Notifications when the bank sync fails, a bank needs attention, or data goes stale."""
import json, os, sys, tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
tmp = tempfile.mkdtemp(); os.environ["DATABASE_PATH"] = f"{tmp}/data/life.db"; os.makedirs(f"{tmp}/data")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from backend import config
config.PROJECT_ROOT = Path(tmp)
from backend import notify
notify.ROOT = Path(tmp)
from backend.modules.finances import simplefin, sync
from backend.modules.followups import service as fu
from backend.database import get_db, init_db, set_setting
init_db()
sync.assistant.categorize = lambda: 0
alerts = lambda c: [tuple(r) for r in c.execute("SELECT title, body, link FROM notifications WHERE kind = 'finance' ORDER BY id")]

def fail(exc):
    def f(start, end=None): raise exc
    return f

# A brief internet drop: no alert (it usually fixes itself).
simplefin.fetch_accounts = fail(simplefin.Unreachable("Couldn't reach SimpleFIN (timed out). Check your internet connection."))
try: sync._sync()
except simplefin.FinanceError: pass
with get_db() as c: assert alerts(c) == []

# Access revoked: alert right away, once a day however often it fails.
simplefin.fetch_accounts = fail(simplefin.FinanceError("SimpleFIN no longer accepts this app's access."))
for _ in range(3):
    try: sync._sync()
    except simplefin.FinanceError: pass
with get_db() as c:
    a = alerts(c)
    assert len(a) == 1 and a[0][0] == "⚠️ Bank sync failed" and "no longer accepts" in a[0][1] and a[0][2] == "finances", a

# A bank needs attention: SimpleFIN works but reports the bank's problem.
simplefin.fetch_accounts = lambda start, end=None: {"accounts": [], "messages": ["Connection to Commerce Bank may need attention. Auth required"]}
sync._sync(); sync._sync()
with get_db() as c:
    a = alerts(c)
    assert len(a) == 2 and a[1][0] == "🏦 A bank needs attention" and "Commerce Bank" in a[1][1], a

# No successful sync in 2 days: one alert from the notifier.
Path(tmp, "data", "simplefin.json").write_text(json.dumps({"access_url": "x"}))
now = datetime.now().replace(hour=10, minute=0)
with get_db() as c:
    set_setting(c, "fin_last_sync", (now - timedelta(days=3)).isoformat(timespec="seconds"))
    set_setting(c, "fin_last_error", "")
    notify.collect(c, now); notify.collect(c, now + timedelta(minutes=5))
    a = alerts(c)
    assert len(a) == 3 and a[2][0] == "⚠️ Bank data isn't updating" and "Sync now" in a[2][1], a
    # synced recently: nothing
    c.execute("DELETE FROM notifications"); set_setting(c, "fin_last_sync", now.isoformat(timespec="seconds"))
    notify.collect(c, now)
    assert alerts(c) == []

# Turned off in settings: no alerts at all.
with get_db() as c:
    fu.save_settings(c, {"notify_finance": False})
    set_setting(c, "fin_last_sync", (now - timedelta(days=5)).isoformat(timespec="seconds"))
    notify.collect(c, now + timedelta(days=1))
simplefin.fetch_accounts = fail(simplefin.FinanceError("payment required"))
try: sync._sync()
except simplefin.FinanceError: pass
with get_db() as c:
    assert alerts(c) == [] and fu.get_settings(c)["notify_finance"] == "0"
print("sync alerts ok")
