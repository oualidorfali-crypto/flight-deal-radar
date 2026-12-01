import html
import json
import os
import statistics
from datetime import datetime
import requests

SERPAPI_KEY = os.environ["SERPAPI_KEY"]
TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

HISTORY_FILE = "history.json"
DROP_PERCENT = 0.25       # Alerte si -25 % vs prix médian observé
MIN_HISTORY_POINTS = 5    # Nb de relevés avant d'activer la détection de baisse %

# --- CONFIGURATION DES SCANS (6 requêtes/jour = 180/mois sur 250 gratuites) ---
# travel_duration : 1 = Week-end / 3-4 jours | 2 = 1 semaine | 3 = 2 semaines
# month : 0 = scan automatique sur les 6 prochains mois
SCANS = [
    # Mode Radar Ouvert (toutes destinations)
    {"label": "Nantes (3-4j)",  "origin": "NTE",         "duration": 1, "max_price": 75,  "max_stops": 0},
    {"label": "Nantes (1 sem)", "origin": "NTE",         "duration": 2, "max_price": 110, "max_stops": 1},
    {"label": "Paris (1 sem)",  "origin": "CDG,ORY,BVA", "duration": 2, "max_price": 180, "max_stops": 1},
    {"label": "Paris (2 sem)",  "origin": "CDG,ORY,BVA", "duration": 3, "max_price": 320, "max_stops": 1},

    # Mode Sniper (destinations précises à prix cassé)
    {"label": "Paris -> Dubaï",    "origin": "CDG,ORY", "arrival": "DXB", "duration": 2, "max_price": 260, "max_stops": 1},
    {"label": "Paris -> New York", "origin": "CDG,ORY", "arrival": "JFK", "duration": 2, "max_price": 340, "max_stops": 1},
]

# Seuils personnalisés supplémentaires en mode Radar Ouvert (nom de ville en minuscules)
CUSTOM_CITY_CAPS = {
    "dubaï": 260,
    "new york": 350,
    "marrakech": 80,
    "tokyo": 520,
    "bangkok": 480,
}


def load_history():
    if os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"prices": {}, "alerted": {}}


def save_history(data):
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def send_telegram(message):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    resp = requests.post(url, json=payload, timeout=15)
    resp.raise_for_status()


def fetch_explore(scan):
    params = {
        "engine": "google_travel_explore",
        "departure_id": scan["origin"],
        "month": 0,  # 6 prochains mois
        "travel_duration": scan["duration"],
        "type": 1,   # Aller-retour
        "currency": "EUR",
        "gl": "fr",
        "hl": "fr",
        "api_key": SERPAPI_KEY,
    }
    if "arrival" in scan:
        params["arrival_id"] = scan["arrival"]

    resp = requests.get("https://serpapi.com/search", params=params, timeout=30)
    resp.raise_for_status()
    return resp.json()


def evaluate_and_format(scan, item, history):
    name = item["name"]
    country = item.get("country", "")
    price = item["price"]
    start = item.get("start_date", "?")
    end = item.get("end_date", "?")
    airline = item.get("airline", "Compagnie non précisée")
    stops = item.get("stops")
    link = item.get("link") or "https://www.google.com/travel/flights?hl=fr&curr=EUR"

    route_key = f"{scan['origin']}|{name.lower()}|{scan['duration']}"
    past_prices = history["prices"].setdefault(route_key, [])

    # Calcul de la médiane AVANT d'ajouter le prix du jour
    median_price = statistics.median(past_prices) if len(past_prices) >= MIN_HISTORY_POINTS else None
    past_prices.append(price)
    history["prices"][route_key] = past_prices[-60:]  # Garde les 60 derniers relevés

    # Détermine le seuil applicable
    city_cap = CUSTOM_CITY_CAPS.get(name.lower(), scan["max_price"])
    reasons = []

    if price <= city_cap:
        reasons.append(f"sous le seuil ({city_cap} €)")

    if median_price and price <= median_price * (1 - DROP_PERCENT):
        drop_pct = round((1 - price / median_price) * 100)
        reasons.append(f"-{drop_pct}% vs médiane ({round(median_price)} €)")

    if not reasons:
        return None

    # Anti-spam : n'alerte pas deux fois pour les mêmes dates sauf si le prix baisse encore
    alert_key = f"{scan['origin']}|{name.lower()}|{start}|{end}"
    last_alerted_price = history["alerted"].get(alert_key)
    if last_alerted_price is not None and price >= last_alerted_price:
        return None

    history["alerted"][alert_key] = price

    stops_txt = "Direct" if stops == 0 else (f"{stops} escale(s)" if stops is not None else "")
    loc = f"{name} ({country})" if country else name

    return (
        f"✈️ <b>{html.escape(scan['label'])} → {html.escape(loc)}</b>\n"
        f"💰 <b>{price} € A/R</b> — {html.escape(', '.join(reasons))}\n"
        f"📅 {start} → {end}\n"
        f"🛫 {html.escape(str(airline))} {html.escape(stops_txt)}\n"
        f"🔗 <a href=\"{html.escape(link)}\">Voir sur Google Flights</a>"
    )


def main():
    history = load_history()
    alerts = []

    for scan in SCANS:
        try:
            data = fetch_explore(scan)
        except Exception as e:
            print(f"[ERREUR] {scan['label']}: {e}")
            continue

        if "error" in data:
            print(f"[API] {scan['label']}: {data['error']}")
            continue

        # Cas 1 : Mode Radar Ouvert (liste 'destinations')
        for d in data.get("destinations", []):
            price = d.get("flight_price")
            stops = d.get("number_of_stops")
            if price is None:
                continue
            if stops is not None and stops > scan["max_stops"]:
                continue

            item = {
                "name": d.get("name", "Inconnu"),
                "country": d.get("country", ""),
                "price": int(price),
                "start_date": d.get("start_date", "?"),
                "end_date": d.get("end_date", "?"),
                "airline": d.get("airline", ""),
                "stops": stops,
                "link": d.get("link") or data.get("search_metadata", {}).get("google_travel_explore_url"),
            }
            msg = evaluate_and_format(scan, item, history)
            if msg:
                alerts.append(msg)

        # Cas 2 : Mode Sniper sur une destination précise (liste 'flights')
        for f in data.get("flights", []):
            price = f.get("price")
            stops = f.get("number_of_stops")
            if price is None:
                continue
            if stops is not None and stops > scan["max_stops"]:
                continue

            item = {
                "name": f.get("arrival_airport", {}).get("name", scan.get("arrival", "Cible")),
                "country": "",
                "price": int(price),
                "start_date": data.get("start_date", "?"),
                "end_date": data.get("end_date", "?"),
                "airline": f.get("airline", ""),
                "stops": stops,
                "link": data.get("google_flights_link"),
            }
            msg = evaluate_and_format(scan, item, history)
            if msg:
                alerts.append(msg)

    save_history(history)

    if alerts:
        header = f"🔥 <b>{len(alerts)} offre(s) détectée(s) ({datetime.now().strftime('%d/%m')})</b>\n\n"
        # Découpe par paquets de 5 offres max pour rester sous la limite Telegram
        for i in range(0, len(alerts), 5):
            chunk = "\n\n".join(alerts[i:i + 5])
            send_telegram((header if i == 0 else "") + chunk)
        print(f"{len(alerts)} alerte(s) envoyée(s).")
    else:
        print("Aucune nouvelle pépite aujourd'hui.")


if __name__ == "__main__":
    main()
