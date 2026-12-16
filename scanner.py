"""TTFM°-style scanner: H4 sweep -> H4 C2 close -> M15 CISD (+ SMT). Runs on GitHub Actions -> Telegram + docs/signals.json"""
import os, json, time, random
from datetime import datetime, timezone
import numpy as np, requests, pandas as pd

SYMBOLS = {"EUR/USD": "OANDA:EURUSD", "GBP/USD": "OANDA:GBPUSD",
           "XAU/USD": "OANDA:XAUUSD", "XAG/USD": "OANDA:XAGUSD"}
PAIR = {"EUR/USD": "GBP/USD", "GBP/USD": "EUR/USD", "XAU/USD": "XAG/USD", "XAG/USD": "XAU/USD"}  # SMT pairs
BITGET = {"XAG/USD": "XAGUSDT"}            # fetched from Bitget (no key needed)
TP_LEVEL = float(os.getenv("TP_LEVEL", "2"))            # TP = projection -2 of the CISD range (TTFM)
LEVELS = [1, 2, 2.5, 4, 4.5]                            # projection levels shown in the message
BE_R = float(os.getenv("BE_R", "1"))                    # SL to entry after this R (0 = off)
MIN_RISK_ATR = float(os.getenv("MIN_RISK_ATR", "1.5"))  # ignore setups with SL tighter than this x M15 ATR
REQUIRE_SMT = os.getenv("REQUIRE_SMT", "0") == "1"
TDO_FILTER = os.getenv("TDO_FILTER", "0") == "1"       # X Model: sell only above / buy only below 00:00 NY open
INFO_MSGS = os.getenv("INFO_MSGS", "1") == "1"
BEAT_H = float(os.getenv("BEAT_HOURS", "4"))
FRESH_MIN = 60                              # newer than this = "live" alert
LOOKBACK_MIN = 480                          # missed CISD signals up to 8h old are still delivered (marked late)
TZ = "America/New_York"                    # H4 candles open 17,21,01,05,09,13 NY (= TradingView FX)
H4_SHIFT, H4, M15 = pd.Timedelta(hours=1), pd.Timedelta(hours=4), pd.Timedelta(minutes=15)
KEY, TOKEN, CHAT = os.getenv("TWELVEDATA_KEY"), os.getenv("TG_TOKEN"), os.getenv("TG_CHAT")
FILE = "docs/signals.json"
SENT = [0]
_repo = os.getenv("GITHUB_REPOSITORY", "")
DASH = os.getenv("DASH_URL") or (f"https://{_repo.split('/')[0]}.github.io/{_repo.split('/')[1]}/" if "/" in _repo else "")
CHEER = ["😊 Signal yo'q, lekin bot uyg'oq va bozorni kuzatib turibdi!",
         "☕ Hozircha tinch. Sen choyingni ich, qolganini bot ko'radi!",
         "🧘 Sabr — trader kuchi. Signal yo'q, lekin hammasi nazoratda!",
         "🛰 Radar ishlayapti, sweep topilsa birinchi bo'lib aytaman!",
         "🎯 Signal yo'q. Yaxshi setup kutamiz, tasodifiy savdo kerak emas!"]

# ---------------------------------------------------------------- data
def _clean(df):
    for c in ("open", "high", "low", "close"):
        df[c] = df[c].astype(float)
    df = df.sort_values("t").set_index("t")[["open", "high", "low", "close"]]
    now = pd.Timestamp.now(TZ).tz_localize(None)
    return df[df.index + M15 <= now]       # closed bars only

def fetch_bitget(sym):
    r = requests.get("https://api.bitget.com/api/v2/mix/market/candles", timeout=30, params=dict(
        symbol=BITGET[sym], granularity="15m", limit=500, productType="usdt-futures")).json()
    if r.get("code") != "00000":
        raise RuntimeError(str(r))
    df = pd.DataFrame([x[:5] for x in r["data"]], columns=["ts", "open", "high", "low", "close"])
    df["t"] = pd.to_datetime(df.ts.astype("int64"), unit="ms", utc=True).dt.tz_convert(TZ).dt.tz_localize(None)
    return _clean(df)

def fetch(sym):
    if sym in BITGET:
        return fetch_bitget(sym)
    r = requests.get("https://api.twelvedata.com/time_series", timeout=30, params=dict(
        symbol=sym, interval="15min", outputsize=500, timezone=TZ, apikey=KEY)).json()
    if "values" not in r:
        raise RuntimeError(r.get("message", str(r)))
    df = pd.DataFrame(r["values"])
    df["t"] = pd.to_datetime(df.datetime)
    return _clean(df)

def h4_key(idx):
    return (idx - H4_SHIFT).floor("4h") + H4_SHIFT

# ---------------------------------------------------------------- TTFM engine
class Htf:
    """One H4 candle with the CISD bookkeeping of Fractal Model° [Pro+]."""
    def __init__(s, key, o):
        s.key, s.o = key, o
        s.h = s.l = s.c = None
        s.bullc = s.bullb = s.bearc = s.bearb = None
        s.bullhit = s.bearhit = False

    def update(s, i, o, h, l, c, bsO, bsB, usO, usB):
        s.c = c
        if s.l is None or l < s.l:                       # new low -> CISD = open of the bearish delivery series
            s.l, s.bullc, s.bullb, s.bullhit = l, bsO, bsB, False
        if s.h is None or h > s.h:                       # new high -> CISD = open of the bullish delivery series
            s.h, s.bearc, s.bearb, s.bearhit = h, usO, usB, False
        if not s.bullhit and s.bullc is not None and c > s.bullc and i > s.bullb:
            s.bullhit = True
        if not s.bearhit and s.bearc is not None and c < s.bearc and i > s.bearb:
            s.bearhit = True

def simulate(sym, df, pdf):
    """Replay all closed M15 bars; return events (sweep / c2 / c2fail / cisd / c3)."""
    n = len(df)
    if n < 80:
        return []
    O, H, L, C = df.open.values, df.high.values, df.low.values, df.close.values
    keys = h4_key(df.index)
    bsO, bsB, usO, usB = [None] * n, [None] * n, [None] * n, [None] * n
    cb = cbb = cu = cub = None
    for i in range(n):                                   # consecutive bearish / bullish runs (Pine globals)
        pb = i > 0 and C[i - 1] < O[i - 1]
        pu = i > 0 and C[i - 1] > O[i - 1]
        if C[i] < O[i] and (not pb or cb is None):
            cb, cbb = O[i], i
        if C[i] > O[i] and (not pu or cu is None):
            cu, cub = O[i], i
        bsO[i], bsB[i], usO[i], usB[i] = cb, cbb, cu, cub
    prev_c = np.roll(C, 1); prev_c[0] = C[0]
    tr = np.maximum(H - L, np.maximum(abs(H - prev_c), abs(L - prev_c)))
    atr = pd.Series(tr).rolling(14, min_periods=1).mean().values
    pkeys = h4_key(pdf.index) if pdf is not None else None

    def smt(side, key, c1key, upto):
        if pdf is None:
            return None
        a, b = pdf[(pkeys == key) & (pdf.index <= upto)], pdf[pkeys == c1key]
        if a.empty or b.empty:
            return None
        return bool(a.low.min() >= b.low.min()) if side == "buy" else bool(a.high.max() <= b.high.max())

    ev = []
    def add(kind, side, j, h4, **k):
        ev.append(dict(kind=kind, sym=sym, side=side, t=str(df.index[j] + M15), h4=str(h4), **k))

    closed, cur, setups, watched = [], None, [], set()

    def close_h4(j):
        """H4 candle `cur` is finished; j = its last M15 bar."""
        nonlocal setups
        closed.append(cur)
        cl = cur
        for s in setups:                                    # advance older setups
            bull = s["side"] == "buy"
            if s["state"] == "C2":
                eq = (cl.h + cl.l) / 2
                exp = cl.c > s["c2hi"] if bull else cl.c < s["c2lo"]
                if s["cisd_done"] and exp:
                    s["state"] = "C3"
                    add("c3", s["side"], j, s["h4"], lvl=eq)
                else:
                    s["state"] = "DONE"                     # CISD window = the one H4 candle after C2
            elif s["state"] == "C3":
                s["state"] = "DONE"
        if len(closed) < 3:
            return
        c1 = closed[-2]
        for side in ("buy", "sell"):
            bull = side == "buy"
            swept = cl.l < c1.l if bull else cl.h > c1.h
            back = cl.c > c1.l if bull else cl.c < c1.h
            if not swept:
                continue
            if not back:                                    # swept but closed beyond C1 -> no C2
                add("c2fail", side, j, cl.key)
                continue
            s = dict(side=side, state="C2", h4=cl.key,
                     c2ext=cl.l if bull else cl.h, c2hi=cl.h, c2lo=cl.l,
                     cisd_lvl=cl.bullc if bull else cl.bearc, cisd_done=False,
                     smt=smt(side, cl.key, c1.key, df.index[j]))
            setups.append(s)
            # CISD already happened inside C2 and price still holds beyond it -> signal at the C2 close
            hit = cl.bullhit if bull else cl.bearhit
            holds = hit and ((C[j] > s["cisd_lvl"]) if bull else (C[j] < s["cisd_lvl"]))
            add("c2", side, j, cl.key, cisd=bool(holds), smt=s["smt"])
            if holds:
                s["cisd_done"] = True
                add("cisd", side, j, cl.key, entry=C[j], sl=s["c2ext"], cisd=s["cisd_lvl"],
                    smt=s["smt"], atr=atr[j])
        setups = setups[-6:]

    for i in range(n):
        if cur is None or keys[i] != cur.key:
            if cur is not None and (not closed or closed[-1] is not cur):
                close_h4(i - 1)                             # fallback when the last M15 bar is missing
            cur = Htf(keys[i], O[i])
        cur.update(i, O[i], H[i], L[i], C[i], bsO[i], bsB[i], usO[i], usB[i])

        for s in setups:                                    # M15 ticks after C2 closed
            bull = s["side"] == "buy"
            if s["state"] == "C2":
                if (L[i] < s["c2ext"]) if bull else (H[i] > s["c2ext"]):
                    s["state"] = "FAILED"
                elif not s["cisd_done"] and s["cisd_lvl"] is not None and ((C[i] > s["cisd_lvl"]) if bull else (C[i] < s["cisd_lvl"])):
                    s["cisd_done"] = True
                    add("cisd", s["side"], i, s["h4"], entry=C[i], sl=s["c2ext"], cisd=s["cisd_lvl"],
                        smt=s["smt"], atr=atr[i])

        if len(closed) >= 2:                                # C2 forming: sweep notice only, no signal
            pv = closed[-1]
            for side in ("buy", "sell"):
                bull = side == "buy"
                swept = cur.l < pv.l if bull else cur.h > pv.h
                inside = C[i] > pv.l if bull else C[i] < pv.h
                if swept and inside and (side, cur.key) not in watched:
                    watched.add((side, cur.key))
                    add("sweep", side, i, cur.key, lvl=pv.l if bull else pv.h,
                        smt=smt(side, cur.key, pv.key, df.index[i]))

        if h4_key(df.index[i:i + 1] + M15)[0] != cur.key:   # last M15 bar of this H4 -> close it now
            close_h4(i)
    return ev

# ---------------------------------------------------------------- tracking
def monitor(df, s):
    e, risk = s["entry"], abs(s["entry"] - s["sl"])
    sell = s["side"] == "sell"
    for t, r in df[df.index > pd.Timestamp(s["checked"]) - M15 / 2].iterrows():
        if t < pd.Timestamp(s["t"]):
            continue
        sl_hit = r.high >= s["sl_cur"] if sell else r.low <= s["sl_cur"]
        tp_hit = r.low <= s["tp"] if sell else r.high >= s["tp"]
        reach = BE_R > 0 and (r.low <= e - BE_R * risk if sell else r.high >= e + BE_R * risk)
        end = None
        if sl_hit:
            end = "be" if s["sl_cur"] == e else "sl"
        elif tp_hit:
            end = "tp"
        elif reach:
            s["sl_cur"] = e
        s["checked"] = str(t + M15)
        if end:
            s["status"], s["closed"] = end, str(t + M15)
            return True
    return False

# ---------------------------------------------------------------- telegram
def tg(text, sym=None, count=True, silent=False):
    if count:
        SENT[0] += 1
    if not (TOKEN and CHAT):
        print(text); return
    body = dict(chat_id=CHAT, text=text, parse_mode="HTML", disable_notification=silent)
    btns = []
    if sym:
        btns.append({"text": "TradingView", "url": "https://www.tradingview.com/chart/?symbol=" + SYMBOLS[sym]})
    if DASH:
        btns.append({"text": "📊 Dashboard", "web_app": {"url": DASH}})
    if btns:
        body["reply_markup"] = {"inline_keyboard": [btns]}
    requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage", timeout=20, json=body)

def fmt(sym, x):
    return f"{x:.{2 if sym == 'XAU/USD' else 3 if sym == 'XAG/USD' else 5}f}"

LINE = "━━━━━━━━━━━━"

def hd(icon, title, sym, side):
    dot = "🟢" if side == "buy" else "🔴"
    return f"{icon} <b>{title}</b>\n{dot} <b>{side.upper()} · {sym}</b>"

def htag(sym, kind):
    return f"#{kind} #{sym.replace('/', '')}"

def tk(ts):  # NY time string -> Tashkent HH:MM (bugun bo'lmasa dd.mm HH:MM)
    t = pd.Timestamp(ts).tz_localize(TZ, ambiguous=True, nonexistent="shift_forward").tz_convert("Asia/Tashkent")
    today = pd.Timestamp.now("Asia/Tashkent").date()
    return t.strftime("%H:%M") if t.date() == today else t.strftime("%d.%m %H:%M")

def smt_txt(sym, v):
    return "—" if v is None else (f"✅ ({PAIR[sym]})" if v else "❌")

def tdo_txt(v):
    return "—" if v is None else ("✅" if v else "❌")

def tdo_open(df, t):  # 00:00 New York open of the day the event bar belongs to (None if bar missing)
    d = (pd.Timestamp(t) - M15).normalize()
    return float(df.open.loc[d]) if d in df.index else None

def age_min(ts):
    return (pd.Timestamp.now(TZ).tz_localize(None) - pd.Timestamp(ts)).total_seconds() / 60

def make_signal(e, tdo=None):
    bull = e["side"] == "buy"
    entry, sl, cisd = e["entry"], e["sl"], e["cisd"]
    risk = entry - sl if bull else sl - entry
    rng = abs(cisd - sl)
    if risk <= 0 or rng <= 0 or risk < MIN_RISK_ATR * e["atr"]:
        return None
    tp = cisd + TP_LEVEL * rng if bull else cisd - TP_LEVEL * rng
    if (tp - entry if bull else entry - tp) <= 0:
        return None
    tdo_ok = None if tdo is None else (sl < tdo if bull else sl > tdo)
    return dict(id=f"{e['sym']}|{e['side']}|{e['h4']}|{e['t']}", sym=e["sym"], side=e["side"], mode="cisd",
                tdo_ok=tdo_ok, entry=entry, sl=sl, sl_cur=sl, tp=tp, rng=rng, cisd=cisd, smt=e["smt"],
                t=e["t"], h4=e["h4"], status="active", checked=e["t"])

def reset():
    """Clear signals and pending sweeps. `seen` stays, so old alerts are not sent again."""
    st = json.load(open(FILE))
    st.update(signals=[], pending=[], updated=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))
    json.dump(st, open(FILE, "w"), indent=1)
    tg("🗑 Signal tarixi tozalandi. Bot noldan boshladi.", count=False)

def main():
    now = datetime.now(timezone.utc)
    if os.getenv("RESET") == "true":
        reset(); return
    if now.weekday() == 5 or (now.weekday() == 6 and now.hour < 21) or (now.weekday() == 4 and now.hour >= 22):
        print("market closed"); return
    st = json.load(open(FILE))
    if st.get("v") != 2:                                  # new schema -> start clean
        st = dict(v=2, signals=[], pending=[], seen=[], last_beat=st.get("last_beat", ""), updated="")
    sigs = {s["id"]: s for s in st["signals"] if s.get("mode") != "early"}   # drop old early-CISD signals
    pend = {p["id"]: p for p in st["pending"]}
    seen = list(st.get("seen", []))
    dfs, errs, last_err = {}, [], st.get("last_err", "")
    for sym in SYMBOLS:
        try:
            dfs[sym] = fetch(sym)
        except Exception as ex:
            print(sym, "ERR", ex)
            errs.append(f"{sym}: {str(ex)[:150]}")
        time.sleep(1)
    if errs and (not last_err or (now - datetime.fromisoformat(last_err)).total_seconds() > 7200):
        tg("⚠️ Ma'lumot olishda xato:\n" + "\n".join(errs), count=False)
        last_err = now.isoformat()
    for sym, df in dfs.items():
        for s in [s for s in sigs.values() if s["sym"] == sym and s["status"] == "active"]:
            if monitor(df, s):
                icon = {"tp": "✅ TP", "sl": "❌ SL", "be": "➖ BE"}[s["status"]]
                tg(f"{icon} <b>NATIJA</b>\n{'🟢' if s['side'] == 'buy' else '🔴'} <b>{s['side'].upper()} · {sym}</b>\n"
                   f"{LINE}\nEntry {fmt(sym, s['entry'])} · {tk(s['t'])} (Toshkent)\n"
                   f"Yopildi: {tk(s['closed'])}\n{htag(sym, 'natija')}", sym)
        for e in simulate(sym, df, dfs.get(PAIR[sym])):
            age = age_min(e["t"])
            if age > LOOKBACK_MIN or (age > FRESH_MIN and e["kind"] not in ("cisd", "c2", "c2fail")):
                continue
            late = age > FRESH_MIN                      # bot was offline -> catch up
            side, h4, kind = e["side"], e["h4"], e["kind"]
            key = f"{sym}|{side}|{h4}"
            eid = "|".join([kind, key] + ([e["t"]] if kind == "cisd" else []))
            if eid in seen:
                continue
            seen.append(eid)
            if kind == "sweep":
                pend[key] = dict(id=key, sym=sym, side=side, level=e["lvl"], t=e["t"], h4=h4, smt=e["smt"])
                tg(f"{hd('👀', 'SWEEP (H4)', sym, side)}\n{LINE}\nLevel {fmt(sym, e['lvl'])}\n"
                   f"SMT: {smt_txt(sym, e['smt'])}\nH4 yopilishi (C2) kutilmoqda\n🕐 {tk(e['t'])} (Toshkent)\n{htag(sym, 'sweep')}",
                   sym, silent=True)
            elif kind == "cisd":
                pend.pop(key, None)
                if any(x["sym"] == sym and x["side"] == side and x["h4"] == h4 and x["status"] == "active" for x in sigs.values()):
                    continue
                if REQUIRE_SMT and e["smt"] is not True:
                    continue
                sg = make_signal(e, tdo_open(df, e["t"]))
                if not sg or (TDO_FILTER and sg["tdo_ok"] is False):
                    continue
                sigs[sg["id"]] = sg
                if late and monitor(df, sg):            # already finished while offline -> history only
                    continue
                bull = side == "buy"
                proj = " · ".join(f"-{k:g}: {fmt(sym, sg['cisd'] + (k if bull else -k) * sg['rng'])}" for k in LEVELS)
                rr = abs(sg["tp"] - sg["entry"]) / abs(sg["entry"] - sg["sl"])
                tag = "✅ Sweep → C2 → CISD"
                if late:
                    tag += f"\n⏱ {int(age)} daqiqa oldin shakllangan (bot kech ishladi). Hozirgi narx: {fmt(sym, df.close.iloc[-1])}"
                tg(f"{hd('🚨', 'SIGNAL', sym, side)}\n{tag}\nSMT: {smt_txt(sym, sg['smt'])} · TDO: {tdo_txt(sg['tdo_ok'])}\n{LINE}\n"
                   f"Entry <code>{fmt(sym, sg['entry'])}</code>\nSL <code>{fmt(sym, sg['sl'])}</code>\n"
                   f"TP <code>{fmt(sym, sg['tp'])}</code> (RR {rr:.1f})\n{LINE}\n"
                   f"Proyeksiya: {proj}\n🕐 {tk(sg['t'])} (Toshkent)\n{htag(sym, 'signal')}", sym)
            elif kind == "c2fail":
                pend.pop(key, None)                     # no C2 -> nothing to wait for
            elif kind == "c2":
                if INFO_MSGS and not late and not e["cisd"]:   # if CISD is already there, the SIGNAL is enough
                    tg(f"{hd('✅', 'C2 shakllandi', sym, side)}\nM15 CISD kutilmoqda · SMT: {smt_txt(sym, e['smt'])}\n"
                       f"🕐 {tk(e['t'])} (Toshkent)\n{htag(sym, 'c2')}", sym, silent=True)
            elif INFO_MSGS and kind == "c3":
                tg(f"{hd('🎯', 'C3 shakllandi', sym, side)}\nC4 T-Spot (C3 EQ): {fmt(sym, e['lvl'])}\n"
                   f"🕐 {tk(e['t'])} (Toshkent)\n{htag(sym, 'c3')}", sym, silent=True)
    beat = st.get("last_beat", "")
    due = not beat or (now - datetime.fromisoformat(beat)).total_seconds() >= BEAT_H * 3600
    if SENT[0] > 0:
        beat = now.isoformat()
    elif BEAT_H > 0 and due:
        n = sum(1 for x in sigs.values() if x["status"] == "active")
        lb = f"\nOxirgi M15 sham: {tk(next(iter(dfs.values())).index[-1] + M15)} (Toshkent)" if dfs else ""
        tg(random.choice(CHEER) + f"\n\nKuzatilmoqda: {', '.join(SYMBOLS)}\nFaol signallar: {n}{lb}", count=False, silent=True)
        beat = now.isoformat()
    new = dict(v=2, last_beat=beat, last_err=last_err, seen=seen[-600:],
               signals=sorted(sigs.values(), key=lambda x: x["t"])[-200:],
               pending=sorted(pend.values(), key=lambda x: x["t"])[-40:])
    if {k: new[k] for k in new} != {k: st.get(k) for k in new}:
        new["updated"] = now.strftime("%Y-%m-%d %H:%M UTC")
        json.dump(new, open(FILE, "w"), indent=1, default=lambda o: bool(o) if isinstance(o, np.bool_) else float(o))

if __name__ == "__main__":
    main()
