"""Pure, testable formulas. Missing/invalid inputs return None - never a made-up number."""
import math
import numpy as np
import pandas as pd
import db


def _ok(*v):
    return all(x is not None and not (isinstance(x, float) and math.isnan(x)) for x in v)


def pct(new, base):
    return (new - base) / base * 100 if _ok(new, base) and base != 0 else None


def listing_gain(issue, listing):   # ((Listing - Issue) / Issue) x 100
    return pct(listing, issue)


def hpr(issue, current):            # ((Current - Issue) / Issue) x 100
    return pct(current, issue)


def ratio(n, d):
    return n / d if _ok(n, d) and d != 0 else None


def margin(n, rev):
    r = ratio(n, rev)
    return None if r is None else r * 100


def sub_times(bids, offered):       # subscription multiple = shares bid for / shares offered
    return ratio(bids, offered)


def mcap(price, shares_cr):         # Rs cr when shares in crore
    return price * shares_cr if _ok(price, shares_cr) else None


def pe(price, eps):
    return ratio(price, eps) if _ok(eps) and eps > 0 else None   # negative EPS: not meaningful


def pb(price, bvps):
    return ratio(price, bvps) if _ok(bvps) and bvps > 0 else None


def ev_ebitda(mc, net_debt, ebitda):
    return ratio(mc + net_debt, ebitda) if _ok(mc, net_debt, ebitda) and ebitda > 0 else None


def ps(mc, revenue):
    return ratio(mc, revenue)


def forecast_table(c):
    """Last non-'unavailable' GMP observed at/before 09:15 IST on listing date vs actual listing gain."""
    ipo = pd.read_sql("""SELECT i.id ipo_id, i.company, i.category, i.listing_date, i.issue_price, i.price_max,
        p.listing_price FROM ipo i JOIN ipo_listing_performance p ON p.ipo_id=i.id
        WHERE p.listing_price IS NOT NULL AND i.listing_date IS NOT NULL""", c)
    obs = db.observations(c)
    rows = []
    for _, r in ipo.iterrows():
        base = r.issue_price if _ok(r.issue_price) else r.price_max
        if obs.empty or not _ok(base):
            continue
        cut = pd.Timestamp(f"{r.listing_date} 09:15").tz_localize("Asia/Kolkata")
        o = obs[(obs.ipo_id == r.ipo_id) & obs.gmp.notna() & (obs.verification != "unavailable")
                & (obs.observed_at <= cut)]
        if o.empty:
            continue
        last = o.iloc[-1]
        imp_gain = last.gmp / base * 100
        act = listing_gain(base, r.listing_price)
        err = imp_gain - act
        rows.append(dict(company=r.company, category=r.category, last_gmp=last.gmp,
                         gmp_observed_at=last.observed_at, implied_price=base + last.gmp,
                         implied_gain=imp_gain, actual_gain=act, error=err, abs_error=abs(err),
                         direction_ok=bool(np.sign(imp_gain) == np.sign(act))))
    return pd.DataFrame(rows)


def forecast_metrics(f):
    if f.empty:
        return {}
    return {"N": len(f), "Mean error (pp)": f.error.mean(), "MAE (pp)": f.abs_error.mean(),
            "RMSE (pp)": float(np.sqrt((f.error ** 2).mean())),
            "Directional accuracy %": f.direction_ok.mean() * 100}
