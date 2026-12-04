"""Pages for modules 5-10. Every figure is user/import supplied with a source; nothing is estimated."""
import pandas as pd
import plotly.graph_objects as go
import streamlit as st
import analytics as an
import db
import ingest

TPL = "plotly_dark"
SUB_CATS = ["qib", "nii", "retail", "employee", "shareholder", "overall"]
METRICS = {"revenue": "₹ cr", "ebitda": "₹ cr", "pat": "₹ cr", "eps": "₹", "roe": "%", "roce": "%",
           "debt_to_equity": "x", "net_worth": "₹ cr", "operating_cash_flow": "₹ cr",
           "promoter_holding_pre": "%", "promoter_holding_post": "%", "shares_post_issue_cr": "cr shares",
           "bvps": "₹", "net_debt": "₹ cr"}


def show(df):
    st.dataframe(df.fillna("N/A"), use_container_width=True, hide_index=True)


def pick_ipo(c, key):
    df = db.ipos(c)
    if df.empty:
        st.info("Add an IPO first.")
        return None, None
    n = st.selectbox("IPO", df.company, key=key)
    return int(df.loc[df.company == n, "id"].iloc[0]), n


def sidebar_filters(c):
    df = db.ipos(c)
    st.sidebar.markdown("**Filters**")
    f = {"cat": st.sidebar.multiselect("Category", ["Mainboard", "SME"]),
         "status": st.sidebar.multiselect("Status", ["Upcoming", "Open", "Closed", "Allotted", "Listed", "Withdrawn"]),
         "sector": st.sidebar.multiselect("Sector", sorted(df.sector.dropna().unique())),
         "exch": st.sidebar.multiselect("Exchange", sorted(df.exchange.dropna().unique())), "dates": None}
    if st.sidebar.checkbox("Filter by opening date"):
        f["dates"] = st.sidebar.date_input("Open date range", [])
    return f


def apply_filters(df, f):
    for col, k in [("category", "cat"), ("status", "status"), ("sector", "sector"), ("exchange", "exch")]:
        if f[k]:
            df = df[df[col].isin(f[k])]
    if f["dates"] and len(f["dates"]) == 2:
        d = pd.to_datetime(df.open_date, errors="coerce")
        df = df[(d >= pd.Timestamp(f["dates"][0])) & (d <= pd.Timestamp(f["dates"][1]))]
    return df


def market_overview(c, f):
    alerts_panel(c)
    df = apply_filters(db.ipos(c), f)
    t = db.latest_table(c)
    fresh = t[t.data_status.isin(["reported", "verified"])] if not t.empty else t
    listed_recent = 0
    if not df.empty:
        ld = pd.to_datetime(df.listing_date, errors="coerce")
        listed_recent = int(((df.status == "Listed") & (ld >= pd.Timestamp.now() - pd.Timedelta(days=30))).sum())
    k = [("Total IPOs", len(df)), ("Upcoming", int((df.status == "Upcoming").sum())),
         ("Open", int((df.status == "Open").sum())), ("Listed (30d)", listed_recent),
         ("Mainboard", int((df.category == "Mainboard").sum())), ("SME", int((df.category == "SME").sum())),
         ("Positive GMP", int((fresh.gmp > 0).sum()) if not fresh.empty else 0),
         ("Negative GMP", int((fresh.gmp < 0).sum()) if not fresh.empty else 0)]
    for row in (k[:4], k[4:]):
        for col, (a, b) in zip(st.columns(4), row):
            col.metric(a, b)
    st.caption("GMP counts use only non-stale, non-unavailable latest observations (unofficial, third-party).")
    if not df.empty:
        s = df.status.value_counts()
        st.plotly_chart(go.Figure(go.Bar(x=s.index, y=s.values)).update_layout(template=TPL, title="IPOs by status"),
                        use_container_width=True)


def subscription_page(c):
    iid, name = pick_ipo(c, "sub")
    if not iid:
        return
    with st.expander("Add subscription observation (times subscribed)"):
        with st.form("sub"):
            day = st.text_input("Day label (e.g. Day 1)")
            d, t = st.columns(2)
            dt, tm = d.date_input("Observed date"), t.time_input("Observed time")
            vals = {k: st.number_input(k.upper() + " (x)", 0.0, key="s" + k) for k in SUB_CATS}
            na = st.multiselect("Not applicable / not disclosed", SUB_CATS)
            fin = st.checkbox("Final closing figure")
            src, url = st.text_input("Source name (required)"), st.text_input("Source URL")
            if st.form_submit_button("Save") and day and src:
                obs = pd.Timestamp.combine(dt, tm).tz_localize(db.IST).isoformat()
                c.execute("""INSERT INTO ipo_subscription_history(ipo_id,day_label,observed_at,qib,nii,retail,employee,
                    shareholder,overall,is_final,source_name,source_url,recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                          (iid, day, obs, *[None if k in na else vals[k] for k in SUB_CATS], int(fin), src, url,
                           db.now_ist().isoformat()))
                c.commit()
                st.rerun()
    h = pd.read_sql("SELECT * FROM ipo_subscription_history WHERE ipo_id=? ORDER BY observed_at", c, params=(iid,))
    if h.empty:
        st.info("No subscription data recorded.")
        return
    final = h[h.is_final == 1]
    latest = (final if not final.empty else h).iloc[-1]
    st.subheader("Closing figures" if not final.empty else "Latest (not marked final)")
    fig = go.Figure(go.Bar(x=[k.upper() for k in SUB_CATS], y=[latest[k] for k in SUB_CATS]))
    st.plotly_chart(fig.update_layout(template=TPL, yaxis_title="times subscribed"), use_container_width=True)
    fig = go.Figure([go.Scatter(x=h.day_label, y=h[k], name=k.upper(), mode="lines+markers") for k in SUB_CATS])
    st.plotly_chart(fig.update_layout(template=TPL, title="Day-wise trend"), use_container_width=True)
    show(h.drop(columns=["id", "ipo_id"]))


def fundamentals_page(c):
    iid, name = pick_ipo(c, "fin")
    if not iid:
        return
    with st.expander("Add a figure (source required)"):
        with st.form("fin"):
            a, b, d = st.columns(3)
            fy, m, v = a.text_input("Fiscal year (e.g. FY25)"), b.selectbox("Metric", list(METRICS)), d.number_input("Value", format="%f")
            doc = st.selectbox("Source document", ["DRHP", "RHP", "Annual report", "Exchange disclosure", "Other"])
            ref = st.text_input("Page / URL reference (required)")
            if st.form_submit_button("Save") and fy and ref:
                try:
                    c.execute("INSERT INTO ipo_financials(ipo_id,fiscal_year,metric,value,unit,source_doc,source_ref,recorded_at) VALUES (?,?,?,?,?,?,?,?)",
                              (iid, fy, m, v, METRICS[m], doc, ref, db.now_ist().isoformat()))
                    c.commit()
                    st.rerun()
                except Exception as e:
                    st.error(f"Not saved (duplicate?): {e}")
    f = pd.read_sql("SELECT * FROM ipo_financials WHERE ipo_id=?", c, params=(iid,))
    if f.empty:
        st.info("No financial data recorded. Nothing is estimated.")
        return
    pv = f.pivot_table(index="metric", columns="fiscal_year", values="value", aggfunc="last")
    for num, lab in [("ebitda", "EBITDA margin %"), ("pat", "PAT margin %")]:
        if num in pv.index and "revenue" in pv.index:
            pv.loc[lab + " (derived)"] = [an.margin(pv.loc[num, y], pv.loc["revenue", y]) for y in pv.columns]
    st.dataframe(pv.round(2).fillna("N/A"), use_container_width=True)
    row = db.ipos(c).query("id==@iid").iloc[0]
    price = row.issue_price if pd.notna(row.issue_price) else row.price_max
    if pd.isna(price):
        st.info("Set an issue price / price band max for valuation.")
    else:
        y = sorted(f.fiscal_year.unique())[-1]
        g = lambda m: (f[(f.metric == m) & (f.fiscal_year == y)].value.tolist() or [None])[-1]
        mc = an.mcap(price, g("shares_post_issue_cr"))
        v = {"Market cap (₹ cr)": mc, "P/E": an.pe(price, g("eps")), "P/B": an.pb(price, g("bvps")),
             "EV/EBITDA": an.ev_ebitda(mc, g("net_debt"), g("ebitda")) if mc else None,
             "P/Sales": an.ps(mc, g("revenue")) if mc else None}
        st.subheader(f"Valuation at ₹{price:g} using {y} figures")
        for col, (k, x) in zip(st.columns(5), v.items()):
            col.metric(k, "N/A" if x is None else f"{x:,.2f}")
    st.subheader("Source references")
    show(f[["fiscal_year", "metric", "value", "unit", "source_doc", "source_ref"]])


def listing_page(c):
    iid, name = pick_ipo(c, "lst")
    if iid:
        with st.expander("Add / update listing prices (actual exchange data)"):
            with st.form("lst"):
                p = {k: st.number_input(k, 0.0, key="l" + k) or None for k in ingest.LST_COLS}
                src, url = st.text_input("Source name (required)"), st.text_input("Source URL")
                if st.form_submit_button("Save") and src:
                    ingest.import_df(c, "listing", pd.DataFrame([{"company": name, **p, "source_name": src, "source_url": url}]))
                    st.rerun()
    q = pd.read_sql("""SELECT i.company,i.category,i.issue_price,p.* FROM ipo_listing_performance p
                       JOIN ipo i ON i.id=p.ipo_id""", c)
    if q.empty:
        st.info("No listing data recorded.")
        return
    o = pd.DataFrame({"Company": q.company, "Issue": q.issue_price, "Listing": q.listing_price, "Open": q.open_price,
                      "High": q.high_price, "Low": q.low_price, "Close": q.close_price})
    o["Listing gain %"] = [an.listing_gain(a, b) for a, b in zip(q.issue_price, q.listing_price)]
    for lab, col in [("1W return %", "price_1w"), ("1M return %", "price_1m"), ("3M return %", "price_3m")]:
        o[lab] = [an.hpr(a, b) for a, b in zip(q.issue_price, q[col])]
    lp = pd.read_sql("""SELECT i.company, h.close, h.trade_date, h.price_basis FROM ipo i JOIN ipo_price_history h ON h.symbol=i.symbol
        WHERE h.trade_date=(SELECT MAX(trade_date) FROM ipo_price_history x WHERE x.symbol=h.symbol AND x.price_basis=h.price_basis)""", c)
    if not lp.empty:
        lp = lp.drop_duplicates("company")
        o = o.merge(lp.rename(columns={"company": "Company", "close": "Latest close", "trade_date": "Latest date",
                                       "price_basis": "Price basis"}), on="Company", how="left")
        o["Return since issue %"] = [an.hpr(a, b) for a, b in zip(o.Issue, o["Latest close"])]
    show(o.round(2))
    st.caption("Return columns are measured against the ISSUE price using exchange closing prices; the basis "
               "(unadjusted/adjusted) is shown and never mixed.")
    st.plotly_chart(go.Figure(go.Bar(x=o.Company, y=o["Listing gain %"])).update_layout(template=TPL, title="Listing gain %"),
                    use_container_width=True)


def forecast_page(c):
    f = an.forecast_table(c)
    if f.empty:
        st.info("Needs IPOs with listing price, listing date and a GMP observation before listing.")
        return
    m = an.forecast_metrics(f)
    for col, (k, v) in zip(st.columns(len(m)), m.items()):
        col.metric(k, f"{v:.2f}" if k != "N" else int(v))
    if m["N"] < 30:
        st.warning(f"Only {m['N']} IPO(s) in sample. These figures do not establish that GMP is a reliable predictor.")
    lim = [min(f.implied_gain.min(), f.actual_gain.min()), max(f.implied_gain.max(), f.actual_gain.max())]
    fig = go.Figure([go.Scatter(x=f.implied_gain, y=f.actual_gain, mode="markers", text=f.company, name="IPOs"),
                     go.Scatter(x=lim, y=lim, mode="lines", name="perfect forecast")])
    st.plotly_chart(fig.update_layout(template=TPL, xaxis_title="GMP-implied gain %", yaxis_title="Actual listing gain %"),
                    use_container_width=True)
    cat = f.groupby("category").abs_error.agg(["mean", "count"]).reset_index()
    st.plotly_chart(go.Figure(go.Bar(x=cat.category, y=cat["mean"], text=cat["count"])).update_layout(
        template=TPL, title="MAE by category (label = n)"), use_container_width=True)
    f["gmp_sign"] = f.last_gmp.apply(lambda x: "Positive" if x > 0 else "Negative" if x < 0 else "Zero")
    sg = f.groupby("gmp_sign").actual_gain.agg(["mean", "count"]).reset_index()
    st.plotly_chart(go.Figure(go.Bar(x=sg.gmp_sign, y=sg["mean"], text=sg["count"])).update_layout(
        template=TPL, title="Mean actual gain % by GMP sign (label = n)"), use_container_width=True)
    n = st.selectbox("GMP trend vs listing", f.company)
    o = db.observations(c, db.ipo_id_by_name(c, n))
    fig = go.Figure(go.Scatter(x=o.observed_at, y=o.gmp_pct, mode="lines+markers", name="GMP %"))
    fig.add_hline(y=float(f[f.company == n].actual_gain.iloc[0]), line_dash="dash", annotation_text="actual listing gain %")
    st.plotly_chart(fig.update_layout(template=TPL), use_container_width=True)
    show(f.drop(columns="gmp_sign").round(2))


def sources_page(c):
    st.warning("No automated connectors are configured, so no data is fetched in the background. Nothing here is real-time; "
               "figures are as recent as the last manual entry or import.")
    st.subheader("Connector report")
    show(ingest.connector_report())
    st.caption("Data classes: 1 official exchange/regulator (price files, issue data) | 2 company-reported (ipo_financials, from "
               "DRHP/RHP) | 3 third-party market data (any non-exchange price file; basis labelled) | 4 unofficial GMP "
               "(gmp_observation; not exchange-verified) | 5 manual entry. Drop files in inbox/<ipo|prices|gmp|subscription|listing>/.")
    show(pd.read_sql("SELECT name,kind,url,official,access,note FROM data_sources", c))
    mins = st.number_input("Scheduled refresh every N minutes (0 = off; runs only while this app is running)", 0,
                           1440, int(ingest.get_setting(c, "refresh_minutes", "0")))
    if st.button("Save schedule"):
        ingest.set_setting(c, "refresh_minutes", mins)
    alerts_panel(c)
    if st.button("Refresh all sources"):
        for m in ingest.refresh_all(c):
            st.info(m)
    ok = pd.read_sql("SELECT MAX(ran_at) t FROM data_update_logs WHERE status='success'", c).t[0]
    st.caption(f"Last successful update: {ok or 'never'}")
    kind = st.selectbox("Import type", list(ingest.REQUIRED))
    st.caption(f"Required columns: {ingest.REQUIRED[kind]}. Optional columns match table fields "
               "(e.g. subscription: qib, nii, retail, employee, shareholder, overall, is_final, source_url).")
    up = st.file_uploader("CSV or Excel", type=["csv", "xlsx"])
    if up and st.button("Import"):
        df = pd.read_csv(up) if up.name.endswith(".csv") else pd.read_excel(up)
        ok_n, errs = ingest.import_df(c, kind, df)
        st.success(f"{ok_n} row(s) imported.")
        for e in errs:
            st.error(e)
    show(pd.read_sql("SELECT l.ran_at,s.name source,l.status,l.rows_affected,l.message FROM data_update_logs l "
                     "LEFT JOIN data_sources s ON s.id=l.source_id ORDER BY l.id DESC LIMIT 100", c))


def watchlist_page(c):
    df = db.ipos(c)
    cur = pd.read_sql("SELECT ipo_id FROM watchlist", c).ipo_id.tolist()
    sel = st.multiselect("Watched IPOs", df.company, default=df[df.id.isin(cur)].company)
    if st.button("Save watchlist"):
        c.execute("DELETE FROM watchlist")
        for i in df[df.company.isin(sel)].id:
            c.execute("INSERT INTO watchlist VALUES (?,?)", (int(i), db.now_ist().isoformat()))
        c.commit()
    t = db.latest_table(c)
    if not t.empty and sel:
        show(t[t.company.isin(sel)][["company", "gmp", "change", "gmp_pct", "observed_at", "data_status"]])


def extra_sheets(c, w):
    def strip(d):
        for k in d.columns:
            if pd.api.types.is_datetime64tz_dtype(d[k]):
                d[k] = d[k].dt.tz_localize(None)
        return d
    q = {"Subscription": "SELECT i.company,s.* FROM ipo_subscription_history s JOIN ipo i ON i.id=s.ipo_id",
         "Financials": "SELECT i.company,f.* FROM ipo_financials f JOIN ipo i ON i.id=f.ipo_id",
         "Listing": "SELECT i.company,p.* FROM ipo_listing_performance p JOIN ipo i ON i.id=p.ipo_id",
         "Sources": "SELECT * FROM data_sources", "Update Logs": "SELECT * FROM data_update_logs"}
    for n, s in q.items():
        pd.read_sql(s, c).fillna("N/A").to_excel(w, sheet_name=n, index=False)
    f = an.forecast_table(c)
    if not f.empty:
        strip(f).to_excel(w, sheet_name="GMP Forecast", index=False)


def alerts_panel(c):
    for sev, msg in ingest.alerts(c):
        {"error": st.error, "warning": st.warning}.get(sev, st.caption)(msg)


def gmp_conflicts_panel(c):
    g = ingest.gmp_conflicts(c)
    if not g.empty:
        st.subheader("Cross-source GMP comparison (unofficial data)")
        show(g)
