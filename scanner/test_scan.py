"""اختبار محلي على بيانات مصطنعة، بدون إنترنت ولا مفاتيح: python scanner/test_scan.py"""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import scan  # noqa: E402


def make_bars(closes, start=dt.date(2026, 6, 1)):
    bars, d, prev = [], start, closes[0]
    for c in closes:
        while d.weekday() >= 5:
            d += dt.timedelta(days=1)
        o = prev
        h = max(o, c) * 1.01
        l = min(o, c) * 0.99
        bars.append((str(d), o, h, l, c, 400000))
        prev = c
        d += dt.timedelta(days=1)
    return bars


def line(points):
    out = []
    for (a, b), n in points:
        for i in range(n):
            out.append(a + (b - a) * (i + 1) / n)
    return out


# هبوط إلى قاع 2.0 ثم ثبات ثم ارتداد إلى 3.0 ثم عودة اختبار قرب 2.4 ثم صعود خفيف
path = [((4.0, 4.0), 5)] + [((4.0, 2.05), 40), ((2.05, 2.1), 5), ((2.1, 2.0), 3), ((2.0, 2.05), 4),
                            ((2.05, 3.0), 10), ((3.0, 2.45), 8), ((2.45, 2.55), 3)]
closes = line(path)
bars = make_bars(closes)
a = scan.analyze(bars)
assert a, "كان يجب إيجاد دورة دعم"
print("تحليل:", {k: (round(v, 3) if isinstance(v, float) else v) for k, v in a.items()})
assert a["tested"], "الاختبار لم يُكتشف"
assert 2.2 < a["support"] < 2.6, a["support"]
assert a["price"] > a["support"]

a.update({"ticker": "TEST", "floatM": 3.0, "news": False, "shortAvailK": None})
e = scan.score_pivot(a)
print("تقييم:", e)
assert 0 <= e["score"] <= 100

# سهم يكسر قاعه الآن: لا دورة
down = make_bars(line([((4.0, 2.0), 60)]))
assert scan.analyze(down) is None, "قاع اليوم يجب أن يُرفض"

# تقسيم عكسي: النافذة تبدأ بعده
sp = bars[10][0]
b = scan.analyze(bars, sp)
assert b and b["daysSplit"] is not None and b["daysSplit"] > 0
print("أيام منذ التقسيم:", b["daysSplit"])

# مؤشرات
assert scan.rsi14([1, 2, 3, 4, 5] * 6) is not None
assert scan.ema_state(closes) in ("below", "above", "mixed", "reclaiming")
print("كل الاختبارات نجحت")
