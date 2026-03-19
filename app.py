"""
NIFTY OI Dashboard  — Render-Ready + OI Δ % per 3-min snapshot
─────────────────────────────────────────────────────────────
KEY FIXES vs uploaded script:
  • OI Δ (lots) and OI Δ % now compare current OI against the
    OI value recorded in the PREVIOUS 3-min cycle (_prev_oi dict)
  • NOT using unreliable net_change from Kite API anymore
  • Both columns update together every 3 min with the OI refresh
  • First cycle shows "NEW" pill (no prior snapshot yet)
  • LTP column stays live at 1-sec interval — untouched

RENDER DEPLOYMENT:
  1. Push repo to GitHub (app.py, requirements.txt, render.yaml)
  2. Render → New Web Service → connect repo
  3. Set env vars in Render dashboard → Environment:
       KITE_API_KEY       = your_api_key
       KITE_ACCESS_TOKEN  = your_access_token
  4. Deploy — Gunicorn starts automatically via render.yaml

LOCAL DEV:
  export KITE_API_KEY=your_api_key
  export KITE_ACCESS_TOKEN=your_access_token
  python app.py
  Open: http://localhost:5000
─────────────────────────────────────────────────────────────
"""

import os
import time
import threading
from datetime import datetime, date
from flask import Flask, jsonify, render_template_string
from kiteconnect import KiteConnect

# ── credentials from environment (set in Render dashboard) ────
API_KEY      = os.environ.get("KITE_API_KEY",      "")
ACCESS_TOKEN = os.environ.get("KITE_ACCESS_TOKEN", "")

# ── Render injects $PORT; fall back to 5000 locally ───────────
PORT = int(os.environ.get("PORT", 5000))

STRIKE_GAP   = 50
OTM_DEPTH    = 5
OI_INTERVAL  = 180   # seconds (3 min)
LTP_INTERVAL = 1     # seconds

app  = Flask(__name__)
kite = KiteConnect(api_key=API_KEY)
kite.set_access_token(ACCESS_TOKEN)

# ── shared state ──────────────────────────────────────────────
oi_data      = {}
ltp_data     = {}
last_oi_time = None
error_msg    = None
ltp_symbols  = []

# ── OI snapshot: symbol → OI from the PREVIOUS 3-min cycle ───
# Used to compute OI Δ lots and OI Δ % on every refresh
_prev_oi = {}

# ── instrument cache ──────────────────────────────────────────
_instrument_map = {}

# ── guard: start background threads only once under Gunicorn ──
_threads_started = False
_threads_lock    = threading.Lock()


# ══════════════════════════════════════════════════════════════
#  INSTRUMENT LOOKUP
# ══════════════════════════════════════════════════════════════

def load_nifty_instruments():
    global _instrument_map
    instruments = kite.instruments("NFO")
    today  = date.today()
    imap   = {}
    expset = set()

    for inst in instruments:
        if inst["name"] != "NIFTY":
            continue
        if inst["instrument_type"] not in ("CE", "PE"):
            continue
        exp = inst["expiry"]
        if exp < today:
            continue
        key        = (int(inst["strike"]), inst["instrument_type"], exp)
        imap[key]  = f"NFO:{inst['tradingsymbol']}"
        expset.add(exp)

    _instrument_map = imap
    return sorted(expset)


def get_nearest_expiry():
    expiries = load_nifty_instruments()
    if not expiries:
        raise RuntimeError("No NIFTY NFO instruments found")
    return expiries[0]


def zerodha_expiry_code(expiry):
    import calendar
    MONTH_CODE = {1:"1",2:"2",3:"3",4:"4",5:"5",
                  6:"6",7:"7",8:"8",9:"9",
                  10:"O",11:"N",12:"D"}
    yr, mo, dy  = expiry.year, expiry.month, expiry.day
    last_day    = calendar.monthrange(yr, mo)[1]
    is_monthly  = True
    for d in range(dy + 1, last_day + 1):
        if date(yr, mo, d).weekday() == 3:
            is_monthly = False
            break
    yy = str(yr)[-2:]
    if is_monthly:
        return f"{yy}{expiry.strftime('%b').upper()}"
    return f"{yy}{MONTH_CODE[mo]}{dy:02d}"


def opt_sym(strike, kind, expiry):
    key = (int(strike), kind, expiry)
    if key in _instrument_map:
        return _instrument_map[key]
    return f"NFO:NIFTY{zerodha_expiry_code(expiry)}{int(strike)}{kind}"


def get_spot():
    return list(kite.ltp(["NSE:NIFTY 50"]).values())[0]["last_price"]


def round_atm(price):
    return round(price / STRIKE_GAP) * STRIKE_GAP


# ══════════════════════════════════════════════════════════════
#  OI CHANGE HELPER  — snapshot-based, updates every 3 min
# ══════════════════════════════════════════════════════════════

def oi_change(sym, current_oi):
    """
    Compare current_oi against the value stored from the previous
    3-min cycle.  Returns (diff, pct) or (None, None) on first run.
      diff = current_oi - prev_oi          (integer lots)
      pct  = diff / prev_oi * 100          (float, 2 dp)
    Both values update together with the OI refresh — never stale.
    """
    prev = _prev_oi.get(sym)
    if prev is None:
        return None, None       # first snapshot — nothing to compare
    diff = current_oi - prev
    pct  = round((diff / prev) * 100, 2) if prev else 0.0
    return diff, pct


# ══════════════════════════════════════════════════════════════
#  OI FETCH  (called every 3 min by oi_loop)
# ══════════════════════════════════════════════════════════════

def fetch_oi():
    global oi_data, last_oi_time, error_msg, ltp_symbols, _prev_oi

    try:
        expiry = get_nearest_expiry()
        spot   = get_spot()
        atm    = round_atm(spot)

        rows        = []
        opt_symbols = []

        for i in range(1, OTM_DEPTH + 1):
            ce_s = atm + i * STRIKE_GAP
            pe_s = atm - i * STRIKE_GAP
            ce_k = opt_sym(ce_s, "CE", expiry)
            pe_k = opt_sym(pe_s, "PE", expiry)
            rows.append({
                "rank"     : i,
                "ce_strike": ce_s,
                "pe_strike": pe_s,
                "ce_sym"   : ce_k,
                "pe_sym"   : pe_k,
            })
            opt_symbols += [ce_k, pe_k]

        exp_code = zerodha_expiry_code(expiry)
        in_map   = (atm + STRIKE_GAP, "CE", expiry) in _instrument_map
        src      = "instrument-map ✓" if in_map else "fallback-builder"
        print(f"\n  [OI] Expiry={expiry}  Code={exp_code}  ATM={atm}  Spot={spot:.2f}  [{src}]")
        for r in rows:
            print(f"       CE: {r['ce_sym']}   |   PE: {r['pe_sym']}")

        quotes = kite.quote(opt_symbols)

        # ── snapshot accumulator for this cycle ───────────────
        new_snapshot = {}

        total_ce = total_pe = 0
        result_rows = []

        for r in rows:
            ceq = quotes.get(r["ce_sym"], {})
            peq = quotes.get(r["pe_sym"], {})

            def g(q, k): return q.get(k) or 0

            ce_oi  = g(ceq, "oi");          pe_oi  = g(peq, "oi")
            ce_tot = g(ceq, "oi_day_high"); pe_tot = g(peq, "oi_day_high")
            ce_ltp = g(ceq, "last_price");  pe_ltp = g(peq, "last_price")

            # ── OI Δ: compare to previous 3-min snapshot ──────
            ce_oi_diff, ce_oi_pct = oi_change(r["ce_sym"], ce_oi)
            pe_oi_diff, pe_oi_pct = oi_change(r["pe_sym"], pe_oi)

            # record current OI → becomes "prev" next cycle
            new_snapshot[r["ce_sym"]] = ce_oi
            new_snapshot[r["pe_sym"]] = pe_oi

            total_ce += ce_oi
            total_pe += pe_oi

            result_rows.append({
                "rank"       : r["rank"],
                "ce_strike"  : r["ce_strike"],
                "pe_strike"  : r["pe_strike"],
                "ce_sym"     : r["ce_sym"],
                "pe_sym"     : r["pe_sym"],
                "ce_ltp"     : round(ce_ltp, 2),
                "pe_ltp"     : round(pe_ltp, 2),
                "ce_oi"      : ce_oi,
                "ce_oi_tot"  : ce_tot,
                "ce_oi_diff" : ce_oi_diff,   # int  | None on first cycle
                "ce_oi_pct"  : ce_oi_pct,    # float| None on first cycle
                "pe_oi"      : pe_oi,
                "pe_oi_tot"  : pe_tot,
                "pe_oi_diff" : pe_oi_diff,
                "pe_oi_pct"  : pe_oi_pct,
            })

        # advance snapshot (current → previous for next run)
        _prev_oi = new_snapshot

        pcr = round(total_pe / total_ce, 4) if total_ce else 0

        oi_data = {
            "spot"    : round(spot, 2),
            "atm"     : atm,
            "expiry"  : expiry.strftime("%d %b %Y"),
            "rows"    : result_rows,
            "total_ce": total_ce,
            "total_pe": total_pe,
            "pcr"     : pcr,
        }
        last_oi_time = datetime.now().strftime("%H:%M:%S")
        error_msg    = None
        ltp_symbols  = ["NSE:NIFTY 50"] + opt_symbols

    except Exception as e:
        import traceback
        error_msg = str(e)
        traceback.print_exc()


def oi_loop():
    while True:
        fetch_oi()
        time.sleep(OI_INTERVAL)


# ══════════════════════════════════════════════════════════════
#  LTP FETCH  (every 1 sec — independent of OI)
# ══════════════════════════════════════════════════════════════

def fetch_ltp():
    global ltp_data
    if not ltp_symbols:
        return
    try:
        raw      = kite.ltp(ltp_symbols)
        ltp_data = {sym: round(v.get("last_price") or 0, 2)
                    for sym, v in raw.items()}
    except Exception:
        pass


def ltp_loop():
    while True:
        fetch_ltp()
        time.sleep(LTP_INTERVAL)


# ══════════════════════════════════════════════════════════════
#  BACKGROUND THREAD STARTER  (Gunicorn-safe)
# ══════════════════════════════════════════════════════════════

def start_background_threads():
    global _threads_started
    with _threads_lock:
        if _threads_started:
            return
        _threads_started = True

    print("  → Fetching initial OI …")
    fetch_oi()   # blocking — so data is ready before first request

    threading.Thread(target=oi_loop,  daemon=True, name="OI-Thread").start()
    threading.Thread(target=ltp_loop, daemon=True, name="LTP-Thread").start()
    print("  ✓  Background threads running")


@app.before_request
def on_first_request():
    if not _threads_started:
        start_background_threads()


# ══════════════════════════════════════════════════════════════
#  FLASK ROUTES
# ══════════════════════════════════════════════════════════════

@app.route("/api/oi")
def api_oi():
    return jsonify({
        "data"      : oi_data,
        "updated_at": last_oi_time,
        "error"     : error_msg,
    })


@app.route("/api/ltp")
def api_ltp():
    return jsonify(ltp_data)


# ══════════════════════════════════════════════════════════════
#  HTML TEMPLATE
# ══════════════════════════════════════════════════════════════

HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>NIFTY OI Dashboard</title>
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@300;400;500;600;700&family=Sora:wght@400;600;700;800&display=swap" rel="stylesheet"/>
<style>
:root{
  --bg    :#05080f;
  --s1    :#090e1a;
  --s2    :#0c1220;
  --brd   :#162035;
  --ce    :#00d4a0;
  --pe    :#ff3f6c;
  --gold  :#fbbf24;
  --text  :#dce8f8;
  --muted :#4e6180;
  --mono  :'IBM Plex Mono',monospace;
  --sans  :'Sora',sans-serif;
  --r     :8px;
}
*,*::before,*::after{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--text);font-family:var(--sans);min-height:100vh;overflow-x:hidden}
body::after{content:'';position:fixed;inset:0;
  background:repeating-linear-gradient(0deg,transparent,transparent 2px,rgba(0,0,0,.035) 2px,rgba(0,0,0,.035) 4px);
  pointer-events:none;z-index:999}
.wrap{max-width:1680px;margin:0 auto;padding:20px 22px}

/* topbar */
.topbar{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;
  gap:14px;margin-bottom:20px;padding-bottom:16px;border-bottom:1px solid var(--brd)}
.brand{display:flex;align-items:center;gap:12px}
.brand-ico{width:40px;height:40px;background:linear-gradient(135deg,#0a1a30,#132a4a);
  border:1px solid #1e3a5f;border-radius:10px;display:grid;place-items:center}
.brand-ico svg{width:20px;height:20px}
.brand-name{font-size:1.25rem;font-weight:800;letter-spacing:-.5px}
.brand-name em{font-style:normal;color:var(--ce)}
.chips{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.chip{font-family:var(--mono);font-size:.66rem;padding:4px 11px;border-radius:50px;
  border:1px solid var(--brd);background:var(--s1);color:var(--muted);
  display:flex;align-items:center;gap:6px}
.chip b{color:var(--text)}
.dot{width:6px;height:6px;border-radius:50%;flex-shrink:0}
.dot-l{background:var(--ce);box-shadow:0 0 7px var(--ce);animation:blink 1.4s ease infinite}
.dot-o{background:var(--gold)}
.dot-e{background:#6d7eff}
@keyframes blink{0%,100%{opacity:1}50%{opacity:.2}}

/* ring */
.ring-wrap{display:flex;align-items:center;gap:8px}
.ring{position:relative;width:40px;height:40px;flex-shrink:0}
.ring svg{transform:rotate(-90deg)}
.rg{fill:none;stroke:var(--brd);stroke-width:3.5}
.rf{fill:none;stroke:var(--ce);stroke-width:3.5;stroke-linecap:round;
  stroke-dasharray:100.5;stroke-dashoffset:0;transition:stroke-dashoffset 1s linear}
.rlbl{position:absolute;inset:0;display:grid;place-items:center;
  font-family:var(--mono);font-size:.58rem;font-weight:700;color:var(--ce)}
.ring-txt{font-size:.65rem;color:var(--muted);font-family:var(--mono)}

/* cards */
.cards{display:grid;grid-template-columns:repeat(6,1fr);gap:11px;margin-bottom:18px}
@media(max-width:1100px){.cards{grid-template-columns:repeat(3,1fr)}}
@media(max-width:600px) {.cards{grid-template-columns:repeat(2,1fr)}}
.card{background:var(--s1);border:1px solid var(--brd);border-radius:var(--r);
  padding:14px 15px;position:relative;overflow:hidden}
.card::before{content:'';position:absolute;top:0;left:0;right:0;height:2px;
  border-radius:var(--r) var(--r) 0 0;opacity:.8}
.c-spot::before,.c-atm::before{background:var(--gold)}
.c-ce::before{background:var(--ce)}.c-pe::before{background:var(--pe)}
.c-pcr::before{background:linear-gradient(90deg,var(--ce),var(--pe))}.c-exp::before{background:#6d7eff}
.card-lbl{font-size:.62rem;text-transform:uppercase;letter-spacing:.12em;color:var(--muted);
  margin-bottom:5px;display:flex;align-items:center;gap:6px}
.card-val{font-family:var(--mono);font-weight:700;font-size:1.25rem;line-height:1.1}
.v-spot,.v-atm{color:var(--gold)}.v-ce{color:var(--ce)}.v-pe{color:var(--pe)}
.v-pcr{color:var(--gold)}.v-exp{color:#aab4ff;font-size:.92rem}
.card-sub{font-size:.6rem;color:var(--muted);margin-top:5px;font-family:var(--mono)}
.live-tag{font-size:.54rem;background:rgba(0,212,160,.1);border:1px solid rgba(0,212,160,.3);
  color:var(--ce);padding:1px 6px;border-radius:50px;font-family:var(--mono)}

/* flash */
.flash-u{animation:fU .45s ease}
.flash-d{animation:fD .45s ease}
@keyframes fU{0%{background:rgba(0,212,160,.2)}100%{background:transparent}}
@keyframes fD{0%{background:rgba(255,63,108,.2)}100%{background:transparent}}

/* PCR */
.pcr-wrap{background:var(--s1);border:1px solid var(--brd);border-radius:var(--r);
  padding:15px 18px;margin-bottom:18px}
.pcr-top{display:flex;justify-content:space-between;align-items:center;margin-bottom:10px}
.pcr-ttl{font-size:.7rem;text-transform:uppercase;letter-spacing:.1em;color:var(--muted)}
.pcr-num{font-family:var(--mono);font-size:1.5rem;font-weight:700}
.pcr-track{height:7px;background:var(--s2);border-radius:50px;overflow:hidden;border:1px solid var(--brd)}
.pcr-fill{height:100%;border-radius:50px;transition:width .6s cubic-bezier(.4,0,.2,1)}
.pcr-axis{display:flex;justify-content:space-between;margin-top:5px;
  font-size:.58rem;color:var(--muted);font-family:var(--mono)}
.pcr-sent{font-size:.76rem;font-weight:600;margin-top:8px;letter-spacing:.04em}

/* table card */
.tbl-card{background:var(--s1);border:1px solid var(--brd);border-radius:var(--r);
  overflow:hidden;margin-bottom:18px}
.tbl-hd{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;
  gap:8px;padding:11px 16px;border-bottom:1px solid var(--brd);background:var(--s2)}
.tbl-title{font-size:.8rem;font-weight:700;letter-spacing:.04em}
.tbl-legend{display:flex;gap:14px;font-size:.64rem;font-family:var(--mono);flex-wrap:wrap}

table{width:100%;border-collapse:collapse}
thead tr th{padding:9px 11px;font-size:.62rem;text-transform:uppercase;letter-spacing:.1em;
  font-family:var(--mono);font-weight:500;background:var(--s2);
  border-bottom:1px solid var(--brd);white-space:nowrap}

/* group headers */
.grp-ce{background:rgba(0,212,160,.05)!important;color:var(--ce)!important;
  text-align:center;border-bottom:1px solid rgba(0,212,160,.2)!important}
.grp-pe{background:rgba(255,63,108,.05)!important;color:var(--pe)!important;
  text-align:center;border-bottom:1px solid rgba(255,63,108,.2)!important}
.grp-mid{background:rgba(251,191,36,.04)!important;color:var(--gold)!important;
  text-align:center;border-left:1px solid var(--brd);border-right:1px solid var(--brd)}

/* sub-headers */
.sub-hd th{padding:6px 11px;font-size:.6rem;text-transform:uppercase;letter-spacing:.08em;
  font-family:var(--mono);font-weight:500;color:var(--muted);
  background:var(--s2);border-bottom:1px solid var(--brd)}
.sh-ce {text-align:right; border-top:2px solid rgba(0,212,160,.3)}
.sh-pe {text-align:left;  border-top:2px solid rgba(255,63,108,.3)}
.sh-mid{text-align:center;border-left:1px solid var(--brd);border-right:1px solid var(--brd);
  border-top:2px solid rgba(251,191,36,.3);color:var(--gold)!important}

/* body */
tbody tr{border-bottom:1px solid rgba(22,32,53,.9);transition:background .15s}
tbody tr:last-child{border-bottom:none}
tbody tr:hover{background:rgba(255,255,255,.018)}
tbody td{padding:9px 11px;font-family:var(--mono);font-size:.8rem;white-space:nowrap;vertical-align:middle}
.td-ce{text-align:right}
.td-pe{text-align:left}
.td-mid{text-align:center;background:rgba(251,191,36,.03);
  border-left:1px solid var(--brd);border-right:1px solid var(--brd);
  font-weight:700;color:var(--gold);font-size:.88rem}

/* OI bar */
.oi-cell{position:relative;min-width:108px}
.oi-bar{position:absolute;top:0;bottom:0;opacity:.13;border-radius:3px;
  pointer-events:none;transition:width .5s ease}
.oi-bar-ce{right:0;background:var(--ce)}
.oi-bar-pe{left:0;background:var(--pe)}
.oi-num{position:relative;z-index:1}

/* LTP */
.ltp-val{font-weight:600}
.ltp-ce{color:var(--ce)}.ltp-pe{color:var(--pe)}

/* OI diff */
.diff-p{color:#1fd6a0;font-weight:600;font-size:.76rem}
.diff-n{color:#ff5c7a;font-weight:600;font-size:.76rem}
.diff-z{color:var(--muted);font-size:.76rem}

/* OI % pill */
.pill{display:inline-block;font-size:.6rem;font-weight:700;
  padding:2px 7px;border-radius:50px;font-family:var(--mono);white-space:nowrap}
.pill-p  {background:rgba(31,214,160,.12); color:#1fd6a0;border:1px solid rgba(31,214,160,.28)}
.pill-n  {background:rgba(255,92,122,.12); color:#ff5c7a;border:1px solid rgba(255,92,122,.28)}
.pill-z  {background:rgba(78,97,128,.12);  color:var(--muted);border:1px solid rgba(78,97,128,.28)}
.pill-new{background:rgba(107,124,255,.12);color:#8b9eff;border:1px solid rgba(107,124,255,.28)}

/* rank tag */
.rank-tag{font-size:.58rem;color:var(--muted);display:block;font-weight:400}

/* footer row */
tfoot td{padding:10px 11px;font-family:var(--mono);font-size:.8rem;font-weight:700;
  background:var(--s2);border-top:1px solid var(--brd)}
.tot-ce{color:var(--ce);text-align:right}
.tot-pe{color:var(--pe);text-align:left}
.tot-mid{text-align:center;font-size:.62rem;text-transform:uppercase;
  letter-spacing:.08em;color:var(--muted);
  border-left:1px solid var(--brd);border-right:1px solid var(--brd)}

.err{background:#180508;border:1px solid #5a1020;border-radius:var(--r);
  padding:11px 16px;color:#ff7a8a;font-family:var(--mono);font-size:.76rem;
  margin-bottom:14px;display:none}

footer{text-align:center;padding:14px 0 6px;color:var(--muted);
  font-size:.62rem;font-family:var(--mono);border-top:1px solid var(--brd);margin-top:4px}

.fade{animation:fi .35s ease}
@keyframes fi{from{opacity:0;transform:translateY(5px)}to{opacity:1;transform:none}}
</style>
</head>
<body>
<div class="wrap">

<!-- TOP BAR -->
<div class="topbar">
  <div class="brand">
    <div class="brand-ico">
      <svg viewBox="0 0 24 24" fill="none" stroke="#6bacd6" stroke-width="1.8"
           stroke-linecap="round" stroke-linejoin="round">
        <polyline points="22 7 13.5 15.5 8.5 10.5 2 17"/>
        <polyline points="16 7 22 7 22 13"/>
      </svg>
    </div>
    <div class="brand-name">NIFTY <em>OI</em> Dashboard</div>
  </div>
  <div class="chips">
    <div class="chip"><span class="dot dot-l"></span>LTP Live&nbsp;&middot;&nbsp;1s</div>
    <div class="chip"><span class="dot dot-o"></span>OI&nbsp;&middot;&nbsp;3 min</div>
    <div class="chip"><span class="dot dot-e"></span>Expiry:&nbsp;<b id="chip-exp">—</b></div>
    <div class="chip">OI at&nbsp;<b id="chip-time">—</b></div>
    <div class="ring-wrap">
      <div class="ring">
        <svg viewBox="0 0 36 36" width="40" height="40">
          <circle class="rg" cx="18" cy="18" r="16"/>
          <circle class="rf" cx="18" cy="18" r="16" id="ring-fg"/>
        </svg>
        <div class="rlbl" id="ring-lbl">—</div>
      </div>
      <div class="ring-txt">OI<br>refresh</div>
    </div>
  </div>
</div>

<!-- ERROR -->
<div class="err" id="err-box"></div>

<!-- CARDS -->
<div class="cards fade">
  <div class="card c-spot">
    <div class="card-lbl">NIFTY Spot <span class="live-tag">LIVE</span></div>
    <div class="card-val v-spot" id="cv-spot">—</div>
    <div class="card-sub" id="cv-spot-t">—</div>
  </div>
  <div class="card c-atm">
    <div class="card-lbl">ATM Strike</div>
    <div class="card-val v-atm" id="cv-atm">—</div>
    <div class="card-sub">Rounded to 50</div>
  </div>
  <div class="card c-ce">
    <div class="card-lbl">Total CE OI</div>
    <div class="card-val v-ce" id="cv-tce">—</div>
    <div class="card-sub">5 strikes · ATM+1…+5</div>
  </div>
  <div class="card c-pe">
    <div class="card-lbl">Total PE OI</div>
    <div class="card-val v-pe" id="cv-tpe">—</div>
    <div class="card-sub">5 strikes · ATM-1…-5</div>
  </div>
  <div class="card c-pcr">
    <div class="card-lbl">PCR Ratio</div>
    <div class="card-val v-pcr" id="cv-pcr">—</div>
    <div class="card-sub" id="cv-pcr-s">—</div>
  </div>
  <div class="card c-exp">
    <div class="card-lbl">Expiry</div>
    <div class="card-val v-exp" id="cv-exp">—</div>
    <div class="card-sub">Weekly / Monthly</div>
  </div>
</div>

<!-- PCR BAR -->
<div class="pcr-wrap fade">
  <div class="pcr-top">
    <div class="pcr-ttl">Put / Call Ratio (PCR) — 5 OTM Strikes</div>
    <div class="pcr-num" id="pcr-big">—</div>
  </div>
  <div class="pcr-track"><div class="pcr-fill" id="pcr-fill" style="width:50%"></div></div>
  <div class="pcr-axis">
    <span>Bearish &lt; 0.7</span><span>Neutral 0.7–1.2</span><span>Bullish &gt; 1.2</span>
  </div>
  <div class="pcr-sent" id="pcr-sent">—</div>
</div>

<!-- OI TABLE -->
<div class="tbl-card fade">
  <div class="tbl-hd">
    <div class="tbl-title">Open Interest — 5 OTM Strikes · Live LTP · OI Δ per 3-min snapshot</div>
    <div class="tbl-legend">
      <span style="color:var(--ce)">■ CE (ATM+1…+5)</span>
      <span style="color:var(--pe)">■ PE (ATM-1…-5)</span>
      <span style="color:#8b9eff">■ NEW = first snapshot</span>
      <span style="color:var(--muted)">OI Δ refreshes every 3 min</span>
    </div>
  </div>
  <div style="overflow-x:auto">
  <table>
    <thead>
      <!-- group row -->
      <tr>
        <th class="grp-ce" colspan="5">CALL (CE) — OTM Strikes</th>
        <th class="grp-mid">STRIKE</th>
        <th class="grp-pe" colspan="5">PUT (PE) — OTM Strikes</th>
      </tr>
      <!-- sub-header row — 11 columns total -->
      <tr class="sub-hd">
        <th class="sh-ce">OI Day High</th>
        <th class="sh-ce">OI (Lots)</th>
        <th class="sh-ce">OI Δ Lots</th>
        <th class="sh-ce">OI Δ %</th>
        <th class="sh-ce">LTP <span class="live-tag">LIVE</span></th>
        <th class="sh-mid">CE Strike &nbsp;|&nbsp; PE Strike</th>
        <th class="sh-pe">LTP <span class="live-tag">LIVE</span></th>
        <th class="sh-pe">OI Δ %</th>
        <th class="sh-pe">OI Δ Lots</th>
        <th class="sh-pe">OI (Lots)</th>
        <th class="sh-pe">OI Day High</th>
      </tr>
    </thead>
    <tbody id="oi-tbody"></tbody>
    <tfoot>
      <tr>
        <td class="tot-ce" colspan="2" id="foot-tce">—</td>
        <td colspan="3"></td>
        <td class="tot-mid">TOTAL OI</td>
        <td colspan="3"></td>
        <td class="tot-pe" colspan="2" id="foot-tpe">—</td>
      </tr>
    </tfoot>
  </table>
  </div>
</div>

<footer>
  NIFTY OI Dashboard &nbsp;·&nbsp; Kite Connect API &nbsp;·&nbsp;
  OI + OI Δ every 3 min &nbsp;·&nbsp; LTP every 1 sec &nbsp;·&nbsp;
  OI Δ = current OI − prev 3-min snapshot &nbsp;·&nbsp; NSE / NFO
</footer>
</div>

<script>
const OI_INT  = {{ oi_interval }};
const LTP_INT = {{ ltp_interval }};
let oiCountdown = OI_INT;
let cachedRows  = [];
let prevLTP     = {};

/* ── formatters ── */
const fmtN = n => n == null ? '—' : Number(n).toLocaleString('en-IN');

const fmtK = n => {
  if(n == null || n === '') return '—';
  n = Number(n);
  const abs = Math.abs(n), sg = n < 0 ? '-' : '';
  if(abs >= 1e7)  return sg + (abs/1e7).toFixed(2) + ' Cr';
  if(abs >= 1e5)  return sg + (abs/1e5).toFixed(2) + ' L';
  if(abs >= 1000) return sg + abs.toLocaleString('en-IN');
  return String(n);
};

const fmtKsign = n => {
  if(n == null) return null;
  return (n >= 0 ? '+' : '') + fmtK(n) + (n > 0 ? ' ▲' : n < 0 ? ' ▼' : '');
};

const fmtP = n => n == null ? '—' : Number(n).toFixed(2);

/* ── OI Δ diff cell ── */
const diffCls  = v => v > 0 ? 'diff-p' : v < 0 ? 'diff-n' : 'diff-z';
const pillCls  = v => v > 0 ? 'pill-p' : v < 0 ? 'pill-n' : 'pill-z';
const pctStr   = v => (v >= 0 ? '+' : '') + Number(v).toFixed(2) + '%';

function diffCell(diff, side) {
  if(diff === null || diff === undefined)
    return `<span class="pill pill-new"${side==='ce'?' style="float:right"':''}>NEW</span>`;
  return `<span class="${diffCls(diff)}">${fmtKsign(diff)}</span>`;
}

function pctCell(pct) {
  if(pct === null || pct === undefined) return '';
  return `<span class="pill ${pillCls(pct)}">${pctStr(pct)}</span>`;
}

/* ── PCR ── */
function pcrInfo(p) {
  const pct = Math.min(100, Math.max(0, (p/2)*100));
  if(!p)     return ['—', '#fbbf24', 50];
  if(p<0.7)  return ['📉 Bearish — Heavy Call Writing', '#ff3f6c', pct];
  if(p<=1.2) return ['⚖️  Neutral — Market Balanced',   '#fbbf24', pct];
  return            ['📈 Bullish — Heavy Put Writing',   '#00d4a0', pct];
}

/* ── ring ── */
setInterval(() => {
  oiCountdown = Math.max(0, oiCountdown - 1);
  const CIRC = 2 * Math.PI * 16;
  document.getElementById('ring-fg').style.strokeDashoffset = CIRC * (1 - oiCountdown / OI_INT);
  document.getElementById('ring-lbl').textContent = oiCountdown + 's';
}, 1000);

/* ── build row  (11 cols)
   CE side:  OI Day High | OI Lots | OI Δ Lots | OI Δ % | LTP
   MID:      CE Strike | PE Strike
   PE side:  LTP | OI Δ % | OI Δ Lots | OI Lots | OI Day High
── */
function buildRow(r, mxCE, mxPE) {
  const bCE = mxCE ? Math.min(100,(r.ce_oi/mxCE)*100) : 0;
  const bPE = mxPE ? Math.min(100,(r.pe_oi/mxPE)*100) : 0;
  return `<tr id="tr${r.rank}">
    <td class="td-ce" style="color:var(--muted);font-size:.75rem">${fmtK(r.ce_oi_tot)}</td>
    <td class="td-ce oi-cell">
      <div class="oi-bar oi-bar-ce" style="width:${bCE}%"></div>
      <span class="oi-num" style="color:var(--ce)">${fmtK(r.ce_oi)}</span>
    </td>
    <td class="td-ce" style="min-width:85px">${diffCell(r.ce_oi_diff,'ce')}</td>
    <td class="td-ce" style="min-width:72px">${pctCell(r.ce_oi_pct)}</td>
    <td class="td-ce" id="cetd${r.rank}">
      <span class="ltp-val ltp-ce" id="celtp${r.rank}">${fmtP(r.ce_ltp)}</span>
    </td>
    <td class="td-mid" style="min-width:168px">
      <span style="color:var(--ce);font-size:.85rem;font-weight:700">${r.ce_strike}</span>
      <span style="color:var(--muted);font-size:.7rem;margin:0 6px">|</span>
      <span style="color:var(--pe);font-size:.85rem;font-weight:700">${r.pe_strike}</span>
      <span class="rank-tag">ATM+${r.rank} &nbsp;|&nbsp; ATM-${r.rank}</span>
    </td>
    <td class="td-pe" id="petd${r.rank}">
      <span class="ltp-val ltp-pe" id="peltp${r.rank}">${fmtP(r.pe_ltp)}</span>
    </td>
    <td class="td-pe" style="min-width:72px">${pctCell(r.pe_oi_pct)}</td>
    <td class="td-pe" style="min-width:85px">${diffCell(r.pe_oi_diff,'pe')}</td>
    <td class="td-pe oi-cell">
      <div class="oi-bar oi-bar-pe" style="width:${bPE}%"></div>
      <span class="oi-num" style="color:var(--pe)">${fmtK(r.pe_oi)}</span>
    </td>
    <td class="td-pe" style="color:var(--muted);font-size:.75rem">${fmtK(r.pe_oi_tot)}</td>
  </tr>`;
}

/* ── flash ── */
function flash(id, nv, pv) {
  const el = document.getElementById(id);
  if(!el || pv === undefined) return;
  el.classList.remove('flash-u','flash-d');
  void el.offsetWidth;
  if(nv > pv)      el.classList.add('flash-u');
  else if(nv < pv) el.classList.add('flash-d');
}

/* ── OI fetch (every 3 min) ── */
async function fetchOI() {
  try {
    const j = await fetch('/api/oi').then(r => r.json());
    if(j.error) {
      const eb = document.getElementById('err-box');
      eb.style.display = 'block'; eb.textContent = '⚠ ' + j.error; return;
    }
    document.getElementById('err-box').style.display = 'none';
    const d = j.data;
    if(!d || !Object.keys(d).length) return;

    document.getElementById('chip-time').textContent = j.updated_at || '—';
    document.getElementById('chip-exp').textContent  = d.expiry     || '—';
    document.getElementById('cv-atm').textContent    = fmtN(d.atm);
    document.getElementById('cv-tce').textContent    = fmtK(d.total_ce);
    document.getElementById('cv-tpe').textContent    = fmtK(d.total_pe);
    document.getElementById('cv-exp').textContent    = d.expiry || '—';
    oiCountdown = OI_INT;

    const pcr = d.pcr || 0;
    const [sent, col, pct] = pcrInfo(pcr);
    ['cv-pcr','pcr-big'].forEach(id => {
      const el = document.getElementById(id);
      el.textContent = pcr.toFixed(4); el.style.color = col;
    });
    document.getElementById('cv-pcr-s').textContent     = sent;
    document.getElementById('pcr-fill').style.width     = pct + '%';
    document.getElementById('pcr-fill').style.background = col;
    document.getElementById('pcr-sent').textContent     = sent;
    document.getElementById('pcr-sent').style.color     = col;

    cachedRows = d.rows || [];
    const mxCE = Math.max(...cachedRows.map(r => r.ce_oi || 0), 1);
    const mxPE = Math.max(...cachedRows.map(r => r.pe_oi || 0), 1);
    document.getElementById('oi-tbody').innerHTML =
      cachedRows.map(r => buildRow(r, mxCE, mxPE)).join('');

    document.getElementById('foot-tce').textContent = 'Total: ' + fmtK(d.total_ce);
    document.getElementById('foot-tpe').textContent = 'Total: ' + fmtK(d.total_pe);
  } catch(e) {
    const eb = document.getElementById('err-box');
    eb.style.display = 'block'; eb.textContent = '⚠ Network: ' + e.message;
  }
}

/* ── LTP fetch (every 1 sec — independent loop) ── */
async function fetchLTP() {
  try {
    const data = await fetch('/api/ltp').then(r => r.json());
    const now  = new Date().toLocaleTimeString('en-IN');

    const sv = data['NSE:NIFTY 50'];
    if(sv !== undefined) {
      const el = document.getElementById('cv-spot'), pv = prevLTP['NSE:NIFTY 50'];
      el.textContent = fmtP(sv);
      if(pv !== undefined) el.style.color = sv>pv?'#00d4a0':sv<pv?'#ff3f6c':'#fbbf24';
      document.getElementById('cv-spot-t').textContent = 'as of ' + now;
      prevLTP['NSE:NIFTY 50'] = sv;
    }

    for(const r of cachedRows) {
      const cev = data[r.ce_sym];
      if(cev !== undefined) {
        const el = document.getElementById('celtp'+r.rank);
        if(el) { flash('cetd'+r.rank,cev,prevLTP[r.ce_sym]); el.textContent=fmtP(cev); prevLTP[r.ce_sym]=cev; }
      }
      const pev = data[r.pe_sym];
      if(pev !== undefined) {
        const el = document.getElementById('peltp'+r.rank);
        if(el) { flash('petd'+r.rank,pev,prevLTP[r.pe_sym]); el.textContent=fmtP(pev); prevLTP[r.pe_sym]=pev; }
      }
    }
  } catch(e) { /* silent */ }
}

/* ── boot ── */
fetchOI();
setInterval(fetchOI, OI_INT * 1000);
setTimeout(() => { fetchLTP(); setInterval(fetchLTP, LTP_INT * 1000); }, 900);
</script>
</body>
</html>"""


@app.route("/")
def index():
    return render_template_string(HTML, oi_interval=OI_INTERVAL, ltp_interval=LTP_INTERVAL)


# ══════════════════════════════════════════════════════════════
#  ENTRY POINT  (local dev — Render uses Gunicorn via render.yaml)
# ══════════════════════════════════════════════════════════════
if __name__ == "__main__":
    print("=" * 58)
    print("  NIFTY OI Dashboard  —  Render-Ready + OI Δ % Fix")
    print(f"  OI refresh : {OI_INTERVAL}s   LTP refresh : {LTP_INTERVAL}s")
    print(f"  KITE_API_KEY      : {'✓ set' if API_KEY      else '✗ not set'}")
    print(f"  KITE_ACCESS_TOKEN : {'✓ set' if ACCESS_TOKEN else '✗ not set'}")
    print("=" * 58)
    start_background_threads()
    print(f"\n  ▶  http://localhost:{PORT}\n")
    app.run(host="0.0.0.0", port=PORT, debug=False, threaded=True)
