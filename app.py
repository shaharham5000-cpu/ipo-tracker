import io
from datetime import datetime
import pandas as pd
import plotly.graph_objects as go
import streamlit as st
import db
import pages_ext as ext
import ingest

st.set_page_config(page_title="IPO GMP Terminal", layout="wide")
st.markdown("<style>.stApp{background:#0b0f14;color:#d6dde6}</style>", unsafe_allow_html=True)
st.title("Indian IPO GMP Tracker & Research Dashboard")
st.warning("GMP is an unofficial grey-market figure. It is NOT published or verified by NSE, BSE or SEBI. "
           "Treat it as third-party, reported data only.")

c = db.conn()
PAGES = ["Market Overview", "IPO Master", "GMP Tracker", "GMP Historical Analysis", "Subscription Tracker",
         "IPO Fundamental Analysis", "Listing Performance", "GMP Forecast Accuracy", "Data Sources & Logs",
         "Excel Export", "Add IPO", "Manual GMP Entry", "Watchlist"]
page = st.sidebar.radio("Module", PAGES)
flt = ext.sidebar_filters(c)
ingest.start_scheduler()
NA = "N/A"


def show(df):
    st.dataframe(df.fillna(NA), use_container_width=True, hide_index=True)


if page == "GMP Tracker":
    t = db.latest_table(c)
    if t.empty:
        st.info("No GMP observations yet. Use Manual GMP Entry.")
    else:
        out = pd.DataFrame({
            "Company": t["company"], "Latest GMP": t["gmp"], "Previous GMP": t["prev_gmp"],
            "Daily Change": t["change"], "Change %": t["change_pct"].round(2),
            "GMP %": t["gmp_pct"].round(2), "Est. Listing Price": t["est_listing_price"],
            "Observed At": t["observed_at"].dt.strftime("%d %b %Y %H:%M IST"),
            "Source": t["source_name"], "URL": t["source_url"],
            "Status": t["data_status"], "Last Verified": t["recorded_at"]})
        show(out)
        st.caption("Status: reported / verified / stale (>24h old, not live) / unavailable. "
                   f"Page rendered {db.now_ist():%d %b %Y %H:%M IST}.")

    ext.gmp_conflicts_panel(c)

elif page == "GMP Historical Analysis":
    df = db.ipos(c)
    if df.empty:
        st.info("Add an IPO first.")
    else:
        name = st.selectbox("IPO", df["company"])
        ipo_id = int(df.loc[df.company == name, "id"].iloc[0])
        o = db.observations(c, ipo_id)
        if o.empty:
            st.info("No observations recorded for this IPO.")
        else:
            s = db.summary_stats(o)
            cols = st.columns(len(s))
            for col, (k, v) in zip(cols, s.items()):
                col.metric(k, v)
            fig = go.Figure(go.Scatter(x=o["observed_at"], y=o["gmp"], mode="lines+markers",
                                       connectgaps=False, name="GMP"))
            fig.update_layout(template="plotly_dark", yaxis_title="GMP (₹)", title=f"{name} – reported GMP")
            st.plotly_chart(fig, use_container_width=True)
            show(o[["observed_at", "gmp", "gmp_pct", "change", "change_pct", "source_name",
                    "source_url", "verification", "note"]])

elif page == "IPO Master":
    f = st.multiselect("Status", ["Upcoming", "Open", "Closed", "Allotted", "Listed", "Withdrawn"])
    df = ext.apply_filters(db.ipos(c), flt)
    show(df[df.status.isin(f)] if f else df)

elif page == "Add IPO":
    with st.form("ipo"):
        r = {}
        r["company"] = st.text_input("Company name")
        r["category"] = st.selectbox("Category", ["Mainboard", "SME"])
        r["exchange"] = st.selectbox("Exchange", ["NSE", "BSE", "NSE & BSE"])
        for k in ["open_date", "close_date", "allotment_date", "listing_date"]:
            r[k] = st.text_input(k.replace("_", " ").title() + " (YYYY-MM-DD, blank if unknown)")
        a, b, d = st.columns(3)
        r["price_min"] = a.number_input("Price band min", 0.0) or None
        r["price_max"] = b.number_input("Price band max", 0.0) or None
        r["issue_price"] = d.number_input("Issue price", 0.0) or None
        r["lot_size"] = st.number_input("Lot size", 0, step=1) or None
        r["issue_size_cr"] = st.number_input("Issue size (₹ cr)", 0.0) or None
        r["fresh_issue_cr"] = st.number_input("Fresh issue (₹ cr)", 0.0) or None
        r["ofs_cr"] = st.number_input("OFS (₹ cr)", 0.0) or None
        for k in ["registrar", "lead_manager", "symbol", "sector"]:
            r[k] = st.text_input(k.replace("_", " ").title())
        r["status"] = st.selectbox("Status", ["Upcoming", "Open", "Closed", "Allotted", "Listed", "Withdrawn"])
        if st.form_submit_button("Save") and r["company"]:
            if db.add_ipo(c, r):
                st.success("Saved. Blank fields display as N/A.")
            else:
                st.error("Duplicate: an IPO with this name already exists.")

elif page == "Manual GMP Entry":
    df = db.ipos(c)
    if df.empty:
        st.info("Add an IPO first.")
    else:
        with st.form("gmp"):
            name = st.selectbox("IPO", df["company"])
            unavailable = st.checkbox("Source unavailable (log an outage, no value)")
            gmp = st.number_input("GMP (₹)", value=0.0, step=1.0)
            src = st.text_input("Source name (required)")
            url = st.text_input("Source URL")
            dt, tm = st.columns(2)
            d = dt.date_input("Observation date")
            t = tm.time_input("Observation time")
            ver = st.selectbox("Verification", ["reported", "verified"])
            note = st.text_input("Note")
            if st.form_submit_button("Append observation"):
                if not src:
                    st.error("Source name is required.")
                else:
                    ipo_id = int(df.loc[df.company == name, "id"].iloc[0])
                    obs_at = datetime.combine(d, t).replace(tzinfo=db.IST)
                    db.add_gmp(c, ipo_id, None if unavailable else gmp, obs_at, src, url,
                               "unavailable" if unavailable else ver, note)
                    st.success("Appended. Existing observations are never modified.")

elif page == "Excel Export":
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as w:
        db.ipos(c).fillna(NA).to_excel(w, sheet_name="IPO Master", index=False)
        ext.extra_sheets(c, w)
        o = db.observations(c)
        if not o.empty:
            o.assign(observed_at=o["observed_at"].dt.tz_localize(None) if o["observed_at"].dt.tz is not None
                     else o["observed_at"]).to_excel(w, sheet_name="GMP History", index=False)
    st.download_button("Download Excel", buf.getvalue(), "ipo_gmp_export.xlsx")

elif page == "Market Overview":
    ext.market_overview(c, flt)
elif page == "Subscription Tracker":
    ext.subscription_page(c)
elif page == "IPO Fundamental Analysis":
    ext.fundamentals_page(c)
elif page == "Listing Performance":
    ext.listing_page(c)
elif page == "GMP Forecast Accuracy":
    ext.forecast_page(c)
elif page == "Data Sources & Logs":
    ext.sources_page(c)
elif page == "Watchlist":
    ext.watchlist_page(c)
