#!/usr/bin/env python3
"""
CANSLIM / VCP breakout scanner — ดึงราคาจาก Yahoo Finance (ผ่าน yfinance) แล้วสร้างรายงาน HTML

ตัวอย่าง:
    python canslim.py CHA NVDA PTT.BK
    python canslim.py AAPL --watch 5          # อัปเดตทุก 5 นาที (หน้าเว็บรีเฟรชเอง)
    python canslim.py --file watchlist.txt     # อ่านรายชื่อหุ้นจากไฟล์

หุ้นไทยให้เติม .BK ท้ายชื่อ เช่น PTT.BK, CPALL.BK, DELTA.BK
ราคาเป็นข้อมูลล่าช้าตามที่ Yahoo ให้ (โดยทั่วไป ~15 นาทีระหว่างตลาดเปิด)
ไม่ใช่คำแนะนำการลงทุน
"""
from __future__ import annotations

import argparse
import html
import json
import math
import sys
import time
import webbrowser
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

# ---------- ค่าตั้งต้นของสูตร (แก้ได้) ----------
BUY_ZONE = 0.05        # ซื้อได้ไม่เกิน 5% เหนือ pivot
STOP_PCT = 0.08        # stop loss 8% จาก pivot
VOL_SURGE = 1.4        # วอลุ่มวันเบรก >= 1.4 เท่าค่าเฉลี่ย 50 วัน
ZIGZAG = 0.05          # ใช้หาจุดยอด/ก้นของแต่ละรอบย่อตัว (5%)
BASE_LOOKBACK = 260    # มองย้อนหลังหาฐานราคา ~1 ปี


# ---------- ดึงข้อมูล ----------
def fetch(ticker: str):
    import yfinance as yf

    t = yf.Ticker(ticker)
    df = t.history(period="2y", interval="1d", auto_adjust=True)
    if df is None or df.empty:
        raise ValueError(f"ไม่พบข้อมูลของ {ticker} (หุ้นไทยต้องเติม .BK)")
    df = df[["Open", "High", "Low", "Close", "Volume"]].dropna()
    df.index = pd.to_datetime(df.index).tz_localize(None)

    # ราคาล่าสุดระหว่างวัน (ถ้ามี) — ใส่แทนแท่งวันนี้
    try:
        last = float(t.fast_info["last_price"])
        if last > 0 and not math.isnan(last):
            df.iloc[-1, df.columns.get_loc("Close")] = last
            df.iloc[-1, df.columns.get_loc("High")] = max(df["High"].iloc[-1], last)
            df.iloc[-1, df.columns.get_loc("Low")] = min(df["Low"].iloc[-1], last)
    except Exception:
        pass

    info = {}
    try:
        info = t.info or {}
    except Exception:
        pass

    q_eps = None
    try:
        qi = t.quarterly_income_stmt
        for key in ("Diluted EPS", "Basic EPS"):
            if qi is not None and key in qi.index:
                q_eps = qi.loc[key].dropna().sort_index()
                break
    except Exception:
        pass
    return df, info, q_eps


def fetch_index(ticker: str) -> pd.DataFrame | None:
    import yfinance as yf

    idx = "^SET.BK" if ticker.upper().endswith(".BK") else "^GSPC"
    try:
        d = yf.Ticker(idx).history(period="2y", interval="1d", auto_adjust=True)
        d.index = pd.to_datetime(d.index).tz_localize(None)
        return d[["Close"]].rename(columns={"Close": "Index"}).assign(name=idx)
    except Exception:
        return None


# ---------- วิเคราะห์ ----------
def zigzag(close: np.ndarray, pct: float):
    """คืนรายการ (index, ราคา, 'H'|'L') ของจุดกลับตัวที่แกว่งเกิน pct"""
    pts = []
    trend = 0
    hi_i = lo_i = 0
    for i in range(1, len(close)):
        if close[i] > close[hi_i]:
            hi_i = i
        if close[i] < close[lo_i]:
            lo_i = i
        if trend >= 0 and close[i] <= close[hi_i] * (1 - pct) and hi_i > (pts[-1][0] if pts else -1):
            pts.append((hi_i, close[hi_i], "H"))
            trend, lo_i = -1, i
        elif trend <= 0 and close[i] >= close[lo_i] * (1 + pct) and lo_i > (pts[-1][0] if pts else -1):
            pts.append((lo_i, close[lo_i], "L"))
            trend, hi_i = 1, i
    return pts


@dataclass
class Result:
    ticker: str
    name: str
    currency: str
    df: pd.DataFrame
    price: float
    chg: float
    pivot: float | None
    pivot_date: str | None
    stop: float | None
    r2: float | None
    r3: float | None
    status: str
    status_th: str
    breakout_date: str | None
    breakout_vol: float | None
    vol_ratio: float
    high52: float
    low52: float
    contractions: list = field(default_factory=list)
    checks: list = field(default_factory=list)
    score: int = 0


def analyze(ticker, df, info, q_eps, idx) -> Result:
    df = df.copy()
    df["MA50"] = df["Close"].rolling(50).mean()
    df["MA200"] = df["Close"].rolling(200).mean()
    df["AvgVol50"] = df["Volume"].rolling(50).mean().shift(1)
    df["VolRatio"] = df["Volume"] / df["AvgVol50"]

    close = df["Close"].to_numpy()
    n = len(df)
    price = float(close[-1])
    chg = float(close[-1] / close[-2] - 1) if n > 1 else 0.0
    last252 = df.iloc[-252:]
    high52 = float(last252["High"].max())
    low52 = float(last252["Low"].min())
    vol_ratio = float(df["VolRatio"].iloc[-1]) if not math.isnan(df["VolRatio"].iloc[-1]) else 0.0

    # --- หาฐานราคา & รอบย่อตัว (VCP contractions) ---
    start = max(0, n - BASE_LOOKBACK)
    pts = zigzag(close, ZIGZAG)
    contractions = []
    for a, b in zip(pts, pts[1:]):
        if a[2] == "H" and b[2] == "L" and b[0] >= start:
            contractions.append({"hi_i": a[0], "lo_i": b[0], "hi": a[1], "lo": b[1],
                                 "depth": b[1] / a[1] - 1})

    # pivot = ยอดสูงสุดของฐาน (4 รอบย่อตัวล่าสุด) — ราคาต้องทะลุจุดนี้ถึงจะนับว่าเบรกเอาต์
    contractions = contractions[-4:]
    pivot = pivot_i = None
    if contractions:
        top = max(contractions, key=lambda c: c["hi"])
        pivot, pivot_i = float(top["hi"]), top["hi_i"]

    breakout_date = breakout_vol = None
    if pivot is None:
        status, status_th = "no_base", "ยังไม่พบฐานราคาที่ชัดเจน"
        stop = r2 = r3 = None
    else:
        stop = pivot * (1 - STOP_PCT)
        risk = pivot - stop
        r2, r3 = pivot + 2 * risk, pivot + 3 * risk
        # วันแรกที่ปิดเหนือ pivot หลังก้นล่าสุด
        lo_i = contractions[-1]["lo_i"]
        bo_i = None
        for i in range(lo_i + 1, n):
            if close[i] > pivot:
                bo_i = i
                break
        if bo_i is not None:
            breakout_date = df.index[bo_i].strftime("%Y-%m-%d")
            breakout_vol = float(df["VolRatio"].iloc[bo_i])
        if price < stop:
            status, status_th = "failed", "หลุด stop แล้ว — หลีกเลี่ยง"
        elif price < pivot:
            gap = pivot / price - 1
            status, status_th = "base", f"อยู่ในฐาน รอเบรก pivot (ห่างอีก {gap:.1%})"
        elif price <= pivot * (1 + BUY_ZONE):
            vol_ok = (breakout_vol or 0) >= VOL_SURGE or vol_ratio >= VOL_SURGE
            status = "buy" if vol_ok else "buy_lowvol"
            status_th = ("อยู่ในช่วงซื้อ (เบรกพร้อมวอลุ่ม)" if vol_ok
                         else "อยู่ในช่วงซื้อ แต่วอลุ่มยังไม่ยืนยัน")
        else:
            status, status_th = "extended", f"วิ่งเกินช่วงซื้อแล้ว (+{price / pivot - 1:.1%} จาก pivot) — อย่าไล่"

    # --- เช็คลิสต์ CANSLIM ---
    checks = []

    def add(letter, label, ok, detail):
        checks.append({"l": letter, "label": label, "ok": ok, "detail": detail})

    # C: EPS ไตรมาสล่าสุดเทียบปีก่อน
    if q_eps is not None and len(q_eps) >= 5 and q_eps.iloc[-5] > 0:
        g = q_eps.iloc[-1] / q_eps.iloc[-5] - 1
        add("C", "EPS ไตรมาสล่าสุด โต ≥ 25% YoY", g >= 0.25, f"{g:+.0%}")
    elif info.get("earningsQuarterlyGrowth") is not None:
        g = info["earningsQuarterlyGrowth"]
        add("C", "EPS ไตรมาสล่าสุด โต ≥ 25% YoY", g >= 0.25, f"{g:+.0%}")
    else:
        add("C", "EPS ไตรมาสล่าสุด โต ≥ 25% YoY", None, "ไม่มีข้อมูล")
    # A: กำไรรายปี
    eg = info.get("earningsGrowth")
    rg = info.get("revenueGrowth")
    add("A", "กำไร/ยอดขายเติบโต", None if eg is None and rg is None else ((eg or 0) >= 0.25 or (rg or 0) >= 0.2),
        " · ".join(x for x in [f"กำไร {eg:+.0%}" if eg is not None else "",
                               f"ยอดขาย {rg:+.0%}" if rg is not None else ""] if x) or "ไม่มีข้อมูล")
    # N: ใกล้จุดสูงสุด 52 สัปดาห์
    dist = price / high52 - 1
    add("N", "ราคาห่างจุดสูงสุด 52 สัปดาห์ไม่เกิน 15%", dist >= -0.15, f"{dist:+.1%} (high {high52:,.2f})")
    # S: วอลุ่ม
    sv = breakout_vol if breakout_vol else vol_ratio
    add("S", f"วอลุ่มวันเบรก ≥ {VOL_SURGE}× ค่าเฉลี่ย 50 วัน", sv >= VOL_SURGE, f"{sv:.2f}×")
    # L: Relative strength เทียบดัชนี
    idx_name = None
    if idx is not None and len(idx) > 130:
        idx_name = idx["name"].iloc[0]
        j = df[["Close"]].join(idx[["Index"]], how="inner")

        def perf(s, d):
            return s.iloc[-1] / s.iloc[-min(d, len(s) - 1) - 1] - 1

        rs_s = sum(w * perf(j["Close"], d) for w, d in [(2, 63), (1, 126), (1, 189), (1, 252)])
        rs_i = sum(w * perf(j["Index"], d) for w, d in [(2, 63), (1, 126), (1, 189), (1, 252)])
        add("L", f"แข็งแกร่งกว่าดัชนี ({idx_name})", rs_s > rs_i, f"หุ้น {rs_s / 5:+.0%} vs ดัชนี {rs_i / 5:+.0%} (ถ่วงน้ำหนัก)")
    else:
        add("L", "แข็งแกร่งกว่าดัชนี", None, "ไม่มีข้อมูลดัชนี")
    # I: สถาบันถือ
    inst = info.get("heldPercentInstitutions")
    add("I", "สถาบันถือหุ้น ≥ 20%", None if inst is None else inst >= 0.2,
        f"{inst:.0%}" if inst is not None else "ไม่มีข้อมูล")
    # M: แนวโน้มตลาด
    if idx is not None and len(idx) > 200:
        ic = idx["Index"]
        up = ic.iloc[-1] > ic.rolling(50).mean().iloc[-1] > ic.rolling(200).mean().iloc[-1]
        add("M", "ตลาดเป็นขาขึ้น (ดัชนี > MA50 > MA200)", bool(up), idx_name or "")
    else:
        add("M", "ตลาดเป็นขาขึ้น", None, "ไม่มีข้อมูลดัชนี")
    # เทรนด์ของหุ้นเอง (Minervini trend template แบบย่อ)
    ma50, ma200 = df["MA50"].iloc[-1], df["MA200"].iloc[-1]
    if not math.isnan(ma200):
        ok = price > ma50 > ma200
        add("T", "ราคา > MA50 > MA200", bool(ok), f"MA50 {ma50:,.2f} · MA200 {ma200:,.2f}")
    # VCP: รอบย่อตัวแคบลงเรื่อย ๆ
    if len(contractions) >= 2:
        recent = [abs(c["depth"]) for c in contractions]
        tight = all(b <= a * 1.1 for a, b in zip(recent, recent[1:]))
        add("V", "รอบย่อตัวแคบลงเรื่อย ๆ (VCP)", tight, " → ".join(f"-{d:.0%}" for d in recent))

    score = sum(1 for c in checks if c["ok"])
    pd_str = df.index[pivot_i].strftime("%Y-%m-%d") if pivot_i is not None else None

    return Result(
        ticker=ticker.upper(), name=info.get("shortName") or info.get("longName") or ticker.upper(),
        currency=info.get("currency") or "", df=df, price=price, chg=chg,
        pivot=pivot, pivot_date=pd_str, stop=stop, r2=r2, r3=r3,
        status=status, status_th=status_th, breakout_date=breakout_date, breakout_vol=breakout_vol,
        vol_ratio=vol_ratio, high52=high52, low52=low52,
        contractions=[{**c, "hi_d": df.index[c["hi_i"]].strftime("%Y-%m-%d"),
                       "lo_d": df.index[c["lo_i"]].strftime("%Y-%m-%d")} for c in contractions],
        checks=checks, score=score,
    )


# ---------- รายงาน HTML ----------
STATUS_COLOR = {"buy": "#2fbf71", "buy_lowvol": "#d6a72c", "base": "#5b9bd5",
                "extended": "#e07b39", "failed": "#e04848", "no_base": "#888"}


def chart_json(r: Result) -> str:
    d = r.df.iloc[-320:]
    x = [i.strftime("%Y-%m-%d") for i in d.index]

    def col(c):
        return [None if (v is None or (isinstance(v, float) and math.isnan(v))) else round(float(v), 4)
                for v in d[c]]

    vol_colors = ["#3ecf8e" if (vr or 0) >= VOL_SURGE else "#555" for vr in d["VolRatio"].fillna(0)]
    lines = []
    if r.pivot:
        lines = [("Pivot", r.pivot, "#3ecf8e", "dash"), ("Stop", r.stop, "#e04848", "dash"),
                 ("2R", r.r2, "#d6a72c", "dot"), ("3R", r.r3, "#8a7cf0", "dot")]
    marks = []
    for c in r.contractions:
        if c["hi_d"] >= x[0]:
            marks.append({"x0": c["hi_d"], "y0": c["hi"], "x1": c["lo_d"], "y1": c["lo"],
                          "t": f"{c['depth']:.0%}"})
    return json.dumps({
        "x": x, "o": col("Open"), "h": col("High"), "l": col("Low"), "c": col("Close"),
        "ma50": col("MA50"), "ma200": col("MA200"), "v": [int(v) for v in d["Volume"]],
        "vc": vol_colors, "lines": lines, "marks": marks,
        "zone": [r.pivot, r.pivot * (1 + BUY_ZONE)] if r.pivot else None,
        "bo": r.breakout_date,
    }).replace("<", "\\u003c")


def fmt(v, cur=""):
    return "—" if v is None else f"{v:,.2f}"


def card(r: Result, i: int) -> str:
    e = html.escape
    color = STATUS_COLOR.get(r.status, "#888")
    buy_hi = r.pivot * (1 + BUY_ZONE) if r.pivot else None
    own_stop = r.price * (1 - STOP_PCT)
    checks = "".join(
        f"<li class='{'ok' if c['ok'] else ('na' if c['ok'] is None else 'no')}'>"
        f"<b>{e(c['l'])}</b><span>{e(c['label'])}</span><em>{e(str(c['detail']))}</em></li>"
        for c in r.checks)
    total = sum(1 for c in r.checks if c["ok"] is not None)
    bo = (f"เบรก {e(r.breakout_date)} · vol {r.breakout_vol:.2f}×" if r.breakout_date and r.breakout_vol
          else (f"เบรก {e(r.breakout_date)}" if r.breakout_date else "ยังไม่เบรก"))
    return f"""
<section class="stock">
  <header>
    <div><h2>{e(r.ticker)}</h2><p>{e(r.name)} · {e(r.currency)}</p></div>
    <div class="px"><strong>{r.price:,.2f}</strong>
      <span class="{'up' if r.chg >= 0 else 'dn'}">{r.chg:+.2%}</span></div>
  </header>
  <p class="status" style="--c:{color}">{e(r.status_th)}</p>
  <div class="tiles">
    <div class="t g"><small>Pivot / ช่วงซื้อ</small><b>{fmt(r.pivot)}–{fmt(buy_hi)}</b><i>pivot วันที่ {e(r.pivot_date or '—')}</i></div>
    <div class="t r"><small>Stop −{STOP_PCT:.0%} จาก pivot</small><b>{fmt(r.stop)}</b><i>ถ้าซื้อที่ {r.price:,.2f} → stop {own_stop:,.2f}</i></div>
    <div class="t y"><small>เป้า 2R / 3R</small><b>{fmt(r.r2)} / {fmt(r.r3)}</b><i>high 52 สัปดาห์ {r.high52:,.2f}</i></div>
    <div class="t"><small>วอลุ่มวันนี้</small><b>{r.vol_ratio:.2f}×</b><i>{bo}</i></div>
  </div>
  <div class="chart" id="c{i}"></div>
  <h3>เช็คลิสต์ CANSLIM · ผ่าน {r.score}/{total}</h3>
  <ul class="checks">{checks}</ul>
  <script type="application/json" id="d{i}">{chart_json(r)}</script>
</section>"""


def render(results: list[Result], errors: list[str], refresh_min: float | None) -> str:
    now = datetime.now().strftime("%d/%m/%Y %H:%M:%S")
    refresh = f'<meta http-equiv="refresh" content="{int(refresh_min * 60)}">' if refresh_min else ""
    order = {"buy": 0, "buy_lowvol": 1, "base": 2, "extended": 3, "no_base": 4, "failed": 5}
    results = sorted(results, key=lambda r: (order.get(r.status, 9), -r.score))
    summary = "".join(
        f"<tr><td><a href='#s{i}'>{html.escape(r.ticker)}</a></td><td>{r.price:,.2f}</td>"
        f"<td>{fmt(r.pivot)}</td><td style='color:{STATUS_COLOR.get(r.status)}'>{html.escape(r.status_th)}</td>"
        f"<td>{r.score}</td></tr>" for i, r in enumerate(results))
    cards = "".join(f'<div id="s{i}">{card(r, i)}</div>' for i, r in enumerate(results))
    errs = "".join(f"<p class='err'>{html.escape(x)}</p>" for x in errors)
    return f"""<!DOCTYPE html><html lang="th"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">{refresh}
<title>CANSLIM scanner</title>
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Sans+Thai:wght@400;600&display=swap" rel="stylesheet">
<script src="https://cdn.plot.ly/plotly-2.35.2.min.js"></script>
<style>
:root{{--bg:#111315;--card:#1a1d20;--ink:#e8e8e6;--mute:#9aa0a6;--line:#2a2e33}}
*{{box-sizing:border-box;min-width:0}}
body{{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 'IBM Plex Sans Thai',system-ui,sans-serif}}
main{{max-width:1100px;margin:auto;padding:16px}}
h1{{font-size:28px;margin:8px 0 2px}} .sub{{color:var(--mute);margin:0 0 16px}}
table{{width:100%;border-collapse:collapse;margin-bottom:24px}} td,th{{padding:8px;border-bottom:1px solid var(--line);text-align:left}}
th{{color:var(--mute);font-weight:400}} a{{color:var(--ink)}}
.stock{{background:var(--card);border-radius:14px;padding:16px;margin-bottom:24px}}
.stock header{{display:flex;justify-content:space-between;align-items:end;gap:12px;flex-wrap:wrap}}
h2{{margin:0;font-size:26px}} header p{{margin:0;color:var(--mute)}}
.px strong{{font-size:28px;margin-right:8px}} .up{{color:#3ecf8e}} .dn{{color:#e04848}}
.status{{border-left:4px solid var(--c);padding:6px 10px;background:color-mix(in srgb,var(--c) 15%,transparent);border-radius:6px;font-weight:600}}
.tiles{{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:10px;margin:12px 0}}
.t{{background:#23272b;border-radius:10px;padding:10px 12px}} .t small,.t i{{display:block;color:var(--mute);font-style:normal;font-size:13px}}
.t b{{font-size:22px}} .t.g{{background:#16301f}} .t.g b{{color:#6fe3a5}} .t.r{{background:#3a1c1c}} .t.r b{{color:#ff8a80}} .t.y{{background:#33290f}} .t.y b{{color:#f3c75b}}
.chart{{height:520px}}
h3{{font-size:17px;margin:16px 0 8px}}
.checks{{list-style:none;padding:0;margin:0;display:grid;gap:6px}}
.checks li{{display:grid;grid-template-columns:28px 1fr auto;gap:8px;align-items:center;padding:6px 8px;border-radius:8px;background:#23272b}}
.checks b{{text-align:center;border-radius:6px;padding:2px 0}} .checks em{{font-style:normal;color:var(--mute);font-size:13px;text-align:right}}
.checks .ok b{{background:#2fbf71;color:#08140d}} .checks .no b{{background:#5a2a2a}} .checks .na b{{background:#444}}
.err{{color:#ff8a80}} footer{{color:var(--mute);font-size:13px;margin:24px 0}}
@media(max-width:600px){{.chart{{height:420px}} .checks li{{grid-template-columns:28px 1fr}} .checks em{{grid-column:2;text-align:left}}}}
</style></head><body><main>
<h1>CANSLIM / VCP scanner</h1>
<p class="sub">อัปเดต {now}{f' · รีเฟรชทุก {refresh_min:g} นาที' if refresh_min else ''} · ข้อมูลจาก Yahoo Finance (อาจล่าช้า ~15 นาที)</p>
{errs}
<table><thead><tr><th>หุ้น</th><th>ราคา</th><th>Pivot</th><th>สถานะ</th><th>คะแนน</th></tr></thead><tbody>{summary}</tbody></table>
{cards}
<footer>ช่วงซื้อ = pivot ถึง +{BUY_ZONE:.0%} · stop = −{STOP_PCT:.0%} จาก pivot · 2R/3R = pivot + 2/3 เท่าของความเสี่ยง ·
แท่งวอลุ่มสีเขียว = ≥ {VOL_SURGE}× ค่าเฉลี่ย 50 วัน · เป็นเครื่องมือช่วยคัดกรองเท่านั้น ไม่ใช่คำแนะนำการลงทุน</footer>
</main>
<script>
document.querySelectorAll('script[id^=d]').forEach(s => {{
  const d = JSON.parse(s.textContent), el = document.getElementById('c' + s.id.slice(1));
  const tr = [
    {{type:'candlestick',x:d.x,open:d.o,high:d.h,low:d.l,close:d.c,name:'ราคา',
      increasing:{{line:{{color:'#3ecf8e'}}}},decreasing:{{line:{{color:'#e04848'}}}},yaxis:'y'}},
    {{type:'scatter',x:d.x,y:d.ma50,name:'MA50',line:{{color:'#ddd',width:1,dash:'dash'}}}},
    {{type:'scatter',x:d.x,y:d.ma200,name:'MA200',line:{{color:'#8a8f98',width:1}}}},
    {{type:'bar',x:d.x,y:d.v,name:'Volume',marker:{{color:d.vc}},yaxis:'y2',showlegend:false}}
  ];
  const shapes = [], ann = [];
  d.lines.forEach(([n,y,c,dash]) => {{
    shapes.push({{type:'line',xref:'paper',x0:0,x1:1,y0:y,y1:y,line:{{color:c,width:1,dash}}}});
    ann.push({{xref:'paper',x:1,y,text:n+' '+y.toFixed(2),showarrow:false,xanchor:'right',yanchor:'bottom',font:{{color:c,size:11}}}});
  }});
  if (d.zone) shapes.push({{type:'rect',xref:'paper',x0:0,x1:1,y0:d.zone[0],y1:d.zone[1],fillcolor:'rgba(62,207,142,.12)',line:{{width:0}}}});
  d.marks.forEach(m => {{
    tr.push({{type:'scatter',mode:'lines+markers',x:[m.x0,m.x1],y:[m.y0,m.y1],showlegend:false,hoverinfo:'skip',
      line:{{color:'#f0a35e',width:1,dash:'dot'}},marker:{{color:'#f0a35e',size:6}}}});
    ann.push({{x:m.x1,y:m.y1,text:m.t,showarrow:false,yanchor:'top',font:{{color:'#f0a35e',size:11}}}});
  }});
  if (d.bo) shapes.push({{type:'line',x0:d.bo,x1:d.bo,yref:'paper',y0:0,y1:1,line:{{color:'#aaa',width:1,dash:'dot'}}}});
  Plotly.newPlot(el, tr, {{
    paper_bgcolor:'rgba(0,0,0,0)',plot_bgcolor:'rgba(0,0,0,0)',font:{{color:'#ccc'}},
    margin:{{l:44,r:8,t:10,b:30}},showlegend:true,legend:{{orientation:'h',y:1.08}},
    xaxis:{{rangeslider:{{visible:false}},gridcolor:'#262a2e'}},
    yaxis:{{domain:[0.28,1],gridcolor:'#262a2e'}},yaxis2:{{domain:[0,0.22],gridcolor:'#262a2e'}},
    shapes,annotations:ann
  }}, {{responsive:true,displaylogo:false}});
}});
</script></body></html>"""


# ---------- main ----------
def run(tickers, out: Path, refresh_min=None, open_browser=False, quiet=False):
    results, errors = [], []
    idx_cache = {}
    for tk in tickers:
        try:
            df, info, q_eps = fetch(tk)
            key = tk.upper().endswith(".BK")
            if key not in idx_cache:
                idx_cache[key] = fetch_index(tk)
            results.append(analyze(tk, df, info, q_eps, idx_cache[key]))
        except Exception as ex:
            errors.append(f"{tk}: {ex}")
    out.write_text(render(results, errors, refresh_min), encoding="utf-8")
    if not quiet:
        print(f"\n{datetime.now():%H:%M:%S}  {'หุ้น':<10}{'ราคา':>10}{'Pivot':>10}  สถานะ")
        for r in sorted(results, key=lambda r: r.status):
            print(f"          {r.ticker:<10}{r.price:>10,.2f}{fmt(r.pivot):>10}  {r.status_th}  [{r.score}]")
        for e in errors:
            print("  !", e)
        print(f"→ รายงาน: {out.resolve()}")
    if open_browser:
        webbrowser.open(out.resolve().as_uri())
    return results


def main():
    ap = argparse.ArgumentParser(description="CANSLIM / VCP scanner (Yahoo Finance)")
    ap.add_argument("tickers", nargs="*", help="เช่น NVDA CHA PTT.BK")
    ap.add_argument("--file", help="ไฟล์รายชื่อหุ้น บรรทัดละตัว")
    ap.add_argument("--watch", type=float, metavar="นาที", help="ดึงข้อมูลใหม่ทุก N นาที")
    ap.add_argument("--out", default="report.html")
    ap.add_argument("--no-open", action="store_true", help="ไม่เปิดเบราว์เซอร์อัตโนมัติ")
    a = ap.parse_args()

    tickers = list(a.tickers)
    if a.file:
        tickers += [l.split("#")[0].strip() for l in Path(a.file).read_text(encoding="utf-8").splitlines()]
    tickers = [t for t in dict.fromkeys(t.strip() for t in tickers) if t]
    if not tickers:
        tickers = [t.strip() for t in input("ใส่ชื่อหุ้น (คั่นด้วยเว้นวรรค เช่น NVDA PTT.BK): ").split()]
    if not tickers:
        sys.exit("ไม่ได้ใส่ชื่อหุ้น")

    out = Path(a.out)
    run(tickers, out, a.watch, open_browser=not a.no_open)
    while a.watch:
        time.sleep(a.watch * 60)
        run(tickers, out, a.watch)


if __name__ == "__main__":
    main()
