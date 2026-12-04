"""SQLite layer + GMP calculations. GMP observations are append-only."""
import sqlite3
from datetime import datetime, timedelta, timezone
import numpy as np
import pandas as pd

DB_PATH = "ipo_tracker.db"
STALE_AFTER = timedelta(hours=24)  # observations older than this are never shown as live
IST = timezone(timedelta(hours=5, minutes=30))

SCHEMA = """
CREATE TABLE IF NOT EXISTS ipo (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  company TEXT NOT NULL UNIQUE,
  category TEXT CHECK(category IN ('Mainboard','SME')),
  exchange TEXT, open_date TEXT, close_date TEXT, allotment_date TEXT, listing_date TEXT,
  price_min REAL, price_max REAL, issue_price REAL, lot_size INTEGER,
  issue_size_cr REAL, fresh_issue_cr REAL, ofs_cr REAL,
  registrar TEXT, lead_manager TEXT, symbol TEXT, sector TEXT,
  status TEXT CHECK(status IN ('Upcoming','Open','Closed','Allotted','Listed','Withdrawn'))
);
CREATE TABLE IF NOT EXISTS gmp_observation (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ipo_id INTEGER NOT NULL REFERENCES ipo(id),
  gmp REAL,                      -- NULL = source unavailable at that time
  observed_at TEXT NOT NULL,     -- exact observation timestamp (ISO, IST)
  recorded_at TEXT NOT NULL,
  source_name TEXT NOT NULL,
  source_url TEXT,
  verification TEXT NOT NULL CHECK(verification IN ('reported','verified','unavailable')),
  note TEXT
);
CREATE TRIGGER IF NOT EXISTS gmp_no_update BEFORE UPDATE ON gmp_observation
BEGIN SELECT RAISE(ABORT,'GMP observations are immutable'); END;
CREATE TRIGGER IF NOT EXISTS gmp_no_delete BEFORE DELETE ON gmp_observation
BEGIN SELECT RAISE(ABORT,'GMP observations are immutable'); END;
"""

IPO_COLS = ["company", "category", "exchange", "open_date", "close_date", "allotment_date",
            "listing_date", "price_min", "price_max", "issue_price", "lot_size", "issue_size_cr",
            "fresh_issue_cr", "ofs_cr", "registrar", "lead_manager", "symbol", "sector", "status"]


def conn():
    c = sqlite3.connect(DB_PATH)
    c.execute("PRAGMA foreign_keys=ON")
    c.executescript(SCHEMA)       # v1 tables (IF NOT EXISTS) - existing data untouched
    c.executescript(EXT_SCHEMA)   # v2 additive tables
    c.executescript(V3_SCHEMA)    # v3 additive tables
    seed_sources(c)
    return c


def now_ist():
    return datetime.now(IST)


def add_ipo(c, rec: dict):
    if c.execute("SELECT 1 FROM ipo WHERE lower(company)=lower(?)", (rec.get("company"),)).fetchone():
        return False  # duplicate prevention (case-insensitive)
    vals = [rec.get(k) or None for k in IPO_COLS]  # missing -> NULL -> shown as N/A
    c.execute(f"INSERT OR IGNORE INTO ipo ({','.join(IPO_COLS)}) VALUES ({','.join('?'*len(IPO_COLS))})", vals)
    c.commit()
    return True


def add_gmp(c, ipo_id, gmp, observed_at, source_name, source_url, verification, note=None):
    c.execute("""INSERT INTO gmp_observation
      (ipo_id,gmp,observed_at,recorded_at,source_name,source_url,verification,note)
      VALUES (?,?,?,?,?,?,?,?)""",
              (ipo_id, gmp, observed_at.isoformat(), now_ist().isoformat(),
               source_name, source_url, verification, note))
    c.commit()


def ipos(c):
    return pd.read_sql("SELECT * FROM ipo ORDER BY open_date DESC", c)


def observations(c, ipo_id=None):
    q = """SELECT o.*, i.company, i.price_max FROM gmp_observation o
           JOIN ipo i ON i.id=o.ipo_id"""
    df = pd.read_sql(q + (" WHERE o.ipo_id=?" if ipo_id else "") + " ORDER BY o.observed_at",
                     c, params=(ipo_id,) if ipo_id else None)
    if df.empty:
        return df
    df["observed_at"] = pd.to_datetime(df["observed_at"], format="ISO8601", utc=True).dt.tz_convert("Asia/Kolkata")
    df["gmp_pct"] = df["gmp"] / df["price_max"] * 100
    df["est_listing_price"] = df["price_max"] + df["gmp"]
    df["est_listing_gain_pct"] = df["gmp_pct"]
    g = df.groupby("ipo_id")["gmp"]
    df["prev_gmp"] = g.shift(1)
    df["change"] = df["gmp"] - df["prev_gmp"]
    df["change_pct"] = df["change"] / df["prev_gmp"].abs().replace(0, np.nan) * 100
    return df


def freshness(row_observed_at, verification):
    """Reported / verified / stale / unavailable — stale never shown as live."""
    if verification == "unavailable":
        return "unavailable"
    age = now_ist() - row_observed_at.to_pydatetime()
    return "stale" if age > STALE_AFTER else verification


def latest_table(c):
    obs = observations(c)
    if obs.empty:
        return obs
    last = obs.groupby("ipo_id").tail(1).copy()
    last["data_status"] = [freshness(t, v) for t, v in zip(last["observed_at"], last["verification"])]
    return last


def summary_stats(df):
    v = df["gmp"].dropna()
    if v.empty:
        return {}
    slope = np.polyfit(range(len(v)), v, 1)[0] if len(v) > 1 else 0
    return {"Highest": v.max(), "Lowest": v.min(), "Average": round(v.mean(), 2),
            "Latest": v.iloc[-1],
            "Trend": "Rising" if slope > 0 else "Falling" if slope < 0 else "Flat",
            "Volatility (std)": round(v.std(ddof=0), 2)}


EXT_SCHEMA = """
CREATE TABLE IF NOT EXISTS data_sources (
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE, kind TEXT, url TEXT,
  official INTEGER NOT NULL DEFAULT 0, access TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS data_update_logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, source_id INTEGER REFERENCES data_sources(id),
  ran_at TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('success','error','skipped')),
  rows_affected INTEGER DEFAULT 0, message TEXT);
CREATE TABLE IF NOT EXISTS ipo_subscription_history (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ipo_id INTEGER NOT NULL REFERENCES ipo(id),
  day_label TEXT NOT NULL, observed_at TEXT NOT NULL,
  qib REAL, nii REAL, retail REAL, employee REAL, shareholder REAL, overall REAL,
  is_final INTEGER NOT NULL DEFAULT 0, source_name TEXT NOT NULL, source_url TEXT, recorded_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ipo_financials (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ipo_id INTEGER NOT NULL REFERENCES ipo(id),
  fiscal_year TEXT NOT NULL, metric TEXT NOT NULL, value REAL NOT NULL, unit TEXT,
  source_doc TEXT NOT NULL, source_ref TEXT NOT NULL, recorded_at TEXT NOT NULL,
  UNIQUE(ipo_id, fiscal_year, metric, source_doc));
CREATE TABLE IF NOT EXISTS ipo_listing_performance (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ipo_id INTEGER NOT NULL UNIQUE REFERENCES ipo(id),
  listing_price REAL, open_price REAL, high_price REAL, low_price REAL, close_price REAL,
  price_1w REAL, price_1m REAL, price_3m REAL, source_name TEXT, source_url TEXT, recorded_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS watchlist (ipo_id INTEGER PRIMARY KEY REFERENCES ipo(id), added_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_gmp_ipo_time ON gmp_observation(ipo_id, observed_at);
CREATE INDEX IF NOT EXISTS ix_sub_ipo ON ipo_subscription_history(ipo_id, observed_at);
CREATE INDEX IF NOT EXISTS ix_fin_ipo ON ipo_financials(ipo_id, fiscal_year);
CREATE INDEX IF NOT EXISTS ix_log_time ON data_update_logs(ran_at);
CREATE INDEX IF NOT EXISTS ix_ipo_status ON ipo(status, open_date);
"""

# Registry only. Terms of use for third-party sites have NOT been reviewed; none is auto-fetched.
SOURCES = [
    ("NSE India (issue information)", "official", "https://www.nseindia.com", 1),
    ("BSE India (public issues)", "official", "https://www.bseindia.com", 1),
    ("SEBI (offer documents)", "official", "https://www.sebi.gov.in", 1),
    ("DRHP/RHP (company filings)", "official", "https://www.sebi.gov.in", 1),
    ("IPO registrars (allotment/subscription)", "official", "", 1),
    ("Manual entry", "manual", "", 0),
    ("CSV/Excel import", "manual", "", 0),
    ("InvestorGain (GMP)", "unofficial_gmp", "https://www.investorgain.com", 0),
    ("Chittorgarh (IPO data/GMP)", "unofficial_gmp", "https://www.chittorgarh.com", 0),
    ("IPO Watch (GMP)", "unofficial_gmp", "", 0),
    ("IPO Central (GMP)", "unofficial_gmp", "", 0),
]


def seed_sources(c):
    for n, k, u, o in SOURCES:
        c.execute("INSERT OR IGNORE INTO data_sources(name,kind,url,official,access,note) VALUES (?,?,?,?,?,?)",
                  (n, k, u, o, "manual / CSV import",
                   "No automated connector configured. Review site terms before adding one."))
    c.commit()


def log_update(c, source_name, status, rows=0, message=""):
    sid = c.execute("SELECT id FROM data_sources WHERE name=?", (source_name,)).fetchone()
    c.execute("INSERT INTO data_update_logs(source_id,ran_at,status,rows_affected,message) VALUES (?,?,?,?,?)",
              (sid[0] if sid else None, now_ist().isoformat(), status, rows, message))
    c.commit()


def ipo_id_by_name(c, name):
    r = c.execute("SELECT id FROM ipo WHERE lower(company)=lower(?)", (str(name).strip(),)).fetchone()
    return r[0] if r else None


V3_SCHEMA = """
CREATE TABLE IF NOT EXISTS ipo_price_history (
  id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT NOT NULL, trade_date TEXT NOT NULL,
  open REAL, high REAL, low REAL, close REAL,
  price_basis TEXT NOT NULL CHECK(price_basis IN ('unadjusted_close','adjusted_close')),
  source_name TEXT NOT NULL, source_url TEXT, recorded_at TEXT NOT NULL,
  UNIQUE(symbol, trade_date, source_name, price_basis));
CREATE INDEX IF NOT EXISTS ix_price_sym ON ipo_price_history(symbol, trade_date);
CREATE TABLE IF NOT EXISTS processed_files (
  sha256 TEXT PRIMARY KEY, kind TEXT, filename TEXT, processed_at TEXT);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
"""
