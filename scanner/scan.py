#!/usr/bin/env python3
"""
مسح أسهم الارتكاز بطريقة فيصل.

يسحب الفلووت والأسعار اليومية من Massive (Polygon سابقًا)، يحسب نفس تقييم
الموقع من 100، يكتب docs/data.json، ويرسل تنبيهات تيليغرام للأسهم الجديدة
الجاهزة أو القريبة من الجاهزية.

تشغيل:
  python scanner/scan.py                 مسح كامل
  python scanner/scan.py --check         فحص كل نقطة اتصال مرة واحدة
  python scanner/scan.py --telegram-test رسالة تجربة لتيليغرام

المتغيرات (تأتي من GitHub Secrets):
  MASSIVE_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID (اختياري)
"""
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = os.environ.get("MASSIVE_BASE", "https://api.massive.com")
KEY = os.environ.get("MASSIVE_API_KEY", "").strip()
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

MAX_PRICE = float(os.environ.get("MAX_PRICE", "5"))
MAX_FLOAT_M = float(os.environ.get("MAX_FLOAT_M", "50"))
MIN_AVGVOL_K = float(os.environ.get("MIN_AVGVOL_K", "100"))
MIN_SCORE = float(os.environ.get("MIN_SCORE", "50"))
TOP_N = int(os.environ.get("TOP_N", "150"))
LOOKBACK_CAL_DAYS = int(os.environ.get("LOOKBACK_CAL_DAYS", "125"))
WINDOW_BARS = 90          # أقصى نافذة لإيجاد القاع إذا لا يوجد تقسيم عكسي
MIN_BARS = 40

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_PATH = os.path.join(ROOT, "docs", "data.json")
STATE_PATH = os.path.join(ROOT, "docs", "state.json")

_pace = 0.0  # ثواني بين الطلبات، تُفعَّل تلقائيًا إذا ظهر حد 429 (الخطة المجانية)


def log(*a):
    print(*a, flush=True)


# ----------------------------------------------------------------- HTTP
def http_json(url, params=None, retries=5):
    global _pace
    q = dict(params or {})
    full = url if url.startswith("http") else BASE + url
    if "apiKey=" not in full:
        q["apiKey"] = KEY
    if q:
        full += ("&" if "?" in full else "?") + urllib.parse.urlencode(q)
    safe = full.split("?")[0]
    for attempt in range(retries):
        if _pace:
            time.sleep(_pace)
        try:
            req = urllib.request.Request(full, headers={"User-Agent": "faisal-scanner/1.0"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < retries - 1:
                if not _pace:
                    _pace = 13.0
                    log("وصلنا حد الطلبات (429). التبطيء إلى طلب كل 13 ثانية.")
                time.sleep(15)
                continue
            if e.code in (500, 502, 503, 504) and attempt < retries - 1:
                time.sleep(3 * (attempt + 1))
                continue
            body = e.read().decode("utf-8", "replace")[:300]
            raise RuntimeError("HTTP %s من %s: %s" % (e.code, safe, body))
        except (urllib.error.URLError, TimeoutError):
            if attempt < retries - 1:
                time.sleep(3 * (attempt + 1))
                continue
            raise RuntimeError("تعذر الاتصال بـ " + safe)
    raise RuntimeError("فشل الطلب " + safe)


# ----------------------------------------------------------------- Massive data
def load_floats():
    """free_float بالأسهم لكل رمز."""
    out = {}
    url, params = "/stocks/vX/float", {"limit": 5000, "sort": "ticker.asc"}
    while url:
        d = http_json(url, params)
        params = None
        for r in d.get("results") or []:
            t, f = r.get("ticker"), r.get("free_float")
            if t and f:
                out[t] = f
        url = d.get("next_url")
    return out


def weekdays_back(n_cal):
    today = dt.datetime.now(dt.timezone.utc).date()
    days = []
    for i in range(n_cal):
        d = today - dt.timedelta(days=i)
        if d.weekday() < 5:
            days.append(d)
    days.reverse()
    return days


def load_bars(cands):
    """bars[t] = [(date,o,h,l,c,v)] من الأقدم للأحدث، للمرشحين فقط."""
    bars = {t: [] for t in cands}
    got, last = 0, None
    days = weekdays_back(LOOKBACK_CAL_DAYS)
    for i, d in enumerate(days):
        data = http_json("/v2/aggs/grouped/locale/us/market/stocks/%s" % d, {"adjusted": "true"})
        res = data.get("results") or []
        if not res:
            continue  # عطلة أو بيانات اليوم لم تصدر بعد
        got += 1
        last = str(d)
        for r in res:
            t = r.get("T")
            if t in bars and all(k in r for k in ("o", "h", "l", "c", "v")):
                bars[t].append((str(d), r["o"], r["h"], r["l"], r["c"], r["v"]))
        if (i + 1) % 20 == 0:
            log("  حُمّل %d من %d يوم" % (i + 1, len(days)))
    log("أيام تداول محمّلة:", got, "آخر يوم:", last)
    return bars, last


def load_reverse_splits(since):
    """{ticker: آخر تاريخ تقسيم عكسي}. يجرّب أكثر من مسار لأن الواجهة قد تتغير."""
    attempts = [
        ("/stocks/v1/splits", {"execution_date.gte": since, "limit": 1000}),
        ("/v3/reference/splits", {"execution_date.gte": since, "limit": 1000}),
    ]
    for path, params in attempts:
        try:
            out, url, p = {}, path, params
            while url:
                d = http_json(url, p)
                p = None
                for r in d.get("results") or []:
                    f, t = r.get("split_from"), r.get("split_to")
                    if r.get("ticker") and f and t and f > t:
                        ed = r.get("execution_date")
                        if ed and ed > out.get(r["ticker"], ""):
                            out[r["ticker"]] = ed
                url = d.get("next_url")
            log("التقسيمات من", path, "-", len(out), "تقسيم عكسي")
            return out
        except Exception as e:  # noqa: BLE001
            log("تعذر", path, "->", str(e)[:160])
    log("تحذير: لن تُحسب «أيام منذ التقسيم».")
    return {}


def load_names(tickers, names):
    """اسم الشركة لعدد محدود من الرموز غير المخزنة."""
    for t in tickers:
        if t in names:
            continue
        try:
            d = http_json("/v3/reference/tickers/" + urllib.parse.quote(t))
            names[t] = (d.get("results") or {}).get("name") or ""
        except Exception as e:  # noqa: BLE001
            log("اسم", t, "تعذر:", str(e)[:100])
            names[t] = ""
    return names


# ----------------------------------------------------------------- indicators
def ema(vals, p):
    k = 2.0 / (p + 1)
    e = vals[0]
    out = [e]
    for v in vals[1:]:
        e = v * k + e * (1 - k)
        out.append(e)
    return out


def rsi14(c, p=14):
    if len(c) <= p:
        return None
    g = l = 0.0
    for i in range(1, p + 1):
        d = c[i] - c[i - 1]
        g += max(d, 0)
        l += max(-d, 0)
    ag, al = g / p, l / p
    for i in range(p + 1, len(c)):
        d = c[i] - c[i - 1]
        ag = (ag * (p - 1) + max(d, 0)) / p
        al = (al * (p - 1) + max(-d, 0)) / p
    if al == 0:
        return 100.0
    return 100.0 - 100.0 / (1 + ag / al)


def macd_state(c):
    if len(c) < 35:
        return "neg"
    m = [a - b for a, b in zip(ema(c, 12), ema(c, 26))]
    s = ema(m, 9)
    h = [a - b for a, b in zip(m, s)]
    if h[-1] > 0 and any(h[-k] <= 0 for k in (2, 3, 4)):
        return "positive"
    if h[-1] > h[-2] > h[-3] and h[-1] <= 0:
        return "improving"
    return "neg"


def ema_state(c):
    e20, e30, e50 = ema(c, 20), ema(c, 30), ema(c, 50)
    p = c[-1]
    if p < min(e20[-1], e30[-1], e50[-1]):
        return "below"
    if p > max(e20[-1], e30[-1], e50[-1]):
        return "above"
    if p > e20[-1] and any(c[-k] < e20[-k] for k in range(2, 6)):
        return "reclaiming"
    return "mixed"


# ----------------------------------------------------------------- support cycle
def analyze(bars, split_date=None):
    """
    يستخرج دورة الدعم: قاع، ثبات 3 جلسات، ارتداد 10%، اختبار، تأكيد.
    هذا تقدير آلي لقواعد الدليل، وليس نسخة طبق الأصل من تطبيق فيصل.
    يعيد dict بنفس حقول الموقع، أو None إذا لا توجد دورة صالحة.
    """
    n = len(bars)
    if n < MIN_BARS:
        return None
    dates = [b[0] for b in bars]
    O = [b[1] for b in bars]
    H = [b[2] for b in bars]
    L = [b[3] for b in bars]
    C = [b[4] for b in bars]
    V = [b[5] for b in bars]
    price = C[-1]

    start = max(0, n - WINDOW_BARS)
    if split_date and split_date >= dates[0]:
        start = max(start, next((i for i, d in enumerate(dates) if d >= split_date), start))
    if n - start < 10:
        start = max(0, n - 10)

    b = min(range(start, n), key=lambda i: L[i])
    bottom = L[b]
    if bottom <= 0 or n - 1 - b < 3:
        return None  # القاع حديث جدًا، لا ثبات بعد

    p = max(range(b, n), key=lambda i: H[i])
    peak = H[p]
    bounce_peak = (peak / bottom - 1) * 100
    bounce_now = (price / bottom - 1) * 100

    support, tested, t_idx = bottom, False, None
    if bounce_peak >= 10 and p < n - 1:
        t_idx = min(range(p + 1, n), key=lambda i: L[i])
        retest = L[t_idx]
        retraced = (peak - retest) / (peak - bottom) if peak > bottom else 0
        if retest >= bottom * 1.01 and retraced >= 0.4:
            support, tested = retest, True
        elif retest >= bottom * 0.99 and retraced >= 0.4:
            support, tested = bottom, True
    if price < support * 0.99:
        return None  # كُسر الدعم

    closes = min(5, n - 1 - (t_idx if tested and t_idx is not None else b))
    avg20 = sum(V[-20:]) / min(20, len(V))
    prev20 = sum(V[-21:-1]) / max(1, len(V[-21:-1]))
    vol3 = sum(V[-3:]) / 3
    prev_block = V[-23:-3] or V[:-3]
    prevmean = sum(prev_block) / max(1, len(prev_block))

    candle = C[-1] > O[-1] and L[-1] <= support * 1.03
    vol_imp = vol3 > prevmean and C[-1] > C[-4]

    gap = False
    for i in range(max(1, n - 30), n - 1):
        if O[i] < C[i - 1] * 0.97 and C[i - 1] > price * 1.05 and max(H[i:]) < C[i - 1]:
            gap = True
            break

    days_split = None
    if split_date:
        try:
            days_split = (dt.date.fromisoformat(dates[-1]) - dt.date.fromisoformat(split_date)).days
        except ValueError:
            pass

    return {
        "price": price,
        "support": support,
        "res1": peak if peak > price * 1.01 else None,
        "closes": closes,
        "avgVolK": avg20 / 1000.0,
        "relVol": (V[-1] / prev20) if prev20 else None,
        "daysSplit": days_split,
        "bounce": bounce_now,
        "ema": ema_state(C),
        "rsi": rsi14(C),
        "macd": macd_state(C),
        "candle": bool(candle),
        "tested": bool(tested),
        "volImp": bool(vol_imp),
        "gap": bool(gap),
    }


# ----------------------------------------------------------------- score (نفس منطق الموقع)
def score_pivot(s):
    tech = [
        s["ema"] in ("below", "reclaiming"),
        s.get("rsi") is not None and s["rsi"] <= 30,
        s["macd"] in ("improving", "positive"),
        bool(s.get("candle")),
        bool(s.get("news")),
        bool(s.get("gap")),
        bool(s.get("tested")),
        bool(s.get("volImp")),
    ]
    tc = sum(tech)
    price, sup = s["price"], s.get("support")
    has_sup = bool(sup and sup > 0 and price and price > 0)
    dist = (price - sup) / sup * 100 if has_sup else None
    broken = has_sup and price < sup * 0.99
    prox = 0
    if has_sup:
        if dist < 0:
            prox = 0 if broken else 10
        elif dist <= 5:
            prox = 20
        elif dist <= 10:
            prox = 15
        elif dist <= 15:
            prox = 10
        elif dist <= 25:
            prox = 5
    cl = s.get("closes") or 0
    stab = 15 if cl >= 2 else (7 if cl == 1 else 0)
    f = s.get("floatM")
    flt = 0 if f is None else (10 if f <= 5 else (7 if f <= 20 else (3 if f <= 50 else 0)))
    av = s.get("avgVolK")
    liq = 5 if av is not None and av >= 100 else 0
    sh, ds = s.get("shortAvailK"), s.get("daysSplit")
    flow = (5 if sh is not None and sh <= 100 else 0) + (5 if ds is not None and ds <= 120 else 0)
    score = tc * 5 + prox + stab + flt + liq + flow
    if not has_sup:
        key = "nosup"
    elif broken:
        key = "broken"
    elif score >= 80 and cl >= 2 and s.get("tested"):
        key = "ready"
    elif score >= 65:
        key = "near"
    elif score >= 50:
        key = "early"
    else:
        key = "weak"
    return {"score": score, "key": key, "dist": dist, "tc": tc}


KEY_AR = {"ready": "جاهز للدخول", "near": "قريب من الجاهزية", "early": "مراقبة مبكرة"}


# ----------------------------------------------------------------- Telegram
def tg_api(method, payload=None):
    url = "https://api.telegram.org/bot%s/%s" % (TG_TOKEN, method)
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise RuntimeError("Telegram %s: HTTP %s %s" % (method, e.code, e.read().decode("utf-8", "replace")[:200]))


def tg_chat_id():
    if TG_CHAT:
        return TG_CHAT
    d = tg_api("getUpdates")
    for u in reversed(d.get("result") or []):
        m = u.get("message") or u.get("channel_post") or {}
        if m.get("chat", {}).get("id"):
            cid = str(m["chat"]["id"])
            log("تم اكتشاف معرّف المحادثة تلقائيًا. ضعه في TELEGRAM_CHAT_ID لتسريع التشغيل:", cid)
            return cid
    raise RuntimeError("ما وجدت محادثة. أرسل أي رسالة لبوتك في تيليغرام ثم شغّل مرة ثانية.")


def tg_send(text):
    if not TG_TOKEN:
        log("لا يوجد TELEGRAM_BOT_TOKEN. تخطي التنبيه.")
        return False
    tg_api("sendMessage", {
        "chat_id": tg_chat_id(), "text": text, "parse_mode": "HTML",
        "disable_web_page_preview": True,
    })
    return True


def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def build_alert(items, as_of, site_url):
    lines = ["<b>مسح فيصل: %s</b>" % esc(as_of), ""]
    for it in items:
        s, e = it["s"], it["e"]
        lines.append("<b>%s</b> · %s · %d/100" % (esc(s["ticker"]), KEY_AR[e["key"]], e["score"]))
        lines.append("السعر $%.4g · الدعم $%.4g · %+.1f%% عن الدعم" % (s["price"], s["support"], e["dist"]))
        lines.append('<a href="https://finviz.com/quote.ashx?t=%s">شارت Finviz</a>' % esc(s["ticker"]))
        lines.append("")
    if site_url:
        lines.append('<a href="%s">فتح القائمة كاملة</a>' % esc(site_url))
    lines.append("للدراسة وليست توصية. تأكد من الدعم على الشارت قبل أي قرار.")
    return "\n".join(lines)


# ----------------------------------------------------------------- main scan
def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def run_scan():
    if not KEY:
        raise SystemExit("MASSIVE_API_KEY غير موجود. أضفه في GitHub Secrets.")
    log("1) تحميل الفلووت...")
    floats = load_floats()
    cands = {t: f for t, f in floats.items() if f <= MAX_FLOAT_M * 1e6}
    log("   رموز بفلووت", MAX_FLOAT_M, "M فأقل:", len(cands), "من", len(floats))
    if not cands:
        raise SystemExit("لا توجد رموز مرشحة. تحقق من نقطة الفلووت (--check).")

    log("2) تحميل الأسعار اليومية (قد يطول على الخطة المجانية)...")
    bars, last_date = load_bars(cands)
    if not last_date:
        raise SystemExit("ما وصلت أي بيانات أسعار. شغّل --check.")

    since = (dt.date.fromisoformat(last_date) - dt.timedelta(days=130)).isoformat()
    log("3) التقسيمات العكسية...")
    splits = load_reverse_splits(since)

    log("4) التحليل والتقييم...")
    scored, skipped = [], 0
    for t, bl in bars.items():
        if len(bl) < MIN_BARS or bl[-1][0] != last_date:
            skipped += 1
            continue
        px = bl[-1][4]
        if px > MAX_PRICE:
            continue
        a = analyze(bl, splits.get(t))
        if not a:
            continue
        a["floatM"] = cands[t] / 1e6
        if a["avgVolK"] < MIN_AVGVOL_K:
            continue
        a.update({"ticker": t, "news": False, "shortAvailK": None, "borrow": None})
        e = score_pivot(a)
        if e["key"] in ("broken", "nosup") or e["score"] < MIN_SCORE:
            continue
        scored.append({"s": a, "e": e})
    scored.sort(key=lambda x: -x["e"]["score"])
    scored = scored[:TOP_N]
    log("   نتائج بعد الفلترة:", len(scored), "· تم تخطي (بيانات ناقصة):", skipped)

    state = read_json(STATE_PATH, {})
    names = state.get("names", {})
    load_names([x["s"]["ticker"] for x in scored[:40]], names)

    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    stocks = {}
    for x in scored:
        s = x["s"]
        t = s["ticker"]
        r = lambda v, d=4: None if v is None else round(float(v), d)  # noqa: E731
        stocks[t] = {
            "type": "pivot", "beh": "none", "auto": True, "ticker": t,
            "name": names.get(t, ""), "country": "إدراج أمريكي",
            "price": r(s["price"]), "support": r(s["support"]), "res1": r(s["res1"]), "res2": None,
            "closes": s["closes"], "floatM": r(s["floatM"], 3), "avgVolK": r(s["avgVolK"], 1),
            "relVol": r(s["relVol"], 2), "shortAvailK": None, "borrow": None,
            "daysSplit": s["daysSplit"], "bounce": r(s["bounce"], 1), "ema": s["ema"],
            "rsi": r(s["rsi"], 1), "macd": s["macd"], "candle": s["candle"], "tested": s["tested"],
            "volImp": s["volImp"], "news": False, "gap": s["gap"], "follow": "watch", "note": "",
            "updatedAt": now, "score": x["e"]["score"], "status": x["e"]["key"],
        }
    counts = {k: sum(1 for x in scored if x["e"]["key"] == k) for k in ("ready", "near", "early", "weak")}
    out = {"generated": now, "last_bar_date": last_date, "candidates": len(cands), "counts": counts, "stocks": stocks}
    os.makedirs(os.path.dirname(DATA_PATH), exist_ok=True)
    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    log("كُتب", DATA_PATH, "·", counts)

    # تنبيهات: فقط للأسهم التي صارت جاهزة أو قريبة ولم نُنبّه عنها بنفس الحالة
    alerted = state.get("alerted", {})
    new_items = []
    for x in scored:
        k, t = x["e"]["key"], x["s"]["ticker"]
        if k in ("ready", "near") and alerted.get(t) != k:
            new_items.append(x)
    cur = {x["s"]["ticker"]: x["e"]["key"] for x in scored if x["e"]["key"] in ("ready", "near")}
    state["alerted"] = cur  # من خرج من القائمتين ينُبَّه عنه من جديد إذا رجع
    state["names"] = names
    state["last_run"] = now
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, separators=(",", ":"))

    if new_items:
        new_items.sort(key=lambda x: -x["e"]["score"])
        try:
            tg_send(build_alert(new_items[:12], last_date, os.environ.get("SITE_URL", "")))
            log("أُرسل تنبيه عن", len(new_items), "سهم.")
        except Exception as e:  # noqa: BLE001
            log("فشل إرسال تيليغرام:", e)
    else:
        log("لا توجد أسهم جديدة جاهزة أو قريبة. لا تنبيه.")


# ----------------------------------------------------------------- --check
def run_check():
    ok = True

    def step(name, fn):
        nonlocal ok
        try:
            log("OK  ", name, "->", fn())
        except Exception as e:  # noqa: BLE001
            ok = False
            log("FAIL", name, "->", str(e)[:300])

    if not KEY:
        raise SystemExit("MASSIVE_API_KEY غير موجود.")
    step("float", lambda: len(http_json("/stocks/vX/float", {"limit": 3}).get("results") or []))

    def grouped():
        for d in reversed(weekdays_back(8)):
            r = http_json("/v2/aggs/grouped/locale/us/market/stocks/%s" % d, {"adjusted": "true"})
            if r.get("results"):
                return "%s: %d رمز" % (d, len(r["results"]))
        return "لا بيانات في آخر 8 أيام"
    step("grouped daily", grouped)
    for path in ("/stocks/v1/splits", "/v3/reference/splits"):
        step("splits " + path, lambda p=path: len(http_json(p, {"limit": 1}).get("results") or []))
    step("ticker overview", lambda: (http_json("/v3/reference/tickers/AAPL").get("results") or {}).get("name"))
    if TG_TOKEN:
        step("telegram getMe", lambda: tg_api("getMe").get("result", {}).get("username"))
    else:
        log("SKIP telegram: لا يوجد TELEGRAM_BOT_TOKEN")
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    if "--check" in sys.argv:
        run_check()
    elif "--telegram-test" in sys.argv:
        tg_send("اختبار: بوت مراقب استراتيجية فيصل يعمل.")
        log("أُرسلت رسالة التجربة.")
    else:
        run_scan()
