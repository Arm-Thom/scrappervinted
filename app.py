from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import ORJSONResponse
import httpx
from lxml import html
from urllib.parse import urljoin
import time
import re
import json
import asyncio
from typing import Any

app = FastAPI(default_response_class=ORJSONResponse)

CACHE = {}
CACHE_TTL = 8
MAX_ITEMS = 5

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8"
}

client: httpx.AsyncClient | None = None

def now():
    return int(time.time())

def cache_get(key):
    entry = CACHE.get(key)
    if not entry:
        return None
    if now() - entry["ts"] > CACHE_TTL:
        del CACHE[key]
        return None
    return entry["data"]

def cache_set(key, data):
    CACHE[key] = {"ts": now(), "data": data}

def clean(text):
    if text is None:
        return None
    text = " ".join(str(text).split()).strip()
    return text or None

def abs_url(base, href):
    return urljoin(base, href) if href else None

def extract_id(url):
    m = re.search(r"/items/(\d+)", url or "")
    return m.group(1) if m else None

def extract_price(text):
    if not text:
        return None
    m = re.search(r"(\d+[.,]?\d*)\s?€", text)
    if m:
        return m.group(1).replace(",", ".")
    return None

def format_price(price):
    if price is None:
        return None
    s = clean(price)
    if not s:
        return None
    s = s.replace("\xa0", " ")
    m = re.search(r"(\d+(?:[.,]\d+)?)", s)
    if not m:
        return None
    return f"{m.group(1).replace(',', '.')} €"

def unique_urls(urls):
    out = []
    for u in urls:
        u = clean(u)
        if u and u not in out:
            out.append(u)
    return out

def dedupe_preserve_order(items):
    seen = set()
    out = []
    for item in items:
        key = item.get("id") or item.get("url")
        if key and key not in seen:
            seen.add(key)
            out.append(item)
    return out

def flatten_products(obj: Any):
    results = []
    if isinstance(obj, dict):
        if str(obj.get("@type", "")).lower() == "product":
            results.append(obj)
        for v in obj.values():
            results.extend(flatten_products(v))
    elif isinstance(obj, list):
        for x in obj:
            results.extend(flatten_products(x))
    return results

def parse_json_block(raw):
    try:
        data = json.loads(raw)
    except Exception:
        return None
    products = flatten_products(data)
    if not products:
        return None
    return products

def extract_meta(doc, prop):
    vals = doc.xpath(f'//meta[@property="{prop}"]/@content')
    return clean(vals[0]) if vals else None

def extract_images_from_doc(doc):
    images = []
    for src in doc.xpath('//meta[@property="og:image"]/@content'):
        src = clean(src)
        if src and src not in images:
            images.append(src)
    for src in doc.xpath('//img/@src | //img/@data-src | //img/@data-original | //img/@data-lazy'):
        src = clean(src)
        if src and src not in images:
            images.append(src)
    return images[:5]

def extract_condition(doc):
    texts = doc.xpath('//*[not(self::script) and not(self::style)]/text()[normalize-space()]')
    allowed = ["Neuf sans étiquette", "Neuf avec étiquette", "Comme neuf", "Très bon état", "Bon état", "Satisfaisant", "Usé", "Mauvais état"]
    for t in texts:
        s = clean(t)
        if not s:
            continue
        if "self.__next_f.push" in s or "featureFlagsProps" in s or len(s) > 60:
            continue
        for a in allowed:
            if s.lower() == a.lower():
                return a
    return None

async def fetch_with_retry(url, tries=2):
    for attempt in range(tries):
        r = await client.get(url)
        if r.status_code == 429:
            retry_after = r.headers.get("Retry-After")
            delay = float(retry_after) if retry_after and retry_after.replace(".", "", 1).isdigit() else 1.0 + attempt
            await asyncio.sleep(delay)
            continue
        r.raise_for_status()
        return r
    raise HTTPException(status_code=429, detail="Too many requests")

def extract_from_item_page(html_text, fallback_url):
    doc = html.fromstring(html_text)
    title = None
    price = None
    image = None
    images = extract_images_from_doc(doc)

    brand = extract_meta(doc, "product:brand")
    condition = extract_condition(doc)
    seller_name = None
    seller_rating = None

    jsonlds = doc.xpath('//script[@type="application/ld+json"]/text()')
    for raw in jsonlds:
        products = parse_json_block(raw)
        if not products:
            continue
        for p in products:
            title = clean(p.get("name")) or title

            img = p.get("image")
            if isinstance(img, list):
                img = [clean(x) for x in img if clean(x)]
                images = unique_urls(images + img)
                image = image or (img[0] if img else None)
            else:
                img = clean(img)
                if img:
                    images = unique_urls(images + [img])
                    image = image or img

            offers = p.get("offers")
            if isinstance(offers, dict):
                rp = offers.get("price")
                cur = offers.get("priceCurrency")
                if rp is not None:
                    try:
                        n = float(str(rp).replace(",", "."))
                        price = f"{n:g} {cur}" if cur else f"{n:g}"
                    except Exception:
                        price = f"{rp} {cur}" if cur else str(rp)

            brand_obj = p.get("brand")
            if isinstance(brand_obj, dict):
                brand = clean(brand_obj.get("name")) or brand
            else:
                brand = clean(brand_obj) or brand

            if title and price and image:
                break
        if title and price and image:
            break

    if not title:
        meta = doc.xpath('//meta[@property="og:title"]/@content')
        if meta:
            title = clean(meta[0])

    if not image and images:
        image = images[0]

    if not price:
        meta_price = extract_meta(doc, "product:price:amount") or extract_meta(doc, "og:price:amount") or extract_meta(doc, "product:price")
        if meta_price:
            cur = extract_meta(doc, "product:price:currency") or extract_meta(doc, "og:price:currency") or "EUR"
            try:
                n = float(str(meta_price).replace(",", "."))
                price = f"{n:g} {cur}"
            except Exception:
                price = format_price(meta_price) or meta_price

    if not price:
        txt = clean(" ".join(doc.xpath('//text()[normalize-space()]')))
        price = format_price(extract_price(txt))

    seller_text = clean(" ".join(doc.xpath('//*[contains(@class,"seller") or contains(@class,"profile") or contains(@class,"user")]//text()[normalize-space()]')))
    if seller_text:
        m = re.search(r"([A-Za-z0-9._-]+)\s*\(\s*(\d+)\s*\)", seller_text)
        if m:
            seller_name = m.group(1)
            seller_rating = int(m.group(2))

    return {
        "id": extract_id(fallback_url) or "",
        "url": fallback_url,
        "title": title or "Sans titre",
        "price": price,
        "brand": brand,
        "condition": condition,
        "image": image,
        "images": images,
        "seller": {"name": seller_name, "rating": seller_rating, "location": None}
    }

def parse_catalog_json(html_text):
    doc = html.fromstring(html_text)
    items = []

    scripts = doc.xpath('//script[@type="application/ld+json"]/text()')
    for raw in scripts:
        products = parse_json_block(raw)
        if not products:
            continue

        for p in products[:MAX_ITEMS]:
            url = clean(p.get("url"))
            if url:
                url = abs_url("https://www.vinted.fr", url)
            if not url:
                continue

            item_id = extract_id(url)
            if not item_id:
                continue

            title = clean(p.get("name")) or "Sans titre"
            images = []
            image = None
            img = p.get("image")
            if isinstance(img, list):
                images = unique_urls([clean(x) for x in img if clean(x)])
                image = images[0] if images else None
            else:
                image = clean(img)
                if image:
                    images = [image]

            price = None
            offers = p.get("offers")
            if isinstance(offers, dict):
                rp = offers.get("price")
                cur = offers.get("priceCurrency")
                if rp is not None:
                    try:
                        n = float(str(rp).replace(",", "."))
                        price = f"{n:g} {cur}" if cur else f"{n:g}"
                    except Exception:
                        price = f"{rp} {cur}" if cur else str(rp)

            items.append({
                "id": item_id,
                "url": url,
                "title": title,
                "price": price,
                "brand": None,
                "condition": None,
                "image": image,
                "images": images,
                "seller": {"name": None, "rating": None, "location": None}
            })

        if items:
            return items
    return None

def parse_listing_items(html_text):
    items = parse_catalog_json(html_text)
    if items:
        return items

    doc = html.fromstring(html_text)
    items = []
    seen = set()

    links = doc.xpath('//a[contains(@href, "/items/")]')
    for a in links:
        href = a.get("href")
        if not href:
            continue
        url = abs_url("https://www.vinted.fr", href)
        if not url or url in seen:
            continue
        seen.add(url)

        item_id = extract_id(url)
        if not item_id:
            continue

        title = clean(a.get("aria-label")) or "Sans titre"
        text = clean(" ".join(a.xpath(".//text()[normalize-space()]")))
        price = format_price(extract_price(text))

        img = a.xpath(".//img[1]")
        image = None
        images = []
        if img:
            el = img[0]
            image = clean(el.get("src") or el.get("data-src") or el.get("data-original") or el.get("data-lazy"))
            if not image and el.get("srcset"):
                image = clean(el.get("srcset").split(",")[0].strip().split(" ")[0])
            if image:
                images = [image]

        items.append({"id": item_id, "url": url, "title": title, "price": price, "brand": None, "condition": None, "image": image, "images": images, "seller": {"name": None, "rating": None, "location": None}})

        if len(items) >= MAX_ITEMS:
            break

    return items

@app.on_event("startup")
async def startup():
    global client
    client = httpx.AsyncClient(headers=HEADERS, timeout=httpx.Timeout(7.0), follow_redirects=True, limits=httpx.Limits(max_connections=6, max_keepalive_connections=3))

@app.on_event("shutdown")
async def shutdown():
    global client
    if client:
        await client.aclose()

@app.get("/search")
async def search(search_url: str = Query(..., min_length=1)):
    search_url = search_url.strip()
    if not search_url.startswith("http://") and not search_url.startswith("https://"):
        raise HTTPException(status_code=400, detail="search_url must start with http:// or https://")

    cached = cache_get(search_url)
    if cached is not None:
        return ORJSONResponse(cached)

    if client is None:
        raise HTTPException(status_code=500, detail="HTTP client not initialized")

    try:
        r = await fetch_with_retry(search_url)
        results = parse_listing_items(r.text)

        sem = asyncio.Semaphore(2)

        async def enrich_item(i, item):
            if item.get("title") and item.get("price"):
                return i, item
            try:
                async with sem:
                    rr = await asyncio.wait_for(fetch_with_retry(item["url"]), timeout=4)
                    return i, extract_from_item_page(rr.text, item["url"])
            except Exception:
                return i, item

        enriched = await asyncio.gather(*[enrich_item(i, item) for i, item in enumerate(results)])
        enriched.sort(key=lambda x: x[0])
        results = [item for _, item in enriched]
        results = dedupe_preserve_order(results)

        cache_set(search_url, results)
        return results

    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=500, detail=str(e))
    except httpx.RequestError as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/health")
async def health():
    return {"ok": True}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="127.0.0.1", port=5000, reload=True)