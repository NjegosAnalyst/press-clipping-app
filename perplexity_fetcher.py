"""Integracija sa Perplexity Sonar API-jem.

A) Pomeni sa weba: za svaku ključnu riječ iz KEYWORDS pita Perplexity za
   najnovija pominjanja i izvore (citations) upisuje u 'articles' tabelu sa
   channel='perplexity'.
B) Konkurencija: za svaki ski centar iz COMPETITORS pravi kratak izvještaj
   (akcije, cijene skipasa, novosti) i čuva ga u 'competitor_reports'.

Svi pozivi idu kroz call_perplexity(), koja provjerava da li je ključ
postavljen i da li je dnevni limit (PERPLEXITY_MAX_CALLS_PER_DAY) dostignut.
API ključ se nikad ne ispisuje u logove.
"""
import json
import os
from datetime import date, datetime
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv

import db
from config import (
    COMPETITORS,
    KEYWORDS,
    PERPLEXITY_MAX_CALLS_PER_DAY,
    PERPLEXITY_MODEL,
)
from sentiment import analyze_sentiment

load_dotenv()

PERPLEXITY_API_URL = "https://api.perplexity.ai/chat/completions"
LOG_PREFIX = "[press-clipping][perplexity]"


class PerplexityError(Exception):
    """Greška koja se prikazuje korisniku (bez osjetljivih podataka).
    fatal=True znači da nema smisla nastavljati sa ostalim pozivima
    (nema ključa, loš ključ, nema kredita, dnevni limit)."""

    def __init__(self, message, fatal=False):
        super().__init__(message)
        self.fatal = fatal


def _api_key():
    return (os.environ.get("PERPLEXITY_API_KEY") or "").strip()


def is_configured():
    return bool(_api_key())


def _calls_key(day=None):
    return f"perplexity_calls_{(day or date.today()).isoformat()}"


def calls_today():
    return int(db.get_meta(_calls_key(), "0") or 0)


def calls_remaining_today():
    return max(0, PERPLEXITY_MAX_CALLS_PER_DAY - calls_today())


def call_perplexity(prompt, system=None, recency=None):
    """Jedan poziv Perplexity Sonar API-ja. Vraća parsirani JSON odgovor.

    Baca PerplexityError ako ključ nije postavljen, ako je dnevni limit
    dostignut ili ako API vrati grešku."""
    key = _api_key()
    if not key:
        raise PerplexityError("PERPLEXITY_API_KEY nije postavljen u .env - Perplexity je preskočen.", fatal=True)
    if calls_remaining_today() <= 0:
        raise PerplexityError(
            f"Dostignut dnevni limit od {PERPLEXITY_MAX_CALLS_PER_DAY} Perplexity poziva - "
            "pokušajte ponovo sutra.",
            fatal=True,
        )

    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    payload = {"model": PERPLEXITY_MODEL, "messages": messages}
    if recency:
        payload["search_recency_filter"] = recency

    # Poziv se broji prije slanja: i neuspješan zahtjev može biti naplaćen,
    # pa je sigurnije brojati svaki pokušaj.
    db.increment_meta_counter(_calls_key())

    try:
        response = requests.post(
            PERPLEXITY_API_URL,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json=payload,
            timeout=60,
        )
    except requests.RequestException as exc:
        raise PerplexityError(f"Mrežna greška pri pozivu Perplexity API-ja ({type(exc).__name__}).") from None

    if response.status_code == 401:
        raise PerplexityError("Perplexity je odbio ključ (HTTP 401) - provjerite PERPLEXITY_API_KEY.", fatal=True)
    if response.status_code == 402:
        raise PerplexityError("Perplexity nalog nema dovoljno kredita (HTTP 402).", fatal=True)
    if response.status_code == 429:
        raise PerplexityError("Perplexity: previše zahtjeva ili potrošena kvota (HTTP 429).", fatal=True)
    if response.status_code >= 400:
        detail = (response.text or "")[:200].replace("\n", " ")
        raise PerplexityError(f"Perplexity API greška (HTTP {response.status_code}): {detail}")

    try:
        return response.json()
    except ValueError:
        raise PerplexityError("Perplexity je vratio neispravan odgovor (nije JSON).") from None


def _extract_sources(data):
    """Iz odgovora vadi listu izvora [{url, title, date, snippet}] - koristi
    'search_results' (bogatije) kad postoje, inače 'citations' (samo URL)."""
    sources = []
    seen = set()
    for item in data.get("search_results") or []:
        url = (item.get("url") or "").strip()
        if url and url not in seen:
            seen.add(url)
            sources.append(
                {
                    "url": url,
                    "title": (item.get("title") or "").strip(),
                    "date": (item.get("date") or item.get("last_updated") or "").strip(),
                    "snippet": (item.get("snippet") or "").strip(),
                }
            )
    for url in data.get("citations") or []:
        url = (url or "").strip()
        if url and url not in seen:
            seen.add(url)
            sources.append({"url": url, "title": "", "date": "", "snippet": ""})
    return sources


def _domain(url):
    host = urlparse(url).netloc.lower()
    return host[4:] if host.startswith("www.") else host or "web"


def _answer_text(data):
    try:
        return (data["choices"][0]["message"]["content"] or "").strip()
    except (KeyError, IndexError, TypeError):
        return ""


# ---------------------------------------------------------------------------
# A) Pomeni sa weba
# ---------------------------------------------------------------------------

MENTIONS_SYSTEM = (
    "Ti si asistent za press clipping. Tražiš najnovije članke, vijesti i "
    "objave na webu. Odgovaraj kratko, na srpskom jeziku."
)


def _mentions_prompt(term):
    query = term if "jahorin" in term.lower() else f"{term} Jahorina"
    return (
        f'Pronađi najnovije vijesti, članke i objave na webu koje pominju "{query}". '
        "Navedi ukratko o čemu pišu, sa izvorima."
    )


def _mentions_term(source, term):
    """Izvor se prihvata ako naslov/isječak pominje Jahorinu ili traženi
    termin. Ako API nije vratio ni naslov ni isječak, izvor se prihvata jer
    ga je Perplexity citirao kao odgovor na upit o Jahorini."""
    text = f"{source['title']} {source['snippet']}".lower()
    if not text.strip():
        return True
    return "jahorin" in text or term.lower() in text


def check_perplexity(automatic=False):
    """Provjera pomena sa weba preko Perplexity-ja (1 poziv po ključnoj
    riječi iz KEYWORDS). Nikad ne baca izuzetak - vraća dict sa statusom.

    automatic=True (scheduler) se izvršava najviše jednom dnevno."""
    today = date.today().isoformat()
    result = {"status": "ok", "new_articles": 0, "calls": 0, "message": ""}

    if not is_configured():
        result.update(status="skipped", message="PERPLEXITY_API_KEY nije postavljen - Perplexity je preskočen.")
        print(f"{LOG_PREFIX} {result['message']}")
        return result

    if automatic and db.get_meta("perplexity_last_auto_run") == today:
        result.update(status="skipped", message="Automatska Perplexity provjera je već izvršena danas.")
        return result

    found_at = datetime.now().isoformat(sep=" ", timespec="seconds")
    errors = []

    for term in KEYWORDS:
        try:
            data = call_perplexity(_mentions_prompt(term), system=MENTIONS_SYSTEM, recency="week")
            result["calls"] += 1
        except PerplexityError as exc:
            errors.append(str(exc))
            print(f"{LOG_PREFIX} '{term}': {exc}")
            if exc.fatal:
                break
            continue

        for src in _extract_sources(data):
            if not _mentions_term(src, term) or db.link_exists(src["url"]):
                continue
            title = src["title"] or _domain(src["url"])
            added = db.insert_article(
                title=title,
                link=src["url"],
                source=_domain(src["url"]),
                published_date=src["date"],
                snippet=src["snippet"][:200],
                keyword=term,
                found_at=found_at,
                channel="perplexity",
                sentiment=analyze_sentiment(f"{title} {src['snippet']}"),
            )
            if added:
                result["new_articles"] += 1

    if automatic:
        db.set_meta("perplexity_last_auto_run", today)
    db.set_meta("last_check_perplexity", found_at)

    if errors:
        result["status"] = "error" if result["calls"] == 0 else "partial"
        result["message"] = errors[0]
    db.set_meta("last_check_perplexity_status", result["message"] or "ok")
    return result


# ---------------------------------------------------------------------------
# B) Konkurencija
# ---------------------------------------------------------------------------

COMPETITOR_SYSTEM = (
    "Ti si analitičar tržišta ski turizma na Balkanu. Odgovaraj sažeto i "
    "činjenično, na srpskom jeziku (ijekavica). Ne izmišljaj cijene - ako "
    "podatak nije pronađen, to jasno napiši."
)


def current_season():
    today = date.today()
    start = today.year if today.month >= 7 else today.year - 1
    return f"{start}/{start + 1}"


def _competitor_prompt(name):
    return (
        f"Ski centar {name}, zimska sezona {current_season()}. Napiši kratak izvještaj "
        "u tri sekcije sa podnaslovima:\n"
        "1. Akcije i popusti (aktuelne ponude, early booking, paketi)\n"
        "2. Cijene ski pasa (dnevni, višednevni, sezonski - sa valutom)\n"
        "3. Novosti za sezonu (nove žičare, staze, datum otvaranja, događaji)\n"
        "Najviše 2-4 kratke stavke po sekciji."
    )


def research_competitors():
    """Ručno istraživanje konkurencije (1 Perplexity poziv po konkurentu).
    Izvještaji se čuvaju u bazi pod istim run_at datumom/vremenom.
    Nikad ne baca izuzetak - vraća dict sa statusom."""
    if not is_configured():
        return {"status": "skipped", "message": "PERPLEXITY_API_KEY nije postavljen - istraživanje je preskočeno."}

    remaining = calls_remaining_today()
    if remaining < len(COMPETITORS):
        return {
            "status": "skipped",
            "message": (
                f"Za istraživanje treba {len(COMPETITORS)} poziva, a danas je preostalo "
                f"{remaining} od {PERPLEXITY_MAX_CALLS_PER_DAY}. Pokušajte sutra."
            ),
        }

    run_at = datetime.now().isoformat(sep=" ", timespec="seconds")
    ok_count = 0
    first_error = ""

    for name in COMPETITORS:
        try:
            data = call_perplexity(_competitor_prompt(name), system=COMPETITOR_SYSTEM, recency="month")
            sources = [{"url": s["url"], "title": s["title"] or _domain(s["url"])} for s in _extract_sources(data)]
            db.insert_competitor_report(run_at, name, _answer_text(data), json.dumps(sources, ensure_ascii=False))
            ok_count += 1
        except Exception as exc:  # izolovano po konkurentu
            message = str(exc) if isinstance(exc, PerplexityError) else f"Neočekivana greška ({type(exc).__name__})."
            print(f"{LOG_PREFIX} konkurent '{name}': {message}")
            first_error = first_error or message
            db.insert_competitor_report(run_at, name, "", "[]", error=message)
            if getattr(exc, "fatal", False):
                # Ostale konkurente označi kao preskočene bez novih poziva.
                for rest in COMPETITORS[COMPETITORS.index(name) + 1:]:
                    db.insert_competitor_report(run_at, rest, "", "[]", error=f"Preskočeno: {message}")
                break

    status = "ok" if ok_count == len(COMPETITORS) else ("error" if ok_count == 0 else "partial")
    return {"status": status, "run_at": run_at, "ok": ok_count, "message": first_error}
