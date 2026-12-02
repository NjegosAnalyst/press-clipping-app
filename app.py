"""Flask aplikacija za praćenje vijesti (press clipping)."""
import io
import json
import os
import re
from collections import Counter
from datetime import datetime

import openpyxl
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from flask import Flask, jsonify, render_template, request, send_file
from markupsafe import Markup, escape

import db
from config import COMPETITORS, KEYWORDS, KEYWORD_VARIATIONS, PERPLEXITY_MAX_CALLS_PER_DAY
from fetcher import check_feeds
import perplexity_fetcher
from scheduler import safe_job, start_scheduler
from youtube_fetcher import check_youtube

app = Flask(__name__)

CHANNEL_LABELS = {"google_news": "Google News", "rss": "Direktni RSS", "youtube": "YouTube", "perplexity": "Web (Perplexity)"}

# Sentinel vrijednost za opciju "Samo YouTube" u filteru "Izvor" - filtrira po
# kanalu (channel='youtube') umjesto po tačnom nazivu izvora/kanala.
YOUTUBE_SOURCE_FILTER = "__youtube__"

# Kanali koji se smatraju "Vijestima" u brzom filteru tipa sadržaja (pill
# dugmad iznad liste članaka) - sve osim YouTube-a.
NEWS_CHANNELS = ["rss", "google_news"]

SENTIMENT_LABELS = {"positive": "Pozitivno", "negative": "Negativno", "neutral": "Neutralno"}


def channel_label(channel):
    return CHANNEL_LABELS.get(channel, channel)


def sentiment_label(sentiment):
    return SENTIMENT_LABELS.get(sentiment, "Neutralno")


app.jinja_env.globals["channel_label"] = channel_label
app.jinja_env.globals["sentiment_label"] = sentiment_label
app.jinja_env.globals["YOUTUBE_SOURCE_FILTER"] = YOUTUBE_SOURCE_FILTER

# Sve ključne riječi i varijacije iz config.py, bez duplikata, uvijek
# prikazane u filteru bez obzira da li trenutno imaju članaka u bazi.
ALL_KEYWORDS = list(dict.fromkeys(KEYWORDS + KEYWORD_VARIATIONS))


def get_filters():
    return {
        "source": request.args.get("source", "").strip(),
        "keyword": request.args.get("keyword", "").strip(),
        "date_from": request.args.get("date_from", "").strip(),
        "date_to": request.args.get("date_to", "").strip(),
        "sentiment": request.args.get("sentiment", "").strip(),
        "content_type": request.args.get("content_type", "").strip(),
    }


def resolve_channel_filter(filters):
    """Kombinuje "Samo YouTube" opciju iz filtera Izvor i brzi filter tipa
    sadržaja (pill dugmad "Vijesti"/"YouTube") u channel/channel_in
    argumente za db.query_articles."""
    if filters["source"] == YOUTUBE_SOURCE_FILTER or filters["content_type"] == "youtube":
        return "youtube", None
    if filters["content_type"] == "news":
        return None, NEWS_CHANNELS
    if filters["content_type"] == "web":
        return "perplexity", None
    return None, None


@app.route("/")
def index():
    filters = get_filters()
    is_youtube_only = filters["source"] == YOUTUBE_SOURCE_FILTER
    channel_value, channel_in_value = resolve_channel_filter(filters)
    articles = db.query_articles(
        source=None if is_youtube_only else (filters["source"] or None),
        channel=channel_value,
        channel_in=channel_in_value,
        keyword=filters["keyword"] or None,
        date_from=filters["date_from"] or None,
        date_to=filters["date_to"] or None,
        sentiment=filters["sentiment"] or None,
    )

    all_articles = db.query_articles()
    today = datetime.now().strftime("%Y-%m-%d")
    articles_today = sum(
        1 for a in all_articles if (a["published_date"] or "").startswith(today)
    )
    source_counts = Counter(a["source"] for a in all_articles)
    top_source, top_source_count = (
        source_counts.most_common(1)[0] if source_counts else ("—", 0)
    )

    return render_template(
        "index.html",
        articles=articles,
        sources=db.get_distinct_sources(),
        keywords=ALL_KEYWORDS,
        filters=filters,
        last_check=db.get_meta("last_check"),
        last_check_perplexity=db.get_meta("last_check_perplexity"),
        perplexity_configured=perplexity_fetcher.is_configured(),
        total=len(articles),
        total_all=len(all_articles),
        articles_today=articles_today,
        top_source=top_source,
        top_source_count=top_source_count,
        today=today,
    )


@app.route("/trends")
def trends():
    all_articles = db.query_articles()
    return render_template(
        "trends.html",
        total_all=len(all_articles),
        last_check=db.get_meta("last_check"),
    )


@app.route("/api/trends")
def api_trends():
    return jsonify(
        {
            "by_day": db.get_articles_by_day(days=30),
            "top_sources": db.get_top_sources(limit=10),
            "sentiment": db.get_sentiment_distribution(),
            "by_channel": db.get_channel_distribution(),
        }
    )


@app.route("/check-now", methods=["POST"])
def check_now():
    # RSS i YouTube su izolovani - ako jedan padne, drugi se ipak izvrši.
    new_count = 0
    errors = []
    for name, func in (("RSS", check_feeds), ("YouTube", check_youtube)):
        result = safe_job(name, func)
        if result is None:
            errors.append(name)
        else:
            new_count += result
    return jsonify(
        {
            "status": "ok" if not errors else "partial",
            "failed": errors,
            "new_articles": new_count,
            "last_check": db.get_meta("last_check"),
        }
    )


@app.route("/check-perplexity", methods=["POST"])
def check_perplexity_now():
    result = safe_job("Perplexity", perplexity_fetcher.check_perplexity)
    if result is None:
        result = {"status": "error", "new_articles": 0, "message": "Perplexity provjera nije uspjela (vidi log)."}
    result["calls_today"] = perplexity_fetcher.calls_today()
    result["calls_limit"] = PERPLEXITY_MAX_CALLS_PER_DAY
    return jsonify(result)


_CITATION_RE = re.compile(r"\[(\d+)\]")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")


def render_report(summary, sources):
    """Pretvara Perplexity markdown odgovor u siguran HTML: **bold** u
    <strong>, '#' naslove u podebljane redove, a oznake [n] u linkove na
    odgovarajući izvor."""
    text = str(escape(summary or ""))
    text = re.sub(r"(?m)^#{1,6}\s*(.+)$", r"<strong>\1</strong>", text)
    text = _BOLD_RE.sub(r"<strong>\1</strong>", text)

    def link(match):
        idx = int(match.group(1)) - 1
        if 0 <= idx < len(sources):
            url = escape(sources[idx]["url"])
            return f'<a class="cite" href="{url}" target="_blank" rel="noopener noreferrer">[{idx + 1}]</a>'
        return match.group(0)

    return Markup(_CITATION_RE.sub(link, text))


@app.route("/konkurencija")
def competitors():
    runs = db.get_competitor_runs()
    selected_run = request.args.get("run") or (runs[0]["run_at"] if runs else None)
    reports = []
    if selected_run:
        for row in db.get_competitor_reports(selected_run):
            try:
                sources = json.loads(row["sources"] or "[]")
            except ValueError:
                sources = []
            reports.append(
                {
                    "competitor": row["competitor"],
                    "html": render_report(row["summary"], sources),
                    "sources": sources,
                    "error": row["error"],
                }
            )
    return render_template(
        "competitors.html",
        runs=runs,
        selected_run=selected_run,
        reports=reports,
        competitors=COMPETITORS,
        total_all=len(db.query_articles()),
        perplexity_configured=perplexity_fetcher.is_configured(),
        calls_today=perplexity_fetcher.calls_today(),
        calls_limit=PERPLEXITY_MAX_CALLS_PER_DAY,
    )


@app.route("/konkurencija/istrazi", methods=["POST"])
def competitors_research():
    result = safe_job("Konkurencija", perplexity_fetcher.research_competitors)
    if result is None:
        result = {"status": "error", "message": "Istraživanje nije uspjelo (vidi log)."}
    return jsonify(result)


@app.route("/export")
def export_excel():
    filters = get_filters()
    is_youtube_only = filters["source"] == YOUTUBE_SOURCE_FILTER
    channel_value, channel_in_value = resolve_channel_filter(filters)
    articles = db.query_articles(
        source=None if is_youtube_only else (filters["source"] or None),
        channel=channel_value,
        channel_in=channel_in_value,
        keyword=filters["keyword"] or None,
        date_from=filters["date_from"] or None,
        date_to=filters["date_to"] or None,
        sentiment=filters["sentiment"] or None,
    )

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Press clipping"

    headers = ["Naslov", "Izvor", "Datum objave", "Ključna riječ", "Kanal", "Sentiment", "Isječak teksta", "Link"]
    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        ws.cell(row=1, column=col_idx).font = Font(bold=True)

    for article in articles:
        ws.append(
            [
                article["title"],
                article["source"],
                article["published_date"],
                article["keyword"],
                channel_label(article["channel"]),
                sentiment_label(article["sentiment"]),
                article["snippet"],
                article["link"],
            ]
        )

    widths = [45, 20, 20, 22, 16, 14, 55, 45]
    for i, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width

    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)

    filename = f"press_clipping_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
    return send_file(
        buffer,
        as_attachment=True,
        download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


if __name__ == "__main__":
    db.init_db()
    # Railway (i drugi PaaS) dodjeljuju port kroz PORT env varijablu i tada
    # želimo produkcijski način rada (bez debug reloadera). Lokalno, kad PORT
    # nije postavljen, ostajemo u debug modu kao i do sad.
    PORT = int(os.environ.get("PORT", 5000))
    DEBUG_MODE = os.environ.get("PORT") is None
    # Sa Flask reloaderom (debug=True) ovaj fajl se učita dva puta - scheduler
    # pokrećemo samo u procesu koji zaista opslužuje zahtjeve.
    if os.environ.get("WERKZEUG_RUN_MAIN") == "true" or not DEBUG_MODE:
        start_scheduler()
    app.run(debug=DEBUG_MODE, host="0.0.0.0", port=PORT)
