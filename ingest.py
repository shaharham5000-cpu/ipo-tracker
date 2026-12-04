"""Ingestion: CSV/Excel import + connector registry. No site is scraped by default."""
import hashlib, io, os, threading, time, zipfile
import pandas as pd
import db

REQUIRED = {
    "ipo": ["company"],
    "gmp": ["company", "gmp", "observed_at", "source_name"],
    "subscription": ["company", "day_label", "observed_at", "source_name"],
    "listing": ["company", "listing_price"],
}
SUB_COLS = ["qib", "nii", "retail", "employee", "shareholder", "overall"]
LST_COLS = ["listing_price", "open_price", "high_price", "low_price", "close_price", "price_1w", "price_1m", "price_3m"]


def _n(v):
    return None if pd.isna(v) or v == "" else float(v)


def _ts(v):
    t = pd.Timestamp(v)
    t = t.tz_localize(db.IST) if t.tzinfo is None else t.tz_convert(db.IST)
    return t.isoformat()


def import_df(c, kind, df):
    miss = [k for k in REQUIRED[kind] if k not in df.columns]
    if miss:
        return 0, [f"missing columns: {miss}"]
    ok, errs = 0, []
    for i, r in df.iterrows():
        try:
            if kind == "ipo":
                ok += bool(db.add_ipo(c, {k: (None if pd.isna(v) else v) for k, v in r.items()}))
                continue
            iid = db.ipo_id_by_name(c, r["company"])
            if iid is None:
                raise ValueError(f"unknown IPO '{r['company']}'")
            now = db.now_ist().isoformat()
            if kind == "gmp":
                un = pd.isna(r["gmp"])
                if c.execute("SELECT 1 FROM gmp_observation WHERE ipo_id=? AND observed_at=? AND source_name=? AND gmp IS ?",
                             (iid, _ts(r["observed_at"]), r["source_name"], None if un else float(r["gmp"]))).fetchone():
                    continue  # duplicate observation: skipped, never overwritten
                c.execute("""INSERT INTO gmp_observation(ipo_id,gmp,observed_at,recorded_at,source_name,source_url,verification,note)
                    VALUES (?,?,?,?,?,?,?,?)""", (iid, None if un else float(r["gmp"]), _ts(r["observed_at"]), now,
                    r["source_name"], r.get("source_url"), "unavailable" if un else r.get("verification", "reported"), r.get("note")))
            elif kind == "subscription":
                if c.execute("SELECT 1 FROM ipo_subscription_history WHERE ipo_id=? AND day_label=? AND observed_at=? AND source_name=?",
                             (iid, r["day_label"], _ts(r["observed_at"]), r["source_name"])).fetchone():
                    continue
                c.execute("""INSERT INTO ipo_subscription_history(ipo_id,day_label,observed_at,qib,nii,retail,employee,
                    shareholder,overall,is_final,source_name,source_url,recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (iid, r["day_label"], _ts(r["observed_at"]), *[_n(r.get(k)) for k in SUB_COLS],
                     int(r.get("is_final", 0) or 0), r["source_name"], r.get("source_url"), now))
            else:
                vals = [_n(r.get(k)) for k in LST_COLS]
                c.execute(f"""INSERT INTO ipo_listing_performance(ipo_id,{','.join(LST_COLS)},source_name,source_url,recorded_at)
                    VALUES (?,{','.join('?'*8)},?,?,?) ON CONFLICT(ipo_id) DO UPDATE SET
                    {','.join(k+'=excluded.'+k for k in LST_COLS)},source_name=excluded.source_name,
                    source_url=excluded.source_url,recorded_at=excluded.recorded_at""",
                    (iid, *vals, r.get("source_name"), r.get("source_url"), now))
            ok += 1
        except Exception as e:
            errs.append(f"row {i + 2}: {e}")
    c.commit()
    db.log_update(c, "CSV/Excel import", "error" if errs and not ok else "success", ok,
                  f"{kind}: {ok} imported, {len(errs)} failed. " + "; ".join(errs[:5]))
    return ok, errs


# ---------------------------------------------------------------- connector architecture
INBOX = "inbox"
BASES = ("unadjusted_close", "adjusted_close")


class Connector:
    """Every connector declares its identity and implements fetch(). Validation happens in import_df/parse_prices;
    duplicate prevention via file hash + per-row existence checks; errors are caught in refresh_all and logged."""
    name = ""; data_class = ""; website = ""; auth = "none"; target = ""; automation = ""; log_name = "CSV/Excel import"

    def fetch(self, c):  # -> (rows_imported, [errors], units_processed)
        raise NotImplementedError


def parse_prices(df, source_name, basis, source_url=None):
    """Map NSE bhavcopy-style columns (old: SYMBOL/OPEN/.../TIMESTAMP, UDiFF: TckrSymb/OpnPric/.../TradDt)."""
    cols = {k.upper(): k for k in df.columns}
    pick = lambda *n: next((cols[x.upper()] for x in n if x.upper() in cols), None)
    m = [pick("SYMBOL", "TckrSymb"), pick("OPEN", "OpnPric"), pick("HIGH", "HghPric"), pick("LOW", "LwPric"),
         pick("CLOSE", "ClsPric"), pick("TIMESTAMP", "TradDt", "DATE", "DATE1")]
    if None in m:
        raise ValueError(f"unrecognised price columns: {list(df.columns)[:8]}")
    out = pd.DataFrame({"symbol": df[m[0]].astype(str).str.strip().str.upper(),
                        "open": df[m[1]], "high": df[m[2]], "low": df[m[3]], "close": df[m[4]],
                        "trade_date": pd.to_datetime(df[m[5]], format="mixed").dt.strftime("%Y-%m-%d")})
    out["price_basis"], out["source_name"], out["source_url"] = basis, source_name, source_url
    return out


def store_prices(c, p):
    syms = {r[0].upper() for r in c.execute("SELECT symbol FROM ipo WHERE symbol IS NOT NULL")}
    n, now = 0, db.now_ist().isoformat()
    for r in p[p.symbol.isin(syms)].itertuples():
        n += c.execute("""INSERT OR IGNORE INTO ipo_price_history(symbol,trade_date,open,high,low,close,price_basis,
            source_name,source_url,recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                       (r.symbol, r.trade_date, _n(r.open), _n(r.high), _n(r.low), _n(r.close), r.price_basis,
                        r.source_name, r.source_url, now)).rowcount
    c.commit()
    return n


def derive_listing_from_prices(c):
    """Fill NULL listing-day OHLC and 1W/1M/3M closes from stored prices. Uses ONE price basis per IPO (that of the
    listing-day row); never mixes adjusted and unadjusted. Does not set listing_price (pre-open discovery price)."""
    ph = pd.read_sql("SELECT * FROM ipo_price_history", c)
    if ph.empty:
        return 0
    ph["d"] = pd.to_datetime(ph.trade_date)
    n = 0
    for iid, sym, ld in c.execute("SELECT id,symbol,listing_date FROM ipo WHERE symbol IS NOT NULL AND listing_date IS NOT NULL").fetchall():
        p = ph[ph.symbol == sym.upper()]
        day = p[p.trade_date == ld]
        if day.empty:
            continue
        r = day.iloc[0]
        p = p[(p.price_basis == r.price_basis) & (p.source_name == r.source_name)]
        d0 = pd.Timestamp(ld)

        def close_at(k):
            t = d0 + pd.Timedelta(days=k)
            w = p[(p.d <= t) & (p.d >= t - pd.Timedelta(days=4))]
            return None if w.empty or t > pd.Timestamp.now() else float(w.sort_values("d").iloc[-1].close)
        v = [r.open, r.high, r.low, r.close, close_at(7), close_at(30), close_at(90)]
        v = [None if x is None or pd.isna(x) else float(x) for x in v]
        cols = ["open_price", "high_price", "low_price", "close_price", "price_1w", "price_1m", "price_3m"]
        src = f"derived from {r.source_name} ({r.price_basis})"
        c.execute(f"""INSERT INTO ipo_listing_performance(ipo_id,{','.join(cols)},source_name,recorded_at)
            VALUES (?,{','.join('?'*7)},?,?) ON CONFLICT(ipo_id) DO UPDATE SET
            {','.join(f'{k}=COALESCE(ipo_listing_performance.{k},excluded.{k})' for k in cols)}""",
                  (iid, *v, src, db.now_ist().isoformat()))
        n += 1
    c.commit()
    return n


class FileDrop(Connector):
    """Reads files you place in inbox/<target>/ (e.g. downloaded NSE/BSE reports, registrar exports).
    No network access; hash-based duplicate prevention."""
    automation = "file-drop (works; verified by tests with mocked files)"

    def __init__(self, target, name, data_class, website, basis="unadjusted_close"):
        self.target, self.name, self.data_class, self.website, self.basis = target, name, data_class, website, basis
        self.log_name = name

    def load(self, c, fname, raw):
        if self.target == "prices":
            if fname.lower().endswith(".zip"):
                z = zipfile.ZipFile(io.BytesIO(raw)); raw = z.read(z.namelist()[0]); fname = z.namelist()[0]
            df = pd.read_csv(io.BytesIO(raw)) if fname.lower().endswith(".csv") else pd.read_excel(io.BytesIO(raw))
            n = store_prices(c, parse_prices(df, self.name, self.basis))
            derive_listing_from_prices(c)
            return n, []
        df = pd.read_csv(io.BytesIO(raw)) if fname.lower().endswith(".csv") else pd.read_excel(io.BytesIO(raw))
        return import_df(c, self.target, df)

    def fetch(self, c):
        d = os.path.join(INBOX, self.target)
        os.makedirs(d, exist_ok=True)
        rows, errs, units = 0, [], 0
        for f in sorted(os.listdir(d)):
            if not f.lower().endswith((".csv", ".xlsx", ".zip")):
                continue
            raw = open(os.path.join(d, f), "rb").read()
            h = hashlib.sha256(raw).hexdigest()
            if c.execute("SELECT 1 FROM processed_files WHERE sha256=?", (h,)).fetchone():
                continue
            units += 1
            try:
                r, e = self.load(c, f, raw)
                rows += r; errs += [f"{f}: {x}" for x in e]
                c.execute("INSERT INTO processed_files VALUES (?,?,?,?)", (h, self.target, f, db.now_ist().isoformat()))
                c.commit()
            except Exception as ex:  # bad file: logged, not marked processed, other files continue
                errs.append(f"{f}: {ex}")
        return rows, errs, units


CONNECTORS = {x.name: x for x in [
    FileDrop("ipo", "Inbox: IPO master files", "official/manual", "inbox/ipo"),
    FileDrop("prices", "Inbox: NSE bhavcopy (unadjusted)", "official exchange", "https://www.nseindia.com (manual download)"),
    FileDrop("gmp", "Inbox: GMP files", "unofficial GMP", "inbox/gmp"),
    FileDrop("subscription", "Inbox: subscription files", "official/manual", "inbox/subscription"),
    FileDrop("listing", "Inbox: listing files", "official/manual", "inbox/listing"),
]}

# Sources investigated and deliberately NOT automated.
BLOCKED = [
    ("NSE India", "official exchange", "nseindia.com", "none", "Terms of Use prohibit systematic/automated collection (scraping, extraction). Not automated; manual download + file-drop."),
    ("BSE India", "official exchange", "bseindia.com", "none", "Terms not verified and no documented public API confirmed. Not automated."),
    ("SEBI filings", "official regulator", "sebi.gov.in", "none", "No permitted feed verified. Not automated; enter DRHP/RHP figures manually."),
    ("IPO registrars", "official/registrar", "KFin, MUFG Link Intime, Bigshare", "none", "No subscription/master feed verified. Not automated."),
    ("InvestorGain", "unofficial GMP", "investorgain.com", "none", "No automated-use permission found. Manual/CSV only."),
    ("Chittorgarh", "unofficial GMP", "chittorgarh.com", "none", "No automated-use permission found. Manual/CSV only."),
    ("IPO Watch / IPO Central", "unofficial GMP", "-", "none", "Terms not reviewed. Manual/CSV only."),
]


def connector_report():
    r = [dict(connector=n.name, data_class=n.data_class, source=n.website, auth=n.auth, status=n.automation) for n in CONNECTORS.values()]
    r += [dict(connector=a, data_class=b, source=c_, auth=d, status="NOT AUTOMATED - " + e) for a, b, c_, d, e in BLOCKED]
    return pd.DataFrame(r)


def refresh_all(c):
    msgs = ["No automated network connectors are enabled (see connector report); file-drop connectors were checked."]
    for name, cn in CONNECTORS.items():
        try:
            rows, errs, units = cn.fetch(c)
        except Exception as e:
            rows, errs, units = 0, [str(e)], 0
        st = "error" if errs and not rows else ("skipped" if units == 0 else "success")
        db.log_update(c, name, st, rows, "; ".join(errs[:5]) or ("no new files" if units == 0 else f"{units} file(s)"))
        msgs.append(f"{name}: {st}, {rows} rows" + (f", errors: {errs[:2]}" if errs else ""))
    set_setting(c, "last_refresh", db.now_ist().isoformat())
    return msgs


# ---------------------------------------------------------------- settings, scheduler, alerts, conflicts
def get_setting(c, k, default=None):
    r = c.execute("SELECT value FROM settings WHERE key=?", (k,)).fetchone()
    return r[0] if r else default


def set_setting(c, k, v):
    c.execute("INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, str(v)))
    c.commit()


_started = False


def start_scheduler():
    """In-process timer: runs only while this Streamlit process is alive. Interval 0 = off."""
    global _started
    if _started:
        return
    _started = True

    def loop():
        last = 0
        while True:
            time.sleep(30)
            try:
                cc = db.conn()
                mins = int(get_setting(cc, "refresh_minutes", "0"))
                if mins > 0 and time.time() - last >= mins * 60:
                    refresh_all(cc); last = time.time()
                cc.close()
            except Exception:
                pass
    threading.Thread(target=loop, daemon=True).start()


def gmp_conflicts(c, tol_pp=2.0, max_gap_h=12):
    """Compare each source's latest GMP per IPO. Flag if spread > tol_pp (percentage points of upper price) and the
    observations are within max_gap_h of each other; otherwise mark not comparable."""
    o = db.observations(c)
    if o.empty:
        return pd.DataFrame()
    o = o[o.gmp.notna()]
    rows = []
    for iid, g in o.groupby("ipo_id"):
        last = g.sort_values("observed_at").groupby("source_name").tail(1)
        if len(last) < 2:
            continue
        spread = (last.gmp.max() - last.gmp.min()) / g.price_max.iloc[0] * 100
        gap = (last.observed_at.max() - last.observed_at.min()).total_seconds() / 3600
        flag = "CONFLICT" if gap <= max_gap_h and spread > tol_pp else "ok" if gap <= max_gap_h else "not simultaneous"
        rows.append(dict(company=g.company.iloc[0], sources=", ".join(f"{s}={v:g}" for s, v in zip(last.source_name, last.gmp)),
                         spread_pp=round(spread, 2), gap_hours=round(gap, 1), flag=flag))
    return pd.DataFrame(rows)


def alerts(c):
    out = []
    for r in c.execute("""SELECT s.name,l.status,l.message,l.ran_at FROM data_update_logs l JOIN data_sources s ON s.id=l.source_id
        WHERE l.id IN (SELECT MAX(id) FROM data_update_logs GROUP BY source_id) AND l.status='error'"""):
        out.append(("error", f"Connector failed: {r[0]} at {r[3]} - {r[2]}"))
    q = lambda s: [x[0] for x in c.execute(s)]
    for n in q("SELECT company FROM ipo WHERE status IN ('Upcoming','Open') AND (price_max IS NULL OR lot_size IS NULL)"):
        out.append(("warning", f"{n}: price band or lot size missing"))
    cutoff = (db.now_ist() - db.STALE_AFTER).isoformat()
    for (n,) in c.execute("""SELECT company FROM ipo i WHERE status IN ('Open','Closed') AND NOT EXISTS (SELECT 1 FROM
            gmp_observation g WHERE g.ipo_id=i.id AND g.gmp IS NOT NULL AND g.observed_at > ?)""", (cutoff,)).fetchall():
        out.append(("warning", f"{n}: no fresh GMP observation (<24h)"))
    for n in q("SELECT company FROM ipo i WHERE status='Listed' AND NOT EXISTS (SELECT 1 FROM ipo_listing_performance p WHERE p.ipo_id=i.id)"):
        out.append(("warning", f"{n}: listed but no listing performance data"))
    for n in q("""SELECT company FROM ipo i WHERE status IN ('Closed','Allotted','Listed') AND NOT EXISTS
        (SELECT 1 FROM ipo_subscription_history s WHERE s.ipo_id=i.id AND s.is_final=1)"""):
        out.append(("warning", f"{n}: no final subscription figures"))
    lr = get_setting(c, "last_refresh")
    out.append(("info", f"Last refresh run: {lr or 'never'}"))
    return out
