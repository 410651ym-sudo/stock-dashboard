"""
抓取台股儀表板所需的市場數據，輸出成 data.json。

資料來源（全部免金鑰、免申請）：
- 台積電(2330)/聯發科(2454)收盤價：證交所 TWSE 公開資訊觀測站
- 三大法人買賣超：證交所 TWSE 公開資訊觀測站
- 加權指數(用來算技術指標)、道瓊、那斯達克、美元兌台幣：stooq.com 免費歷史資料
- 10年期美債殖利率、WTI原油：FRED（美國聖路易聯準銀行）

執行方式：python3 fetch_market_data.py
會在同目錄產生 data.json
"""
import requests
import csv
import io
import json
import datetime
import statistics
import re

HEADERS = {"User-Agent": "Mozilla/5.0 (dashboard-bot)"}


def fetch_yahoo_history(symbol, rng="6mo"):
    """從 Yahoo Finance 抓歷史日線資料，回傳 [{Open, High, Low, Close}, ...]（由舊到新排序）
    這個介面同時可以查台股個股(2330.TW)、美股指數(^DJI)、匯率(TWD=X)，格式統一。
    """
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
    params = {"range": rng, "interval": "1d"}
    r = requests.get(url, headers=HEADERS, params=params, timeout=15)
    r.raise_for_status()
    payload = r.json()
    result = payload["chart"]["result"][0]
    timestamps = result.get("timestamp", [])
    quote = result["indicators"]["quote"][0]
    rows = []
    for i in range(len(timestamps)):
        o, h, l, c = quote["open"][i], quote["high"][i], quote["low"][i], quote["close"][i]
        if None in (o, h, l, c):
            continue
        rows.append({"Open": o, "High": h, "Low": l, "Close": c})
    return rows


def fetch_fred_latest(series_id):
    """從 FRED 抓某個總經數列的最新一筆有效數字"""
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
    r = requests.get(url, headers=HEADERS, timeout=15)
    r.raise_for_status()
    reader = csv.DictReader(io.StringIO(r.text))
    rows = [row for row in reader if row.get(series_id) not in (None, ".", "")]
    return float(rows[-1][series_id]) if rows else None


def fetch_taifex_futures_daily():
    """期交所官方 OpenAPI：期貨每日交易行情，包含日盤與夜盤(盤後)資料"""
    url = "https://openapi.taifex.com.tw/v1/DailyMarketReportFut"
    r = requests.get(url, headers=HEADERS, timeout=20)
    r.raise_for_status()
    return r.json()


def parse_num(s):
    """把 API 回傳的字串數字（可能含逗號、%、+/-）轉成浮點數"""
    if s is None:
        return None
    s = str(s).replace(",", "").replace("%", "").strip()
    if s in ("", "-", "--"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def contract_month(row):
    """取出契約月份，例如 '202612'。欄位名稱各版本可能略有不同，所以多找幾種。"""
    for key in ("ContractMonth(s)", "ContractMonth", "ContractMonths"):
        if row.get(key) not in (None, ""):
            return str(row.get(key)).strip()
    for key, val in row.items():
        if "Month" in key and val not in (None, ""):
            return str(val).strip()
    return ""


def list_tx_night_rows(rows):
    """列出所有「臺股期貨(TX)盤後時段」的資料列（除錯與挑選用）"""
    return [
        row for row in rows
        if (row.get("Contract") or "").strip() == "TX"
        and "盤後" in (row.get("TradingSession") or "")
    ]


def extract_tx_night_session(rows):
    """從全部期貨資料中，篩選出「臺股期貨(TX)」的盤後(夜盤)那一筆。
    規則：
    1. 排除跨月價差單（契約月份像 202612/202701），它們的價格不是指數點位。
    2. 只留單一月份（6 位數字）的合約，取「最近月份」（台指期主力合約）。
    3. 該筆必須有有效的最後成交價（Last）。
    """
    candidates = list_tx_night_rows(rows)
    if not candidates:
        return None
    monthly = [r for r in candidates if re.fullmatch(r"\d{6}", contract_month(r))]
    pool = monthly or candidates
    pool = sorted(pool, key=lambda r: contract_month(r))
    for row in pool:
        if parse_num(row.get("Last")) is not None:
            return row
    return None


def list_tx_day_rows(rows):
    """列出所有「臺股期貨(TX)一般(日盤)時段」的資料列"""
    return [
        row for row in rows
        if (row.get("Contract") or "").strip() == "TX"
        and (row.get("TradingSession") or "").strip() in ("一般", "一般交易時段", "REGULAR")
    ]


def extract_tx_day_session(rows):
    """台指期日盤收盤：排除跨月價差單，取單一月份中最近月份、且有有效最後成交價(Last)的那一筆。"""
    candidates = list_tx_day_rows(rows)
    if not candidates:
        return None
    monthly = [r for r in candidates if re.fullmatch(r"\d{6}", contract_month(r))]
    pool = sorted(monthly or candidates, key=lambda r: contract_month(r))
    for row in pool:
        if parse_num(row.get("Last")) is not None:
            return row
    return None


def describe_night_row(row, all_rows=None):
    """把挑到的那一筆原始內容記下來，寫進 data.json 的 taifex_night_debug，方便事後檢查。"""
    info = {}
    if row:
        info = {
            "date": row.get("Date"),
            "contract_month": contract_month(row),
            "session": row.get("TradingSession"),
            "last": row.get("Last"),
            "change": row.get("Change"),
            "pct": row.get("%"),
            "volume": row.get("Volume"),
            "settlement": row.get("SettlementPrice"),
        }
    if all_rows is not None:
        info["tx_night_rows"] = [
            {"month": contract_month(r), "last": r.get("Last"), "volume": r.get("Volume"), "date": r.get("Date")}
            for r in all_rows[:8]
        ]
    return info


# ============================================================
# 台指期「夜盤」：多來源抓取 + 交叉驗證
# ------------------------------------------------------------
# 為什麼要這麼做：期交所的開放資料(OpenAPI)要等當天日盤收完才會放出夜盤，
# 早上抓到的夜盤會是前一晚的。所以改成同時試好幾個來源，互相核對：
#   A. 期交所網站即時行情（mis.taifex.com.tw）
#   B. 期交所「每日行情下載」CSV
#   C. Yahoo 股市（台灣）期貨頁面（實驗性，網頁格式可能變）
#   D. 新聞標題推算：新聞寫「夜盤跌 N 點」，用「前一日日盤結算價 ± N」算出收盤
# 核對規則：
#   1. 夜盤的漲跌基準 = 前一個日盤的結算價。所以「收盤 − 漲跌」必須等於結算價，否則視為過期資料。
#   2. 兩個以上來源數字接近（差距 ≤ 10 點）→ 「已核對」；只有一個 → 「單一來源」；互相矛盾 → 不顯示。
# ============================================================

import email.utils

TZ_TAIPEI = datetime.timezone(datetime.timedelta(hours=8))
AGREE_TOLERANCE = 10  # 點：兩個來源差距在這個範圍內視為一致


def _num(x):
    return parse_num(x)


def _base_ok(last, change, settle):
    """夜盤的漲跌基準應該等於前一日日盤結算價（允許 1 點誤差）。沒有結算價就無法檢查，視為通過。"""
    if settle is None or last is None or change is None:
        return True
    return abs((last - change) - settle) <= 1.0


def fetch_night_taifex_mis():
    """來源 A：期交所網站即時行情，MarketType=1 代表夜盤。"""
    url = "https://mis.taifex.com.tw/futures/api/getQuoteList"
    body = {
        "MarketType": "1", "SymbolType": "F", "KindID": "1", "CID": "TXF",
        "ExpireMonth": "", "RowSize": "全部", "PageNo": "", "SortColumn": "", "AscDesc": "A",
    }
    headers = dict(HEADERS)
    headers.update({
        "Content-Type": "application/json;charset=UTF-8",
        "Referer": "https://mis.taifex.com.tw/futures/",
        "Origin": "https://mis.taifex.com.tw",
    })
    r = requests.post(url, json=body, headers=headers, timeout=20)
    r.raise_for_status()
    js = r.json()
    quotes = ((js.get("RtData") or {}).get("QuoteList")) or []
    best = None
    for q in quotes:
        sid = str(q.get("SymbolID") or "")
        if not sid.startswith("TXF") or "/" in sid:
            continue  # 只要單一月份，排除跨月價差
        last = _num(q.get("CLastPrice"))
        if last is None:
            continue
        vol = _num(q.get("CTotalVolume")) or 0
        if best is None or vol > best[0]:
            best = (vol, q)
    if best is None:
        raise ValueError("mis 回傳中找不到台指期單一月份報價")
    q = best[1]
    return {
        "last": _num(q.get("CLastPrice")),
        "change": _num(q.get("CDiff")),
        "ref": _num(q.get("CRefPrice")),
        "stamp": f"{q.get('CDate') or ''} {q.get('CTime') or ''}".strip(),
        "symbol": q.get("SymbolID"),
    }


def parse_taifex_csv(text):
    """解析期交所『每日行情下載』CSV，回傳所有台指期盤後資料列（含日期、月份、收盤、漲跌）。"""
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        return []
    header = [h.strip() for h in rows[0]]

    def idx(*names):
        for i, h in enumerate(header):
            if any(n in h for n in names):
                return i
        return None

    i_date, i_month = idx("交易日期"), idx("到期月份")
    i_close, i_chg = idx("收盤價"), idx("漲跌價")
    i_sess, i_vol, i_settle = idx("交易時段"), idx("成交量"), idx("結算價")
    if None in (i_date, i_month, i_close, i_sess):
        raise ValueError("CSV 欄位名稱不符：" + ",".join(header[:12]))
    out = []
    for r in rows[1:]:
        if len(r) <= max(i_date, i_month, i_close, i_sess):
            continue
        if "盤後" not in r[i_sess]:
            continue
        month = r[i_month].strip()
        if not re.fullmatch(r"\d{6}", month):
            continue
        out.append({
            "date": r[i_date].strip().replace("/", ""),
            "month": month,
            "last": _num(r[i_close]),
            "change": _num(r[i_chg]) if i_chg is not None else None,
            "volume": _num(r[i_vol]) if i_vol is not None else None,
            "settle": _num(r[i_settle]) if i_settle is not None else None,
        })
    return out


def fetch_night_taifex_csv(today=None):
    """來源 B：期交所每日行情下載（TX 契約），取最近一筆盤後資料。"""
    today = today or datetime.datetime.now(TZ_TAIPEI).date()
    start = today - datetime.timedelta(days=7)
    url = "https://www.taifex.com.tw/cht/3/dlFutDataDown"
    data = {
        "down_type": "1", "commodity_id": "TX", "commodity_id2": "",
        "queryStartDate": start.strftime("%Y/%m/%d"), "queryEndDate": today.strftime("%Y/%m/%d"),
    }
    r = requests.post(url, data=data, headers=HEADERS, timeout=25)
    r.raise_for_status()
    raw = r.content
    for enc in ("big5", "cp950", "utf-8-sig"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError("CSV 無法解碼")
    night = parse_taifex_csv(text)
    if not night:
        raise ValueError("CSV 中沒有台指期盤後資料")
    latest = max(r["date"] for r in night)
    pool = [r for r in night if r["date"] == latest and r["last"] is not None]
    if not pool:
        raise ValueError("最新日期的盤後資料沒有收盤價")
    pool.sort(key=lambda r: (r["volume"] or 0), reverse=True)
    best = pool[0]
    return {"last": best["last"], "change": best["change"], "date": best["date"], "month": best["month"]}


def fetch_night_yahoo_tw():
    """來源 C（實驗性）：Yahoo 股市(台灣) 台指期頁面。網頁格式不是正式介面，找不到就放棄。"""
    url = "https://tw.stock.yahoo.com/future/WTX%26"
    r = requests.get(url, headers=HEADERS, timeout=20)
    r.raise_for_status()
    html = r.text
    # 在『夜盤/盤後』字樣附近找像 37,695 這樣的 5 位數價格與漲跌點數
    for m in re.finditer(r"(夜盤|盤後)", html):
        seg = html[m.start(): m.start() + 600]
        prices = re.findall(r"\b(\d{2},?\d{3})(?:\.\d+)?\b", seg)
        if prices:
            return {"last": _num(prices[0]), "change": None, "snippet": re.sub(r"\s+", " ", seg)[:160]}
    raise ValueError("Yahoo 頁面找不到夜盤報價")


_UP = ("漲", "彈", "升", "飆", "反攻", "翻紅")
_DOWN = ("跌", "挫", "瀉", "崩", "殺", "血洗", "重摔", "下探")


def parse_night_titles(items, now=None):
    """從新聞標題抓『夜盤 漲/跌 N 點』。items = [(title, datetime), ...]。
    只採用『最近一次夜盤收盤(今天 05:00)之後、15:00 之前』發布的標題。回傳 (change, 出現次數, 採用的標題)。"""
    now = now or datetime.datetime.now(TZ_TAIPEI)
    boundary = now.replace(hour=5, minute=0, second=0, microsecond=0)
    if now < boundary:
        boundary -= datetime.timedelta(days=1)
    cutoff = boundary.replace(hour=15)
    counts, used = {}, []
    for title, ts in items:
        if ts is None or not (boundary <= ts <= cutoff):
            continue
        if "電子期" in title or "小台" in title or "微台" in title:
            continue
        m = re.search(r"夜盤([^0-9點]{0,8}?)(\d[\d,]{1,5})點", title)
        if not m:
            continue
        words, n = m.group(1), _num(m.group(2))
        if n is None:
            continue
        if any(w in words for w in _DOWN):
            sign = -1
        elif any(w in words for w in _UP):
            sign = 1
        else:
            continue
        counts[sign * n] = counts.get(sign * n, 0) + 1
        used.append(title)
    if not counts:
        return None, 0, []
    change, cnt = max(counts.items(), key=lambda kv: kv[1])
    return change, cnt, used[:4]


def fetch_night_news_change():
    """來源 D 的前半：Google News RSS 搜尋『台指期夜盤』，取得今天早上的夜盤漲跌點數。"""
    url = "https://news.google.com/rss/search"
    params = {"q": "台指期夜盤 when:1d", "hl": "zh-TW", "gl": "TW", "ceid": "TW:zh-Hant"}
    r = requests.get(url, params=params, headers=HEADERS, timeout=20)
    r.raise_for_status()
    import xml.etree.ElementTree as ET
    root = ET.fromstring(r.content)
    items = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        pub = it.findtext("pubDate")
        try:
            ts = email.utils.parsedate_to_datetime(pub).astimezone(TZ_TAIPEI) if pub else None
        except Exception:
            ts = None
        items.append((title, ts))
    change, cnt, used = parse_night_titles(items)
    if change is None:
        raise ValueError("新聞標題中找不到夜盤漲跌點數")
    return {"change": change, "count": cnt, "titles": used}


def group_agree(cands, tol=AGREE_TOLERANCE):
    """把『收盤價』接近的來源分成一組。回傳依來源數由多到少排序的組別。"""
    groups = []
    for c in cands:
        for g in groups:
            if abs(g[0]["last"] - c["last"]) <= tol:
                g.append(c)
                break
        else:
            groups.append([c])
    groups.sort(key=lambda g: len(g), reverse=True)
    return groups


def resolve_night(cands, settle):
    """把各來源的候選值核對後決定最終夜盤收盤。
    cands: [{source, last, change}, ...]（已通過『基準＝結算價』檢查的）。
    回傳 (結果dict或None, 說明)。"""
    if not cands:
        return None, "沒有任何來源取得有效的夜盤資料"
    groups = group_agree(cands)
    top = groups[0]
    if len(groups) > 1 and len(groups[1]) == len(top):
        return None, "來源之間數字互相矛盾，且無法判斷哪個正確：" + "; ".join(
            f"{'+'.join(c['source'] for c in g)}={g[0]['last']}" for g in groups)
    lasts = sorted(c["last"] for c in top)
    last = lasts[len(lasts) // 2]
    changes = [c["change"] for c in top if c.get("change") is not None]
    change = sorted(changes)[len(changes) // 2] if changes else None
    if change is None and settle is not None:
        change = last - settle
    pct = round(change / (last - change) * 100, 2) if change is not None and (last - change) else None
    conf = "confirmed" if len(top) >= 2 else "single"
    return {
        "last": last, "change": change, "change_pct": pct,
        "sources": [c["source"] for c in top], "confidence": conf,
    }, ("多來源一致" if conf == "confirmed" else "只有單一來源") + (
        f"（另有不一致來源：{'; '.join(c['source'] + '=' + str(c['last']) for g in groups[1:] for c in g)}）" if len(groups) > 1 else "")


def collect_night(settle, day_date, ref_close=None):
    """依序試所有來源，回傳 (最終結果, 除錯資訊)。任何一個來源失敗都只記錄、不影響其他來源。"""
    debug, cands = {}, []

    def attempt(name, fn):
        try:
            res = fn()
            debug[name] = {"raw": res}
            return res
        except Exception as e:
            debug[name] = {"error": str(e)[:200]}
            print(f"[警告] 夜盤來源 {name} 失敗：{e}")
            return None

    a = attempt("mis", fetch_night_taifex_mis)
    if a and a.get("last") is not None:
        chg = a.get("change")
        if chg is None and a.get("ref") is not None:
            chg = a["last"] - a["ref"]
        ok = _base_ok(a["last"], chg, settle)
        debug["mis"]["base_ok"] = ok
        if ok:
            cands.append({"source": "期交所即時", "last": a["last"], "change": chg})

    b = attempt("csv", fetch_night_taifex_csv)
    if b and b.get("last") is not None:
        fresh = (day_date is None) or (str(b.get("date")) > str(day_date))
        ok = fresh and _base_ok(b["last"], b.get("change"), settle)
        debug["csv"]["fresh"] = fresh
        debug["csv"]["base_ok"] = ok
        if ok:
            cands.append({"source": "期交所CSV", "last": b["last"], "change": b.get("change")})

    c = attempt("yahoo", fetch_night_yahoo_tw)
    if c and c.get("last") is not None:
        # Yahoo 沒有漲跌基準可核對，只做粗略檢查：和結算價差距必須在 10% 內
        if settle is None or abs(c["last"] / settle - 1) <= 0.10:
            cands.append({"source": "Yahoo", "last": c["last"], "change": c.get("change")})
        else:
            debug["yahoo"]["rejected"] = "與結算價差距超過 10%"

    d = attempt("news", fetch_night_news_change)
    if d and settle is not None and d.get("count", 0) >= 2:
        cands.append({"source": "新聞推算", "last": settle + d["change"], "change": d["change"]})
    elif d:
        debug["news"]["rejected"] = "同一漲跌點數的標題少於 2 篇，或缺少結算價"

    result, note = resolve_night(cands, settle)
    debug["resolve"] = note
    debug["settle_used"] = settle
    return result, debug


def fetch_twse_institutional():
    """證交所：三大法人買賣超彙總表。回傳 {法人名稱: 買賣超金額(億元)}"""
    url = "https://www.twse.com.tw/rwd/zh/fund/BFI82U?response=json"
    r = requests.get(url, headers=HEADERS, timeout=15)
    r.raise_for_status()
    payload = r.json()
    result = {}
    for row in payload.get("data", []):
        try:
            name = row[0]
            net = float(str(row[3]).replace(",", ""))
            result[name] = round(net / 1e8, 2)  # 轉換成「億元」
        except (ValueError, IndexError):
            continue
    return result


def compute_rsi(closes, period=14):
    gains, losses = [], []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0))
        losses.append(max(-diff, 0))
    if len(gains) < period:
        return None
    avg_gain = statistics.mean(gains[-period:])
    avg_loss = statistics.mean(losses[-period:])
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100 - (100 / (1 + rs)), 1)


def compute_kd(highs, lows, closes, period=9):
    if len(closes) < period:
        return None, None
    k_values, d_values = [], []
    for i in range(period - 1, len(closes)):
        h = max(highs[i - period + 1: i + 1])
        l = min(lows[i - period + 1: i + 1])
        rsv = 0 if h == l else (closes[i] - l) / (h - l) * 100
        prev_k = k_values[-1] if k_values else 50
        k = prev_k * 2 / 3 + rsv * 1 / 3
        k_values.append(k)
        prev_d = d_values[-1] if d_values else 50
        d_values.append(prev_d * 2 / 3 + k * 1 / 3)
    return round(k_values[-1], 1), round(d_values[-1], 1)


def compute_bias(closes, period=20):
    if len(closes) < period:
        return None
    ma = statistics.mean(closes[-period:])
    return round((closes[-1] - ma) / ma * 100, 2)


def pct_change(rows):
    if len(rows) < 2:
        return None
    prev, cur = rows[-2]["Close"], rows[-1]["Close"]
    return round((cur - prev) / prev * 100, 2)


def safe(fn, default=None, label=""):
    """任何一個資料來源失敗都不要讓整支程式掛掉，改回傳 None 並印出警告"""
    try:
        return fn()
    except Exception as e:
        print(f"[警告] 抓取「{label}」失敗：{e}")
        return default


def main():
    twii = safe(lambda: fetch_yahoo_history("^TWII", "6mo"), [], "加權指數歷史資料")
    closes = [r["Close"] for r in twii] if twii else []
    highs = [r["High"] for r in twii] if twii else []
    lows = [r["Low"] for r in twii] if twii else []

    rsi = compute_rsi(closes) if closes else None
    k, d = compute_kd(highs, lows, closes) if closes else (None, None)
    bias = compute_bias(closes) if closes else None

    dji = safe(lambda: fetch_yahoo_history("^DJI", "5d"), [], "道瓊指數")
    ndq = safe(lambda: fetch_yahoo_history("^IXIC", "5d"), [], "那斯達克指數")
    usdtwd_series = safe(lambda: fetch_yahoo_history("TWD=X", "5d"), [], "美元兌台幣")
    tsmc_series = safe(lambda: fetch_yahoo_history("2330.TW", "5d"), [], "台積電收盤價")
    mtk_series = safe(lambda: fetch_yahoo_history("2454.TW", "5d"), [], "聯發科收盤價")

    inst = safe(fetch_twse_institutional, {}, "三大法人買賣超")

    fut_rows = safe(fetch_taifex_futures_daily, [], "期交所期貨行情")
    day_row = safe(lambda: extract_tx_day_session(fut_rows), None, "台指期日盤")
    day_debug = describe_night_row(day_row, list_tx_day_rows(fut_rows))
    if day_row is None:
        print("[警告] 找不到台指期(TX)日盤資料，可能是欄位名稱有異動或尚未公布")
    else:
        # 合理性檢查：台指期和加權指數正常只差 1% 內。
        # 早上執行時最後一根加權指數可能是盤中價，所以同時跟最後兩根收盤比，只要有一個接近就算合理。
        fut_last = parse_num(day_row.get("Last"))
        refs = [c for c in closes[-2:] if c]
        if fut_last is not None and refs and min(abs(fut_last / c - 1) for c in refs) > 0.05:
            print(f"[警告] 台指期 {fut_last} 與加權指數 {refs} 相差超過 5%，判定異常，先不顯示。")
            day_debug["rejected"] = "與加權指數相差超過 5%"
            day_row = None

    # 夜盤：多來源抓取並交叉驗證（用「前一個日盤的結算價」當核對基準）
    raw_day = safe(lambda: extract_tx_day_session(fut_rows), None, "台指期日盤(核對用)")
    settle = parse_num(raw_day.get("SettlementPrice")) if raw_day else None
    day_date = raw_day.get("Date") if raw_day else None
    night, night_debug = collect_night(settle, day_date)
    if night is None:
        print("[警告] 夜盤沒有取得可信的數字：", night_debug.get("resolve"))

    y10 = safe(lambda: fetch_fred_latest("DGS10"), None, "10年期美債殖利率")
    wti = safe(lambda: fetch_fred_latest("DCOILWTICO"), None, "WTI原油")

    data = {
        "updated_at": datetime.datetime.utcnow().isoformat() + "Z",
        "overnight": {
            "dow_pct": pct_change(dji),
            "nasdaq_pct": pct_change(ndq),
            "usdtwd": round(usdtwd_series[-1]["Close"], 2) if usdtwd_series else None,
        },
        "taiwan_focus": {
            "tsmc_close": round(tsmc_series[-1]["Close"], 1) if tsmc_series else None,
            "mtk_close": round(mtk_series[-1]["Close"], 1) if mtk_series else None,
            "taiex_close": round(closes[-1], 0) if closes else None,
        },
        "institutional_flow": {
            "foreign": inst.get("外資及陸資(不含外資自營商)") or inst.get("外資及陸資"),
            "trust": inst.get("投信"),
            "dealer": inst.get("自營商(自行買賣)") or inst.get("自營商"),
        },
        "technical": {
            "rsi14": rsi,
            "k": k,
            "d": d,
            "bias20": bias,
        },
        "macro": {
            "us10y_yield": y10,
            "wti_price": wti,
        },
        "taifex_day": {
            "date": day_row.get("Date") if day_row else None,
            "last": parse_num(day_row.get("Last")) if day_row else None,
            "change": parse_num(day_row.get("Change")) if day_row else None,
            "change_pct": parse_num(day_row.get("%")) if day_row else None,
        },
        "taifex_day_debug": day_debug,
        "taifex_night": {
            "last": night["last"] if night else None,
            "change": night["change"] if night else None,
            "change_pct": night["change_pct"] if night else None,
            "sources": night["sources"] if night else [],
            "confidence": night["confidence"] if night else "none",
        },
        "taifex_night_debug": night_debug,
    }

    with open("data.json", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    print("data.json 已產生：")
    print(json.dumps(data, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
