"""Sir Lists-a-Lot: list raw cards on eBay from a phone.
All keys come from Render's Environment settings. Never put them in this file."""
import base64, hmac, os, re, threading, time, urllib.parse, zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import requests
from flask import Flask, jsonify, request, send_from_directory, session

HERE = os.path.dirname(os.path.abspath(__file__))
API = "https://api.ebay.com/sell"
TOKEN_URL = "https://api.ebay.com/identity/v1/oauth2/token"
SCOPES = " ".join("https://api.ebay.com/oauth/api_scope" + s for s in
                  ("", "/sell.inventory", "/sell.account", "/sell.fulfillment"))
# Reading label costs needs one more permission, which eBay asks about separately.
LABEL_SCOPE = "https://api.ebay.com/oauth/api_scope/sell.finances"
CATEGORY = {"sports": "261328", "pokemon": "183454"}
# Sales are counted from midnight Pacific on this day, when the first cards went up.
SALES_START = "2026-12-29T08:00:00.000Z"
# New pack photos, in listing order. The Aura Seeker 3-pack photo is used twice on purpose.
PACK_ZIP = os.path.join(HERE, "pack_photos.zip")
PACKS = [("PKM-M7-4PK", "Aura Seeker", ["aura_1.jpg", "aura_2.jpg", "aura_1.jpg"]),
         ("PKM-M4-4PK", "Ninja Spinner", ["ninja_1.jpg", "ninja_2.jpg", "ninja_3.jpg"])]
PASSWORD = os.environ.get("APP_PASSWORD", "")

app = Flask(__name__, static_folder=None)
app.secret_key = os.environ.get("SECRET_KEY") or os.urandom(32)
app.config.update(MAX_CONTENT_LENGTH=25 * 1024 * 1024, SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SECURE=not os.environ.get("LOCAL_TEST"), SESSION_COOKIE_SAMESITE="Lax",
                  PERMANENT_SESSION_LIFETIME=timedelta(days=60))

lock = threading.Lock()
tokens = {"refresh": os.environ.get("EBAY_REFRESH_TOKEN", "").strip(), "access": "", "until": 0,
          "labels": "", "labels_until": 0, "labels_ok": True}
misses = []


class Problem(Exception):
    def __init__(self, message, code=400):
        super().__init__(message)
        self.code = code


@app.errorhandler(Problem)
def show_problem(e):
    return jsonify(error=str(e)), e.code


@app.errorhandler(requests.RequestException)
def show_network(e):
    return jsonify(error="Couldn't reach eBay. Try again in a minute."), 502


@app.errorhandler(413)
def show_big(e):
    return jsonify(error="Those photos are too big. Try again with smaller ones."), 413


@app.before_request
def guard():
    if not request.path.startswith("/api/"):
        return
    if request.method == "POST" and request.headers.get("X-Sir") != "1":
        raise Problem("Refused.", 403)
    if request.path not in ("/api/login", "/api/status") and not session.get("in"):
        raise Problem("Sign in first.", 401)


@app.after_request
def headers(r):
    r.headers["X-Frame-Options"] = "DENY"
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["Referrer-Policy"] = "no-referrer"
    if request.path.startswith("/api/"):
        r.headers["Cache-Control"] = "no-store"
    return r


# ---------- eBay ----------
def env(name):
    v = os.environ.get(name, "").strip()
    if not v:
        raise Problem(name + " is missing in Render's Environment settings.", 500)
    return v


def token_call(data):
    raw = (env("EBAY_APP_ID") + ":" + env("EBAY_CERT_ID")).encode()
    return requests.post(TOKEN_URL, data=data, timeout=30, headers={
        "Authorization": "Basic " + base64.b64encode(raw).decode(),
        "Content-Type": "application/x-www-form-urlencoded"})


def access():
    with lock:
        if not tokens["refresh"]:
            raise Problem("Connect eBay first.", 409)
        if time.time() > tokens["until"]:
            r = token_call({"grant_type": "refresh_token", "refresh_token": tokens["refresh"], "scope": SCOPES})
            if r.status_code != 200:
                raise Problem("eBay didn't accept the sign-in. Connect eBay again. (" + reason(r) + ")", 409)
            j = r.json()
            tokens.update(access=j["access_token"], until=time.time() + int(j.get("expires_in", 7200)) - 300)
        return tokens["access"]


def label_access():
    """A token that can read label costs, or None if eBay hasn't been asked for that permission."""
    with lock:
        if not tokens["refresh"] or not tokens["labels_ok"]:
            return None
        if time.time() > tokens["labels_until"]:
            r = token_call({"grant_type": "refresh_token", "refresh_token": tokens["refresh"], "scope": LABEL_SCOPE})
            if r.status_code != 200:
                if r.status_code == 400 and "scope" in r.text:
                    tokens["labels_ok"] = False
                    return None
                raise Problem("Label costs didn't load: " + reason(r), 502)
            j = r.json()
            tokens.update(labels=j["access_token"], labels_until=time.time() + int(j.get("expires_in", 7200)) - 300)
        return tokens["labels"]


def label_costs():
    """What you paid for labels since SALES_START, as [(order id or None, cost)]. Refunded labels come back negative."""
    token = label_access()
    if not token:
        return None
    out, offset = [], 0
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    while True:
        r = requests.get("https://apiz.ebay.com/sell/finances/v1/transaction", timeout=45,
                         headers={"Authorization": "Bearer " + token, "X-EBAY-C-MARKETPLACE-ID": "EBAY_US"},
                         params=[("filter", "transactionType:{SHIPPING_LABEL}"),
                                 ("filter", "transactionDate:[" + SALES_START + ".." + now + "]"),
                                 ("limit", 200), ("offset", offset)])
        if r.status_code == 204:
            return out
        if r.status_code != 200:
            raise Problem("Label costs didn't load: " + reason(r), 502)
        j = r.json()
        for t in j.get("transactions", []):
            if t.get("transactionType") == "SHIPPING_LABEL":
                cost = abs(float((t.get("amount") or {}).get("value", 0)))
                out.append((t.get("orderId"), -cost if t.get("bookingEntry") == "CREDIT" else cost))
        offset += 200
        if offset >= int(j.get("total", 0)):
            return out


def reason(r):
    try:
        j = r.json()
        found = []
        for e in j.get("errors", []):
            found.append(e.get("longMessage") or e.get("message") or "")
            # eBay often puts the real cause in these extra notes.
            for x in e.get("parameters") or []:
                note = " ".join(re.sub(r"<[^>]*>", " ", str(x.get("value", ""))).split())
                if len(note) > 3 and note not in " ".join(found):
                    found.append("[" + note[:400] + "]")
        return " ".join(x for x in found if x) or j.get("error_description") or "error " + str(r.status_code)
    except ValueError:
        return "error " + str(r.status_code)


def ebay(method, path, ok=(200, 201, 204), missing=False, **kw):
    h = {"Authorization": "Bearer " + access(), "Content-Type": "application/json", "Content-Language": "en-US"}
    r = requests.request(method, API + path, headers=h, timeout=45, **kw)
    if missing and r.status_code == 404:
        return None
    if r.status_code not in ok:
        raise Problem("eBay said: " + reason(r), 502)
    return r.json() if r.content else {}


def policies(kind, key):
    found = ebay("GET", "/account/v1/" + kind + "_policy", params={"marketplace_id": "EBAY_US"}).get(key, [])
    if not found:
        raise Problem("Your eBay account has no " + kind + " policy.")
    return found


def ship_policy(price):
    word = "envelope" if price < 20 else "parcel"
    for p in policies("fulfillment", "fulfillmentPolicies"):
        if word in p["name"].lower():
            return p
    raise Problem("Couldn't find your " + word + " shipping policy on eBay.")


def upload(photo):
    r = requests.post("https://apim.ebay.com/commerce/media/v1_beta/image/create_image_from_file", timeout=60,
                      headers={"Authorization": "Bearer " + access()},
                      files={"image": ("card.jpg", photo.read(), "image/jpeg")})
    if r.status_code not in (200, 201):
        raise Problem("eBay didn't take a photo: " + reason(r), 502)
    loc = r.headers.get("Location", "")
    if loc:
        if not loc.startswith("https://apim.ebay.com/"):
            raise Problem("eBay sent back a photo address I didn't expect.", 502)
        r = requests.get(loc, headers={"Authorization": "Bearer " + access()}, timeout=30)
    url = r.json().get("imageUrl") if r.status_code in (200, 201) else None
    if not url:
        raise Problem("eBay didn't finish saving a photo. Try again.", 502)
    return url


def find_offer(sku):
    j = ebay("GET", "/inventory/v1/offer", missing=True, params={"sku": sku})
    return ((j or {}).get("offers") or [None])[0]


def clean_sku(v):
    if not re.fullmatch(r"SIR-[A-Za-z0-9]{6,40}", v or ""):
        raise Problem("Something went wrong with that card. Start it again.")
    return v


# ---------- pages ----------
@app.get("/")
def home():
    return send_from_directory(HERE, "index.html")


@app.get("/icon.png")
def icon():
    return send_from_directory(HERE, "icon.png")


@app.get("/manifest.json")
def manifest():
    return jsonify(name="Sir Lists-a-Lot", short_name="Sir Lists", start_url="/", display="standalone",
                   background_color="#F4F6F1", theme_color="#10231B",
                   icons=[{"src": "/icon.png", "sizes": "512x512", "type": "image/png"}])


@app.get("/healthz")
def healthz():
    return "ok"


# ---------- sign in ----------
@app.get("/api/status")
def status():
    inside = bool(session.get("in"))
    return jsonify(signedIn=inside, connected=bool(tokens["refresh"]) if inside else None)


@app.post("/api/login")
def login():
    if len(PASSWORD) < 10:
        raise Problem("Set APP_PASSWORD in Render to at least 10 characters.", 500)
    now = time.time()
    with lock:
        misses[:] = [t for t in misses if now - t < 600]
        if len(misses) >= 10:
            raise Problem("Too many tries. Wait 10 minutes.", 429)
        given = str((request.get_json(silent=True) or {}).get("password", ""))
        good = hmac.compare_digest(given.encode(), PASSWORD.encode())
        if not good:
            misses.append(now)
    if not good:
        raise Problem("Wrong password.", 401)
    session.clear()
    session["in"] = True
    session.permanent = True
    return jsonify(ok=True)


@app.post("/api/logout")
def logout():
    session.clear()
    return jsonify(ok=True)


@app.get("/api/connect")
def connect_link():
    return jsonify(url="https://auth.ebay.com/oauth2/authorize?" + urllib.parse.urlencode({
        "client_id": env("EBAY_APP_ID"), "response_type": "code",
        "redirect_uri": env("EBAY_RUNAME"),
        "scope": SCOPES + (" " + LABEL_SCOPE if request.args.get("labels") == "1" else "")}))


@app.post("/api/connect")
def connect():
    pasted = str((request.get_json(silent=True) or {}).get("address", "")).strip()
    code = urllib.parse.parse_qs(urllib.parse.urlparse(pasted).query).get("code", [""])[0]
    if not code:
        raise Problem("That address has no sign-in code in it. Copy the whole address from the eBay page.")
    r = token_call({"grant_type": "authorization_code", "code": code, "redirect_uri": env("EBAY_RUNAME")})
    if r.status_code != 200:
        raise Problem("eBay sign-in failed: " + reason(r) + ". The code only lasts 5 minutes, so try again.")
    with lock:
        tokens.update(refresh=r.json()["refresh_token"], access="", until=0, labels="", labels_until=0,
                      labels_ok=True)
    return jsonify(ok=True, token=tokens["refresh"])


# ---------- listing ----------
@app.post("/api/card")
def card():
    f = request.form
    sku = clean_sku(f.get("sku"))
    title = " ".join(f.get("title", "").split())
    if not 5 <= len(title) <= 80:
        raise Problem("The title needs to be between 5 and 80 characters.")
    try:
        price = round(float(f.get("price", "")), 2)
    except ValueError:
        price = 0
    if not 0.99 <= price <= 5000:
        raise Problem("The price needs to be between $0.99 and $5,000.")
    kind = f.get("kind") if f.get("kind") in CATEGORY else "sports"
    old = find_offer(sku)
    if old and old.get("status") == "PUBLISHED":
        return jsonify(live=True, id=(old.get("listing") or {}).get("listingId"))
    photos = [p for p in (request.files.get("front"), request.files.get("back")) if p]
    if len(photos) != 2:
        raise Problem("Take the front and the back first.")

    text = lambda k: " ".join(f.get(k, "").split())[:65]
    aspects = ({"Game": "Pokémon TCG", "Language": "English", "Character": text("name"), "Set": text("set")}
               if kind == "pokemon" else
               {"Sport": text("sport") or "Football", "Player/Athlete": text("name"), "Set": text("set"),
                "Team": text("team"), "Season": (re.findall(r"\b(?:19|20)\d\d\b", text("set")) or [""])[0]})
    aspects.update({"Card Number": text("number"), "Parallel/Variety": text("parallel")})
    if f.get("rookie") == "1":
        aspects["Features"] = "Rookie"
    desc = title + ". Raw, ungraded. The card pictured is what you will receive."
    ship = ship_policy(price)
    pay = policies("payment", "paymentPolicies")[0]
    ret = policies("return", "returnPolicies")[0]
    ebay("PUT", "/inventory/v1/inventory_item/" + sku, json={
        "availability": {"shipToLocationAvailability": {"quantity": 1}}, "condition": "USED_VERY_GOOD",
        "conditionDescriptors": [{"name": "40001", "values": ["400010"]}],
        "product": {"title": title, "description": desc, "aspects": {k: [v] for k, v in aspects.items() if v},
                    "imageUrls": [upload(p) for p in photos]}})
    body = {"sku": sku, "marketplaceId": "EBAY_US", "format": "FIXED_PRICE", "availableQuantity": 1,
            "categoryId": CATEGORY[kind], "listingDescription": desc,
            "listingPolicies": {"fulfillmentPolicyId": ship["fulfillmentPolicyId"],
                                "paymentPolicyId": pay["paymentPolicyId"], "returnPolicyId": ret["returnPolicyId"],
                                "bestOfferTerms": {"bestOfferEnabled": True}},
            "pricingSummary": {"price": {"value": "%.2f" % price, "currency": "USD"}},
            "merchantLocationKey": "home"}
    if old:
        ebay("PUT", "/inventory/v1/offer/" + old["offerId"], json=body)
        offer_id = old["offerId"]
    else:
        offer_id = ebay("POST", "/inventory/v1/offer", json=body)["offerId"]
    if f.get("publish") != "1":
        return jsonify(live=False, ship=ship["name"])
    try:
        j = ebay("POST", "/inventory/v1/offer/" + offer_id + "/publish")
    except Problem as e:
        raise Problem("Saved as a draft, but not live. " + str(e), 502)
    return jsonify(live=True, id=j.get("listingId"), ship=ship["name"])


@app.get("/api/drafts")
def drafts():
    out = []
    j = ebay("GET", "/inventory/v1/inventory_item", params={"limit": 100, "offset": 0})
    for it in j.get("inventoryItems", []):
        if not it.get("sku", "").startswith("SIR-"):
            continue
        o = find_offer(it["sku"])
        if o and o.get("status") != "PUBLISHED":
            p = it.get("product", {})
            out.append({"sku": it["sku"], "title": p.get("title"), "photo": (p.get("imageUrls") or [""])[0],
                        "price": float(o["pricingSummary"]["price"]["value"])})
    return jsonify(drafts=out)


@app.post("/api/publish")
def publish():
    sku = clean_sku((request.get_json(silent=True) or {}).get("sku"))
    o = find_offer(sku)
    if not o:
        raise Problem("Couldn't find that draft.", 404)
    if o.get("status") == "PUBLISHED":
        return jsonify(live=True)
    return jsonify(live=True, id=ebay("POST", "/inventory/v1/offer/" + o["offerId"] + "/publish").get("listingId"))


# ---------- what's live and what sold ----------
NS = "{urn:ebay:apis:eBLBaseComponents}"


def trading(call, inner):
    xml = ('<?xml version="1.0" encoding="utf-8"?><' + call + 'Request xmlns="urn:ebay:apis:eBLBaseComponents">' +
           inner + "</" + call + "Request>")
    r = requests.post("https://api.ebay.com/ws/api.dll", data=xml.encode(), timeout=45, headers={
        "X-EBAY-API-CALL-NAME": call, "X-EBAY-API-SITEID": "0", "Content-Type": "text/xml",
        "X-EBAY-API-COMPATIBILITY-LEVEL": "1193", "X-EBAY-API-IAF-TOKEN": access()})
    try:
        root = ET.fromstring(r.content)
    except ET.ParseError:
        raise Problem("eBay didn't answer properly. Try again.", 502)
    if root.findtext(NS + "Ack") not in ("Success", "Warning"):
        raise Problem("eBay said: " + (root.findtext(".//" + NS + "LongMessage") or "something went wrong"), 502)
    return root


def app_offer(item_id, sku):
    """The offer behind a live listing, or None if it wasn't listed by Sir Lists-a-Lot."""
    if sku:
        skus = [sku] if re.fullmatch(r"[A-Za-z0-9_-]{1,50}", sku) else []
    else:
        j = ebay("GET", "/inventory/v1/inventory_item", params={"limit": 100, "offset": 0})
        skus = [i["sku"] for i in j.get("inventoryItems", []) if i.get("sku")]
    for k in skus:
        o = find_offer(k)
        if o and str((o.get("listing") or {}).get("listingId")) == item_id:
            return o
    return None


@app.post("/api/price")
def change_price():
    j = request.get_json(silent=True) or {}
    item_id, sku = str(j.get("id", "")), str(j.get("sku") or "")
    if not re.fullmatch(r"\d{1,20}", item_id):
        raise Problem("Something went wrong with that listing. Reload and try again.")
    try:
        price = round(float(j.get("price", "")), 2)
    except (TypeError, ValueError):
        price = 0
    if not 0.99 <= price <= 5000:
        raise Problem("The price needs to be between $0.99 and $5,000.")
    value = "%.2f" % price
    o = app_offer(item_id, sku)
    if not o:
        trading("ReviseInventoryStatus", "<InventoryStatus><ItemID>" + item_id + "</ItemID><StartPrice>" + value +
                "</StartPrice></InventoryStatus>")
        return jsonify(price=price, ship=None)
    old = float(o["pricingSummary"]["price"]["value"])
    ship = None
    if (old < 20) != (price < 20):
        item = ebay("GET", "/inventory/v1/inventory_item/" + o["sku"])
        if price >= 20 or item.get("condition") != "LIKE_NEW":  # LIKE_NEW is graded, which always goes by parcel
            ship = ship_policy(price)
    if ship:
        body = {k: v for k, v in o.items() if k not in ("offerId", "status", "listing")}
        body["pricingSummary"] = dict(o["pricingSummary"], price={"value": value, "currency": "USD"})
        body["listingPolicies"] = dict(o["listingPolicies"], fulfillmentPolicyId=ship["fulfillmentPolicyId"])
        ebay("PUT", "/inventory/v1/offer/" + o["offerId"], json=body)
    else:
        r = ebay("POST", "/inventory/v1/bulk_update_price_quantity", ok=(200, 207), json={"requests": [
            {"offers": [{"offerId": o["offerId"], "price": {"value": value, "currency": "USD"}}]}]})
        for a in r.get("responses", []):
            if a.get("statusCode") != 200:
                raise Problem("eBay said: " + " ".join(e.get("message", "") for e in a.get("errors", [])), 502)
    return jsonify(price=price, ship=ship and ship["name"])


@app.get("/api/packs")
def packs_ready():
    return jsonify(ready=os.path.exists(PACK_ZIP))


@app.post("/api/packs")
def swap_packs():
    if not os.path.exists(PACK_ZIP):
        raise Problem("The pack photos aren't in the app. Upload pack_photos.zip to GitHub.", 404)
    done = []
    with zipfile.ZipFile(PACK_ZIP) as z:
        for sku, label, names in PACKS:
            old = ebay("GET", "/inventory/v1/inventory_item/" + sku, missing=True)
            if not old:
                raise Problem("Couldn't find the " + label + " listing.", 404)
            urls = {}
            for n in dict.fromkeys(names):
                with z.open(n) as f:
                    urls[n] = upload(f)
            # eBay replaces the whole record, so everything except the photos goes back as it was.
            item = {k: old[k] for k in ("condition", "conditionDescription", "conditionDescriptors",
                                        "packageWeightAndSize") if old.get(k)}
            item["product"] = dict(old["product"], imageUrls=[urls[n] for n in names])
            item["availability"] = {"shipToLocationAvailability": {
                "quantity": old["availability"]["shipToLocationAvailability"]["quantity"]}}
            ebay("PUT", "/inventory/v1/inventory_item/" + sku, json=item)
            done.append(label)
    return jsonify(done=done)


@app.get("/api/live")
def live():
    root = trading("GetMyeBaySelling", "<ActiveList><Include>true</Include><Pagination><EntriesPerPage>100"
                   "</EntriesPerPage><PageNumber>1</PageNumber></Pagination></ActiveList>")
    out = []
    active = root.find(NS + "ActiveList")
    for it in (active.iter(NS + "Item") if active is not None else []):
        price = it.findtext(NS + "SellingStatus/" + NS + "CurrentPrice") or it.findtext(NS + "BuyItNowPrice") or "0"
        out.append({"id": it.findtext(NS + "ItemID"), "title": it.findtext(NS + "Title"), "price": float(price),
                    "sku": it.findtext(NS + "SKU") or "", "photo": it.findtext(NS + "PictureDetails/" + NS + "GalleryURL") or ""})
    total = active.findtext(NS + "PaginationResult/" + NS + "TotalNumberOfEntries") if active is not None else None
    return jsonify(items=out, total=int(total or len(out)))


@app.get("/api/sales")
def sales():
    out, offset, known = [], 0, set()
    while True:
        j = ebay("GET", "/fulfillment/v1/order",
                 params={"filter": "creationdate:[" + SALES_START + "..]", "limit": 200, "offset": offset})
        for o in j.get("orders", []):
            known.add(o.get("orderId"))
            if (o.get("cancelStatus") or {}).get("cancelState") == "CANCELED" or \
                    o.get("orderPaymentStatus") == "FULLY_REFUNDED":
                continue
            s = o.get("pricingSummary", {})
            v = lambda k: float((s.get(k) or {}).get("value", 0))
            sold = v("priceSubtotal") + v("deliveryCost") - abs(v("priceDiscount")) - abs(v("deliveryDiscount"))
            fee = float((o.get("totalMarketplaceFee") or {}).get("value", 0))
            out.append({"order": o.get("orderId"), "title": ", ".join(i.get("title", "") for i in o.get("lineItems", [])),
                        "date": o.get("creationDate", ""), "sold": round(sold, 2), "fee": round(fee, 2),
                        "kept": round(sold - fee, 2)})
        offset += 200
        if offset >= int(j.get("total", 0)):
            break
    out.sort(key=lambda x: x["date"], reverse=True)
    state, other = "ok", 0
    try:
        costs = label_costs()
    except (Problem, requests.RequestException):
        costs, state = None, "error"
    if costs is None and state == "ok":
        state = "connect"
    by_order = {x["order"]: x for x in out}
    for x in out:
        x["label"] = 0
    for order, cost in costs or []:
        if order in by_order:
            by_order[order]["label"] += cost
        elif not order or order in known:  # a label for a sale from before the start date isn't counted
            other += cost
    for x in out:
        x["label"] = round(x["label"], 2)
        x["kept"] = round(x["kept"] - x["label"], 2)
    total = lambda k: sum(x[k] for x in out)
    return jsonify(sales=out, sold=round(total("sold"), 2), fees=round(total("fee"), 2), labelState=state,
                   labels=round(total("label") + other, 2), otherLabels=round(other, 2),
                   kept=round(total("kept") - other, 2))


if __name__ == "__main__":
    app.run(port=int(os.environ.get("PORT", 5000)))
