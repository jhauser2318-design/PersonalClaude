"""Finances math: a bank that was disconnected for a while gets its missing
transactions on the next sync; unsorted deposits don't distort spending; and
the data check explains a month with no money in."""
import os, sys, tempfile
from datetime import date, datetime, timedelta
tmp = tempfile.mkdtemp(); os.environ["DATABASE_PATH"] = f"{tmp}/life.db"
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent))
from backend.modules.finances import service, simplefin, sync
from backend.database import get_db, init_db
init_db()
T = date.today()
def ts(d): return int(datetime.combine(d, datetime.min.time()).timestamp()) + 43200
def D(n): return T - timedelta(days=n)
def tx(i, d, amt, desc): return {"id": i, "posted": ts(d), "amount": f"{amt:.2f}", "description": desc}
def acc(id_, name, txs, bal=0, org="Commerce Bank"):
    return {"org": {"name": org}, "id": id_, "name": name, "balance": f"{bal:.2f}", "balance-date": ts(T), "transactions": txs}

# Paychecks every 14 days into checking; card purchases every 2 days.
pay = [tx(f"P{n}", D(n), 2000, "ACME PAYROLL") for n in range(4, 90, 14)]
groceries = [tx(f"G{n}", D(n), -40, "HY-VEE") for n in range(1, 90, 2)]
card = [tx(f"C{n}", D(n), -12, "STARBUCKS") for n in range(1, 90, 2)]
everything = {"CHK": pay + groceries, "CARD": card}

# Commerce was broken for 35-60 days ago: SimpleFIN sent nothing from it for that stretch...
broken = lambda txs: [t for t in txs if not (D(60) <= date.fromtimestamp(t["posted"]) <= D(35))]
state = {"broken": True}
def fetch(start, end=None):
    chk = broken(everything["CHK"]) if state["broken"] else everything["CHK"]
    keep = lambda txs: [t for t in txs if t["posted"] >= start]
    return {"accounts": [acc("CHK", "Commerce Checking", keep(chk), 3000), acc("CARD", "Visa", keep(everything["CARD"]), -300, "Other Bank")],
            "messages": []}
simplefin.fetch_accounts = fetch
sync.assistant.categorize = lambda: 0
sync._sync()
with get_db() as c:
    service.set_merchant_category(c, "in:acme payroll", "Income")
    service.set_merchant_category(c, "out:hy vee", "Groceries")
    service.set_merchant_category(c, "out:starbucks", "Dining & Coffee")
    n_before = c.execute("SELECT COUNT(*) FROM fin_transactions WHERE account_id = 'CHK'").fetchone()[0]
    gaps = [x for x in service.data_checks(c) if x["kind"] == "gap"]
    assert gaps and "Commerce Checking" in gaps[0]["text"], service.data_checks(c)

# ...then it was fixed. The next sync fills the hole (the old 2-week window never did).
state["broken"] = False
sync._sync()
with get_db() as c:
    n_after = c.execute("SELECT COUNT(*) FROM fin_transactions WHERE account_id = 'CHK'").fetchone()[0]
    assert n_after == len(everything["CHK"]) > n_before, (n_before, n_after)
    assert not [x for x in service.data_checks(c) if x["kind"] == "gap"]
    sync._sync()  # syncing again never duplicates
    assert c.execute("SELECT COUNT(*) FROM fin_transactions").fetchone()[0] == len(everything["CHK"]) + len(everything["CARD"])

# Unsorted money in: not income, and it no longer lowers spending.
with get_db() as c:
    c.execute("INSERT INTO fin_transactions (id, account_id, posted, amount, description, merchant_key, created_at) "
              "VALUES ('X1', 'CHK', ?, 5000, 'MOBILE DEPOSIT', 'in:mobile', 'x')", (T.isoformat(),))
    c.execute("INSERT OR IGNORE INTO fin_merchants (key, name, updated_at) VALUES ('in:mobile', '', 'x')")
    before = service.totals(c, T.isoformat(), T.isoformat())
    assert before["unsorted_in"] == 5000 and before["income"] == 0, before
    assert before["spending"] >= 0, before  # used to be -$5,000+
    assert all(r["category"] != "Uncategorized" for r in service.spending_by_category(c, T.isoformat(), T.isoformat()))

# A month with no income: the check lists the deposits, and "Count as income" fixes it.
with get_db() as c:
    c.execute("UPDATE fin_merchants SET category = 'Transfer' WHERE key = 'in:acme payroll'")  # e.g. sorted wrong
    month = T.strftime("%Y-%m")
    other = [m for m in service.last_months(4) if m != month]
    # give an earlier month some income so a zero month stands out
    c.execute("INSERT INTO fin_transactions (id, account_id, posted, amount, description, merchant_key, category, created_at) "
              "VALUES ('B1', 'CHK', ?, 100, 'BONUS', 'in:bonus', 'Income', 'x')", (other[-1] + "-02",))
    checks = [x for x in service.data_checks(c, month) if x["kind"] == "no_income" and x["month"] == month]
    assert checks and checks[0]["deposits"], service.data_checks(c, month)
    pay_id = next(d["id"] for d in checks[0]["deposits"] if d["merchant"] == "ACME PAYROLL" or "ACME" in (d["merchant"] or ""))
    service.set_transaction_category(c, pay_id, "Income", apply_to_similar=True)
    assert service.totals(c, *service.month_bounds(month))["income"] > 0
    assert not [x for x in service.data_checks(c, month) if x["kind"] == "no_income" and x["month"] == month]

# Nothing downloaded at all into bank accounts that month: the check says data is missing.
with get_db() as c:
    c.execute("DELETE FROM fin_transactions WHERE account_id = 'CHK' AND substr(posted, 1, 7) = ?", (month,))
    msg = [x for x in service.data_checks(c, month) if x["kind"] == "no_income" and x["month"] == month]
    assert msg and "no deposits at all" in msg[0]["text"] and not msg[0]["deposits"], msg

# A card whose purchases arrive positive is flagged.
with get_db() as c:
    c.execute("UPDATE fin_transactions SET amount = -amount WHERE account_id = 'CARD'")
    assert [x for x in service.data_checks(c) if x["kind"] == "card_signs"]
print("finance math ok")
