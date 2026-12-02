"""Pozadinski (background) poslovi koji periodično provjeravaju izvore.

Svaki posao (RSS, YouTube, Perplexity) je umotan u safe_job() - ako jedan
padne, greška se samo zabilježi u log, a ostali poslovi nastavljaju normalno.
"""
import functools
import traceback

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from config import (
    CHECK_INTERVAL_HOURS,
    DEEP_CHECK_HOUR,
    PERPLEXITY_CHECK_HOUR,
    YOUTUBE_CHECK_INTERVAL_HOURS,
)
from fetcher import check_feeds, check_feeds_deep
from perplexity_fetcher import check_perplexity
from youtube_fetcher import check_youtube

_scheduler = None


def safe_job(name, func, *args, **kwargs):
    """Pokreće posao i hvata svaku grešku, tako da ne utiče na ostale."""
    try:
        return func(*args, **kwargs)
    except Exception as exc:
        print(f"[press-clipping] Posao '{name}' nije uspio: {type(exc).__name__}: {exc}")
        traceback.print_exc()
        return None


def _job(name, func, *args, **kwargs):
    return functools.partial(safe_job, name, func, *args, **kwargs)


def start_scheduler():
    global _scheduler
    if _scheduler is not None:
        return _scheduler

    _scheduler = BackgroundScheduler(daemon=True)
    _scheduler.add_job(
        _job("RSS", check_feeds),
        trigger=IntervalTrigger(hours=CHECK_INTERVAL_HOURS),
        id="rss_check",
        replace_existing=True,
    )
    # YouTube provjera na svoj, rjeđi interval (odvojeno od RSS/Google News
    # provjere) zbog dnevne kvote YouTube Data API-ja.
    _scheduler.add_job(
        _job("YouTube", check_youtube),
        trigger=IntervalTrigger(hours=YOUTUBE_CHECK_INTERVAL_HOURS),
        id="youtube_check",
        replace_existing=True,
    )
    # Duboka provjera (Google News "when:30d") - jednom dnevno, van redovnog
    # intervala, da uhvati članke propuštene u redovnim provjerama.
    _scheduler.add_job(
        _job("RSS duboka", check_feeds_deep),
        trigger=CronTrigger(hour=DEEP_CHECK_HOUR, minute=0),
        id="rss_check_deep",
        replace_existing=True,
    )
    # Perplexity pomeni sa weba - najviše jednom dnevno (check_perplexity sa
    # automatic=True dodatno provjerava da danas već nije izvršena).
    _scheduler.add_job(
        _job("Perplexity", check_perplexity, automatic=True),
        trigger=CronTrigger(hour=PERPLEXITY_CHECK_HOUR, minute=15),
        id="perplexity_check",
        replace_existing=True,
    )
    _scheduler.start()
    return _scheduler
