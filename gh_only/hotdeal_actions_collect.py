#!/usr/bin/env python3
"""GitHub Actions hotdeal collector (kim 2027-01-02 main-path migration).

Draft commits (state/naver_blog_jirum_fifo.json) wake this via the
hotdeal-actions-collect workflow, so publishing no longer depends on the
Muse VM staying awake. Collection mirrors the proven exec fallback:
deal1 -> Coupang influencer exact product_id representative photo
(1000x1000), chart.lowchart.com chart, OCR average (label, else axis
estimate). Lowchart/Coupang product pages are 403 from Actions IPs and
are never attempted. Packages go to queue/hotdeal-<source_id>.json and
the workflow dispatches the existing queue publisher, which owns Naver
publishing, receipts and the shared quota ledger.

Rules (kim): fill the shared daily quota to 100, wait silently at
100/blocked, resume at KST midnight (ledger day rolls + 00:00 KST
schedule), discard drafts older than 60 minutes, dedup by source_id and
6h same product. deal1 photo failure leaves the draft as VM_FALLBACK in
state/hotdeal_actions_collect.json so the VM exec script (image-search
route) can still publish it; every other status there tells the VM to
skip, which is the cross-path duplicate guard.
"""
import base64, html, io, json, os, re, subprocess, sys, time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIFO_STATE = ROOT / "state/naver_blog_jirum_fifo.json"
QUOTA_STATE = ROOT / "state/naver_daily_publish_quota.json"
QUEUE_STATE = ROOT / "state/naver_queue.json"
COLLECT_STATE = ROOT / "state/hotdeal_actions_collect.json"
QUEUE_DIR = ROOT / "queue"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
           "Accept": "text/html,application/xhtml+xml,image/*,*/*;q=0.8"}
CDN_RE = re.compile(r"https://(?:thumbnail\d*|image)\.coupangcdn\.com/\S+?\.(?:jpe?g|png|webp)", re.I)
MAX_IMG = 2_500_000
QUOTA_LIMIT = 100
MAX_DRAFT_AGE_MIN = 60
# Only drafts this fresh are even considered; older READY rows are
# historical (already handled/discarded by the VM path) and recording
# expiries for all of them would bloat the collect state forever.
CONSIDER_AGE_MIN = 180
DRY = "--dry-run" in sys.argv


def load_json(p, default):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except Exception:
        return default


def fetch(url, headers=None, timeout=20):
    req = urllib.request.Request(url, headers=headers or HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read()


def check_image(data, min_w=800, chart=False):
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:
            fmt, w, hgt = im.format, im.width, im.height
            im.verify()
    except Exception:
        return None
    if fmt not in ("JPEG", "PNG", "WEBP") or w < min_w:
        return None
    if not chart and hgt > w * 1.5:
        return None  # detail/description image, not representative photo
    if len(data) > MAX_IMG:
        try:
            from PIL import Image
            with Image.open(io.BytesIO(data)) as im:
                buf = io.BytesIO()
                im.convert("RGB").save(buf, "JPEG", quality=90)
                data = buf.getvalue()
        except Exception:
            return None
        if len(data) > MAX_IMG:
            return None
    return data, w


def upgrade_photo_url(url):
    return re.sub(r"/remote/\d+x\d+ex/", "/remote/1000x1000ex/", url)


def download_photo(cands):
    photo = None
    for cand in dict.fromkeys(cands):
        for url in dict.fromkeys([upgrade_photo_url(cand), cand]):
            try:
                st, data = fetch(url)
            except Exception:
                continue
            ok = check_image(data, min_w=800)
            if ok:
                photo = ok
                break
            ok = check_image(data, min_w=400)
            if ok and photo is None:
                photo = ok
        if photo and photo[1] >= 800:
            break
    return photo


def deal1_photo(h):
    """Telegram original -> deal1 -> Coupang influencer page, exact
    product_id representative photo only. Verified 5/5 from Actions IP
    (2027-01-02 dry-run probe). influencers.coupang.com 403s when an
    Accept-Language header is present, so send UA only there."""
    pid = str(h["product_id"])
    sid = h.get("source_id")
    st, raw = fetch(f"https://t.me/s/jirum/{sid}")
    tg = raw.decode("utf-8", "ignore")
    i = tg.find(f'data-post="jirum/{sid}"')
    if i >= 0:
        tg = tg[i:i + 12000]
    m = re.search(r"https://hotdeal-site\.deal1\.workers\.dev/c/[A-Za-z0-9_-]+", tg)
    if not m:
        return None
    req = urllib.request.Request(m.group(0), headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as r:
        page = r.read().decode("utf-8", "ignore").replace('\\"', '"')
    for pm in re.finditer(rf'"productId":{pid}\b', page):
        seg = page[pm.start():pm.start() + 6000]
        rm = re.search(r'"rawImage":"(image/[^"]+)"', seg)
        if rm:
            photo = download_photo(
                [f"https://thumbnail.coupangcdn.com/thumbnails/remote/212x212ex/{rm.group(1)}"])
            if photo:
                return photo
    return None


OCR_CODE = r"""
import re, sys
from rapidocr_onnxruntime import RapidOCR
from PIL import Image
im = Image.open(sys.argv[1]).convert("RGB")
w, h = im.size
crop = im.crop((int(w*0.815), 0, w, h))
big = crop.resize((crop.width*2, crop.height*2))
big.save(sys.argv[1] + ".crop.png")
res, _ = RapidOCR()(sys.argv[1] + ".crop.png")
best = None
for box, text, score in res or []:
    m = re.search(r"([\d,]{4,})", text)
    if not m:
        continue
    xs = [p[0]/2 + w*0.815 for p in box]; ys = [p[1]/2 for p in box]
    region = im.crop((int(min(xs)), int(min(ys)), int(max(xs)), int(max(ys))))
    px = list(region.getdata())
    gray = sum(1 for r,g,b in px if 90<r<190 and abs(r-g)<18 and abs(g-b)<18)
    black = sum(1 for r,g,b in px if r<80 and g<80 and b<80)
    red = sum(1 for r,g,b in px if r>150 and r>g+40 and r>b+40)
    blue = sum(1 for r,g,b in px if b>120 and b>r+40)
    if gray > 300 and gray > black and red == 0 and blue < gray // 4:
        val = int(m.group(1).replace(",", ""))
        if best is None or gray > best[1]:
            best = (val, gray)
print(best[0] if best else "")
"""

OCR_ESTIMATE_CODE = r"""
import re, sys
from rapidocr_onnxruntime import RapidOCR
from PIL import Image
im = Image.open(sys.argv[1]).convert("RGB")
w, h = im.size
crop = im.crop((0, 0, int(w*0.16), h)).resize((int(w*0.16)*2, h*2))
crop.save(sys.argv[1] + ".left.png")
res, _ = RapidOCR()(sys.argv[1] + ".left.png")
ticks = []
for box, text, score in res or []:
    ys = [p[1]/2 for p in box]; cy = sum(ys)/len(ys)
    if cy < 50:
        continue
    m = re.search(r"([\d,]{3,})", text)
    if not m:
        continue
    val = int(m.group(1).replace(",", ""))
    if val >= 100:
        ticks.append((cy, val))
ticks.sort()
clean = []
for cy, val in ticks:
    if clean and (abs(cy - clean[-1][0]) < 10 or val >= clean[-1][1]):
        continue
    clean.append((cy, val))
if len(clean) < 3:
    print(""); sys.exit()
px = im.load()
segs = [(int(w*0.08), int(w*0.18)), (int(w*0.80), int(w*0.90))]
seg_w = sum(b - a for a, b in segs)
best_y, best_cnt = None, 0
for y in range(int(h*0.05), int(h*0.92)):
    cnt = 0
    for a, b in segs:
        for x in range(a, b):
            r, g, bl = px[x, y]
            if 110 < r < 150 and abs(r-g) < 18 and abs(g-bl) < 18:
                cnt += 1
    if cnt > best_cnt:
        best_y, best_cnt = y, cnt
if best_y is None or best_cnt < seg_w * 0.45:
    print(""); sys.exit()
n = len(clean)
sy = sum(c[0] for c in clean); sv = sum(c[1] for c in clean)
syy = sum(c[0]**2 for c in clean); syv = sum(c[0]*c[1] for c in clean)
den = n*syy - sy*sy
if den == 0:
    print(""); sys.exit()
b = (n*syv - sy*sv) / den
a = (sv - b*sy) / n
if b >= 0:
    print(""); sys.exit()
est = a + b*best_y
if est <= 0:
    print(""); sys.exit()
print(int(round(est / 100.0)) * 100)
"""


def _run_ocr_code(code, chart_bytes):
    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
        f.write(chart_bytes)
        path = f.name
    try:
        out = subprocess.run([sys.executable, "-c", code, path],
                             capture_output=True, text=True, timeout=120)
        val = out.stdout.strip().splitlines()[-1].strip() if out.stdout.strip() else ""
        return int(val) if val.isdigit() else None
    except Exception:
        return None
    finally:
        for pth in (path, path + ".crop.png", path + ".left.png"):
            try:
                os.unlink(pth)
            except OSError:
                pass


def chart_and_avg(pid, iid):
    try:
        st, data = fetch(f"https://chart.lowchart.com/{pid}-{iid}.png")
        ok = check_image(data, min_w=400, chart=True)
        chart = ok[0] if ok else None
    except Exception:
        chart = None
    if chart is None:
        return None, None
    avg = _run_ocr_code(OCR_CODE, chart)
    if avg is None:
        avg = _run_ocr_code(OCR_ESTIMATE_CODE, chart)
    return chart, avg


def collect(h):
    pid, iid = str(h["product_id"]), str(h["item_id"])
    with ThreadPoolExecutor(max_workers=2) as ex:
        f_photo = ex.submit(deal1_photo, h)
        f_chart = ex.submit(chart_and_avg, pid, iid)
        photo = f_photo.result()
        chart, avg = f_chart.result()
    if not photo:
        raise RuntimeError("PHOTO_NOT_FOUND deal1")
    return {"photo": photo[0], "photo_w": photo[1], "chart": chart, "avg": avg}


def draft_age_min(h, now=None):
    now = now or datetime.now(timezone.utc)
    for key in ("posted_at_utc", "recorded_at_utc"):
        raw = h.get(key)
        if not raw:
            continue
        try:
            ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return (now - ts).total_seconds() / 60
    return None


def quota_wait(quota, today_kst, limit=QUOTA_LIMIT):
    """Wait only at the full limit (or blocked) for today. A ledger day
    other than today means KST midnight reset: publish."""
    return (quota.get("day") == today_kst
            and (bool(quota.get("blocked"))
                 or int(quota.get("used", 0)) >= limit))


def seo_title(name, disc):
    suffix = f" [{disc}%할인]" if disc and disc >= 1 else ""
    tail = " 쿠팡 핫딜" + ("" if suffix else " 특가") + suffix

    def units(v):
        return len(v.encode("utf-16-le")) // 2
    if units(name + tail) <= 88:
        return name + tail
    budget = 88 - units(tail) - 1
    out = ""
    for ch in name:
        if units(out + ch) > budget:
            break
        out += ch
    return out.rstrip(" ,") + "…" + tail


def build_package(h, c, deal_price):
    name = h["product_name"].strip()
    avg = c["avg"]
    disc = round((avg - deal_price) * 100 / avg) if avg and avg > deal_price else None
    title = seo_title(name, disc)
    bold_lines = ["🛍️ 실시간 쿠팡 핫딜", name]
    if avg:
        bold_lines.append(f"💸 쿠팡 평소 판매가(로우차트 관측 평균) : 약 {avg:,}원")
    price_line = f"🔥 오늘 특가 : 약 {deal_price:,}원"
    if disc and disc >= 1:
        price_line += f" [약 {disc}% 할인]"
    bold_lines.append(price_line)
    if disc and disc >= 1:
        intro = (f"{name} 쿠팡 핫딜 특가 정보입니다. 비교 기준가와 오늘 특가를 "
                 f"비교하면 약 {disc}% 할인된 가격입니다.")
    elif avg:
        intro = (f"{name} 쿠팡 핫딜 특가 정보입니다. 비교 기준가와 오늘 특가를 "
                 "함께 비교해 보세요.")
    else:
        intro = (f"{name} 쿠팡 핫딜 특가 정보입니다. 오늘 특가 가격과 상품 "
                 "옵션을 확인해 보세요.")
    blocks = [
        {"kind": "text", "text": "이 포스팅은 쿠팡 파트너스 활동의 일환으로, 이에 따른 일정액의 수수료를 제공받습니다."},
        {"kind": "image", "data_base64": base64.b64encode(c["photo"]).decode()},
        {"kind": "text", "text": f"▲ {name} 상품 사진",
         "font_size": 11, "color": "#999999", "align": "center"},
        {"kind": "text", "bold": True, "text": "\n\n".join(bold_lines)},
        {"kind": "text", "text": intro},
        {"kind": "text", "text": "※ 실시간 핫딜 특성상 준비된 재고가 소진되면 가격이 원래대로 인상되거나 품절될 수 있습니다.\n\n구매 전 가격과 옵션을 확인해 주세요."},
    ]
    if avg and c["chart"]:
        blocks.append({"kind": "text", "bold": True,
                       "text": "📊 가격 비교 기준 : 로우차트 관측 평균 · 쿠팡 공식 정가 아님"})
        blocks.append({"kind": "image", "data_base64": base64.b64encode(c["chart"]).decode()})
        blocks.append({"kind": "text", "text": f"▲ {name} 쿠팡 가격 변동 그래프",
                       "font_size": 11, "color": "#999999", "align": "center"})
    blocks.append({"kind": "text", "text":
                   f"{name} 구매 전 쿠팡 상세페이지에서 최종 가격과 옵션, "
                   "배송 조건을 확인해 주세요."})
    link = h["affiliate_link"]
    blocks.append({"kind": "text", "bold": True, "text": "\n\n📦 쿠팡에서 상품정보 더보기"})
    blocks.append({"kind": "text", "bold": True, "underline": True, "href": link, "text": link})
    blocks.append({"kind": "link_card", "href": link})
    return {"title": title, "board": "오늘의 핫딜",
            "source_id": int(h["source_id"]), "blocks": blocks}


def select_pending(fifo, collect_state, receipts, queue_stems, now):
    """Fresh READY drafts not already handled on either path.
    Returns (fresh, expired) as (sid, handoff) lists, oldest first."""
    fresh, expired = [], []
    for sid, audit in (fifo.get("skipped") or {}).items():
        h = audit.get("muse_handoff") if isinstance(audit, dict) else None
        if not h or h.get("status") != "MUSE_DRAFT_READY_NO_POST":
            continue
        if str(sid) in collect_state:
            continue  # PUSHED/VM_FALLBACK/expired: cross-path guard
        if f"hotdeal-{sid}" in receipts or f"hotdeal-{sid}" in queue_stems:
            continue  # already published or queued by either path
        age = draft_age_min(h, now)
        if age is None or age > CONSIDER_AGE_MIN:
            continue
        if age > MAX_DRAFT_AGE_MIN:
            expired.append((int(sid), h))
        else:
            fresh.append((int(sid), h))
    return sorted(fresh), sorted(expired)


def unpublished_queue_count(queue_stems, receipts):
    return sum(1 for s in queue_stems if s not in receipts)


def main():
    fifo = load_json(FIFO_STATE, {})
    quota = load_json(QUOTA_STATE, {})
    queue_state = load_json(QUEUE_STATE, {})
    collect_state = load_json(COLLECT_STATE, {})
    receipts = {r.get("id") for r in queue_state.get("receipts", [])}
    queue_stems = {p.stem for p in QUEUE_DIR.glob("*.json")} if QUEUE_DIR.exists() else set()
    now = datetime.now(timezone.utc)
    today_kst = (now + timedelta(hours=9)).strftime("%Y-%m-%d")
    summary = {"pushed": [], "expired": [], "vm_fallback": [],
               "skipped": [], "waiting": []}
    fresh, expired = select_pending(fifo, collect_state, receipts, queue_stems, now)
    # Discard stale drafts even while quota-waiting, so midnight resume
    # starts from fresh drafts only (kim 60min rule, no exception).
    for sid, h in expired:
        collect_state[str(sid)] = {
            "status": "SKIPPED_EXPIRED_60M",
            "product_id": str(h.get("product_id")),
            "at": now.isoformat()}
        summary["expired"].append(sid)
    if quota_wait(quota, today_kst):
        if not DRY and summary["expired"]:
            COLLECT_STATE.write_text(json.dumps(collect_state, ensure_ascii=False, indent=2),
                                     encoding="utf-8")
        print(json.dumps({"result": "quota_wait", "used": quota.get("used"),
                          "limit": QUOTA_LIMIT, **summary}, ensure_ascii=False))
        return 0
    # Quota accounting: ledger used today (0 after midnight roll) plus
    # every unpublished queue package ahead of us, so we never push past
    # 100 even with a backlog draining through the queue publisher.
    quota_used = int(quota.get("used", 0)) if quota.get("day") == today_kst else 0
    quota_used += unpublished_queue_count(queue_stems, receipts)
    recent_products = {}
    for sid, rec in collect_state.items():
        if isinstance(rec, dict) and rec.get("product_id") \
                and rec.get("status") in ("PUSHED", "PUBLISHED"):
            try:
                at = datetime.fromisoformat(rec["at"])
                if now - at < timedelta(hours=6):
                    recent_products[str(rec["product_id"])] = sid
            except Exception:
                pass
    changed = bool(summary["expired"])
    for sid, h in fresh:
        if quota_used >= QUOTA_LIMIT:
            summary["waiting"].append({"source_id": sid, "reason": "quota_full"})
            break
        if str(h.get("product_id")) in recent_products:
            collect_state[str(sid)] = {
                "status": "SKIPPED_DUPLICATE",
                "product_id": str(h.get("product_id")), "at": now.isoformat()}
            summary["skipped"].append({"source_id": sid, "reason": "duplicate_6h"})
            changed = True
            continue
        try:
            c = collect(h)
        except Exception as e:
            # deal1 failure: leave for the VM exec path (image-search
            # route). Recorded so this workflow never retries it and the
            # VM knows it owns the draft.
            collect_state[str(sid)] = {
                "status": "VM_FALLBACK", "error": str(e)[:200],
                "product_id": str(h.get("product_id")), "at": now.isoformat()}
            summary["vm_fallback"].append({"source_id": sid, "error": str(e)[:120]})
            changed = True
            continue
        pkg = build_package(h, c, int(h["source_sale_price_krw"]))
        if DRY:
            summary["pushed"].append({"source_id": sid, "dry_run": True,
                                      "title": pkg["title"], "photo_w": c["photo_w"],
                                      "avg": c["avg"], "chart": bool(c["chart"])})
        else:
            QUEUE_DIR.mkdir(exist_ok=True)
            (QUEUE_DIR / f"hotdeal-{sid}.json").write_text(
                json.dumps(pkg, ensure_ascii=False), encoding="utf-8")
            collect_state[str(sid)] = {
                "status": "PUSHED", "product_id": str(h.get("product_id")),
                "title": pkg["title"], "at": now.isoformat()}
            summary["pushed"].append(sid)
            changed = True
        quota_used += 1
        recent_products[str(h.get("product_id"))] = str(sid)
    if changed and not DRY:
        COLLECT_STATE.write_text(json.dumps(collect_state, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
    # Signal for the workflow: dispatch the queue publisher when there is
    # anything unpublished to drain (new packages, or a midnight backlog).
    dispatch = bool(summary["pushed"]) or \
        unpublished_queue_count(queue_stems, receipts) > 0
    if os.getenv("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(f"dispatch_queue={'true' if dispatch else 'false'}\n")
            f.write(f"changed={'true' if changed else 'false'}\n")
    print(json.dumps({"result": "done", "quota_used": quota_used,
                      "dispatch_queue": dispatch, **summary}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
