from __future__ import annotations

import calendar
import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Iterable, Sequence

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError

from app.archive import intelligence_queries as query_domains
from app.archive.broadcast_dates import coverage_for_range, load_day_index, refresh_broadcast_dates
from app.archive.entity_sql import LABEL_FAMILY
from app.archive.intelligence_facets import attach_archive_facets
from app.archive.public_labels import PUBLIC_ASSIGNMENT, PUBLIC_LABEL, PUBLIC_LEGACY_MENTION
from app.archive.query_support import execute as _safe_execute
from app.archive.query_support import execute_many as _safe_execute_many
from app.archive.query_support import query_mappings as _safe_mappings
from app.archive.query_support import query_stream as _safe_stream
from app.archive.repository import ARCHIVE_VIDEO_FILTER_SQL, archive_repository
from app.archive.video_metadata_repository import get_video_metadata_map
from app.exceptions import ValidationError
from app.schemas import (
    ArchiveEvidenceMoment,
    ArchiveIntelligenceResponse,
    ArchiveNamedPeriod,
    ArchiveNamedPeriodAdminListResponse,
    ArchiveNamedPeriodAdminResponse,
    ArchiveNamedPeriodCreate,
    ArchiveNamedPeriodUpdate,
    ArchivePeriodIntelligence,
    ArchivePeriodOption,
    ArchivePeriodOptionsResponse,
    ArchiveTopicCard,
    ArchiveTrendingSearch,
    PeriodCoverage,
    VideoInfo,
)
from app.settings import settings

alias_matches_text = query_domains.alias_matches_text
slugify_topic = query_domains.slugify_topic
_as_date = query_domains.as_date
_coerce_datetime = query_domains.coerce_datetime
_month_bounds = query_domains.month_bounds
_period_key = query_domains.period_key
_period_label = query_domains.period_label
_period_start = query_domains.period_start
_utc_now = query_domains.utc_now
_week_bounds = query_domains.week_bounds
_within_period_range = query_domains.within_period_range


@dataclass(frozen=True)
class SeedTopic:
    slug: str
    label: str
    aliases: tuple[str, ...]


SEED_TOPICS: tuple[SeedTopic, ...] = (
    SeedTopic("ice", "ICE", ("ice",)),
    SeedTopic("gaza", "Gaza", ("gaza",)),
    SeedTopic("trump", "Trump", ("trump",)),
    SeedTopic("dsa", "DSA", ("dsa",)),
    SeedTopic("epstein", "Epstein", ("epstein",)),
    SeedTopic("new-jersey", "New Jersey", ("new jersey",)),
)

AUTO_TOPIC_STOP_TERMS = {
    "hasan",
    "hasanabi",
    "hassan",
    "abi",
    "vod",
    "vods",
    "stream",
    "streams",
    "twitch",
    "youtube",
}


def _is_junk_topic_label(value: str) -> bool:
    # The labeling package imports this repository for alias boundary matching,
    # so load its normalization rule lazily after this module is initialized.
    from app.archive.labeling.normalization import is_junk_phrase

    return is_junk_phrase(value)


CURATED_NAMED_PERIODS: tuple[dict[str, object], ...] = (
    {
        "slug": "2020-election-leadup",
        "label": "Election 2020 Leadup",
        "kind": "leadup",
        "date_from": date(2020, 10, 22),
        "date_to": date(2020, 11, 2),
        "description": "The final stretch of the 2020 U.S. presidential campaign",
    },
    {
        "slug": "2020-election-week",
        "label": "Election Week 2020",
        "kind": "event",
        "date_from": date(2020, 11, 2),
        "date_to": date(2020, 11, 8),
        "description": "Election night, vote counting, and the presidential result",
    },
    {
        "slug": "2020-election-day",
        "label": "Election Day 2020",
        "kind": "date",
        "date_from": date(2020, 11, 2),
        "date_to": date(2020, 11, 4),
        "description": "Hasan's 2020 U.S. election coverage",
    },
    {
        "slug": "2020-election-fallout",
        "label": "Election 2020 Fallout",
        "kind": "fallout",
        "date_from": date(2020, 11, 9),
        "date_to": date(2020, 12, 14),
        "description": "The transition, election challenges, and post-election reaction",
    },
    {
        "slug": "january-6-leadup",
        "label": "January 6 Leadup",
        "kind": "leadup",
        "date_from": date(2020, 12, 14),
        "date_to": date(2021, 1, 5),
        "description": "The electoral-count challenge and organizing before January 6",
    },
    {
        "slug": "january-6-capitol-attack",
        "label": "January 6 Capitol Attack",
        "kind": "event",
        "date_from": date(2021, 1, 5),
        "date_to": date(2021, 1, 10),
        "description": "The attack on the U.S. Capitol and immediate coverage",
    },
    {
        "slug": "january-6-2021",
        "label": "January 6, 2021",
        "kind": "date",
        "date_from": date(2021, 1, 5),
        "date_to": date(2021, 1, 7),
        "description": "The Capitol attack as it unfolded on stream",
    },
    {
        "slug": "january-6-fallout",
        "label": "January 6 Fallout",
        "kind": "fallout",
        "date_from": date(2021, 1, 7),
        "date_to": date(2021, 2, 13),
        "description": "Impeachment, arrests, investigations, and political fallout after January 6",
    },
    {
        "slug": "gamestop-saga",
        "label": "GameStop Saga",
        "kind": "event",
        "date_from": date(2021, 1, 25),
        "date_to": date(2021, 2, 5),
        "description": "WallStreetBets, GameStop, Robinhood, and the retail-trading surge",
    },
    {
        "slug": "israel-palestine-may-2021",
        "label": "Israel-Palestine: May 2021",
        "kind": "event",
        "date_from": date(2021, 5, 10),
        "date_to": date(2021, 5, 21),
        "description": "Coverage of the May 2021 escalation in Israel and Palestine",
    },
    {
        "slug": "afghanistan-withdrawal-2021",
        "label": "Afghanistan Withdrawal",
        "kind": "event",
        "date_from": date(2021, 8, 15),
        "date_to": date(2021, 8, 31),
        "description": "The fall of Kabul and the final U.S. withdrawal from Afghanistan",
    },
    {
        "slug": "2026-midterms-leadup",
        "label": "2026 Midterms Leadup",
        "kind": "leadup",
        "date_from": date(2026, 10, 1),
        "date_to": date(2026, 11, 3),
        "description": "Leadup to the 2026 U.S. midterms",
    },
    {
        "slug": "2024-election-leadup",
        "label": "Election 2024 Leadup",
        "kind": "leadup",
        "date_from": date(2024, 10, 1),
        "date_to": date(2024, 11, 5),
        "description": "The run-up to the 2024 U.S. election",
    },
    {
        "slug": "2024-election",
        "label": "Election 2024",
        "kind": "event",
        "date_from": date(2024, 1, 1),
        "date_to": date(2024, 11, 6),
        "description": "2024 U.S. election cycle and election day coverage",
    },
    {
        "slug": "2024-election-fallout",
        "label": "Election 2024 Fallout",
        "kind": "fallout",
        "date_from": date(2024, 11, 6),
        "date_to": date(2024, 12, 31),
        "description": "Post-election coverage and reactions",
    },
    {
        "slug": "dobbs-leadup",
        "label": "Dobbs Decision Leadup",
        "kind": "leadup",
        "date_from": date(2022, 5, 2),
        "date_to": date(2022, 6, 23),
        "description": "The leaked Dobbs draft and leadup to the end of Roe v. Wade",
    },
    {
        "slug": "dobbs-decision",
        "label": "Dobbs Decision",
        "kind": "event",
        "date_from": date(2022, 6, 23),
        "date_to": date(2022, 7, 1),
        "description": "The Supreme Court decision overturning Roe v. Wade",
    },
    {
        "slug": "dobbs-june-24-2022",
        "label": "June 24, 2022: Dobbs",
        "kind": "date",
        "date_from": date(2022, 6, 23),
        "date_to": date(2022, 6, 25),
        "description": "The day the Supreme Court overturned Roe v. Wade",
    },
    {
        "slug": "dobbs-fallout",
        "label": "Dobbs Fallout",
        "kind": "fallout",
        "date_from": date(2022, 6, 25),
        "date_to": date(2022, 7, 31),
        "description": "Protests, state abortion bans, and political fallout after Dobbs",
    },
    {
        "slug": "2022-midterms-leadup",
        "label": "2022 Midterms Leadup",
        "kind": "leadup",
        "date_from": date(2022, 10, 1),
        "date_to": date(2022, 11, 7),
        "description": "Campaign coverage in the final weeks before the 2022 U.S. midterms",
    },
    {
        "slug": "2022-midterms",
        "label": "2022 Midterms",
        "kind": "event",
        "date_from": date(2022, 11, 7),
        "date_to": date(2022, 11, 10),
        "description": "Election-night and immediate 2022 U.S. midterm coverage",
    },
    {
        "slug": "2022-midterms-fallout",
        "label": "2022 Midterms Fallout",
        "kind": "fallout",
        "date_from": date(2022, 11, 9),
        "date_to": date(2022, 12, 6),
        "description": "Results, recounts, runoff coverage, and post-midterm analysis",
    },
    {
        "slug": "october-7",
        "label": "October 7",
        "kind": "date",
        "date_from": date(2023, 10, 7),
        "date_to": date(2023, 10, 14),
        "description": "October 7 attacks and immediate aftermath",
    },
    {
        "slug": "october-7-fallout",
        "label": "October 7 Fallout",
        "kind": "fallout",
        "date_from": date(2023, 10, 15),
        "date_to": date(2023, 12, 31),
        "description": "Longer aftermath of October 7",
    },
    {
        "slug": "gaza-campus-protests-2024",
        "label": "Gaza Campus Protests",
        "kind": "event",
        "date_from": date(2024, 4, 17),
        "date_to": date(2024, 5, 31),
        "description": "Campus encampments, police responses, and pro-Palestinian student protests",
    },
    {
        "slug": "trump-assassination-attempt-2024",
        "label": "Trump Assassination Attempt",
        "kind": "event",
        "date_from": date(2024, 7, 12),
        "date_to": date(2024, 7, 16),
        "description": "The Butler rally shooting and immediate political response",
    },
    {
        "slug": "july-13-2024",
        "label": "July 13, 2024",
        "kind": "date",
        "date_from": date(2024, 7, 12),
        "date_to": date(2024, 7, 14),
        "description": "The assassination attempt at Donald Trump's Butler rally",
    },
    {
        "slug": "trump-assassination-attempt-fallout",
        "label": "Trump Assassination Attempt Fallout",
        "kind": "fallout",
        "date_from": date(2024, 7, 14),
        "date_to": date(2024, 7, 31),
        "description": "Convention coverage, investigations, and reaction after the Butler shooting",
    },
    {
        "slug": "dnc-2024",
        "label": "Democratic National Convention 2024",
        "kind": "event",
        "date_from": date(2024, 8, 18),
        "date_to": date(2024, 8, 23),
        "description": "Hasan's coverage from the 2024 Democratic National Convention in Chicago",
    },
    {
        "slug": "2024-election-day",
        "label": "Election Day 2024",
        "kind": "date",
        "date_from": date(2024, 11, 4),
        "date_to": date(2024, 11, 6),
        "description": "Hasan's 2024 U.S. election-day coverage",
    },
    {
        "slug": "2025-inauguration",
        "label": "2025 Presidential Inauguration",
        "kind": "event",
        "date_from": date(2025, 1, 19),
        "date_to": date(2025, 1, 22),
        "description": "Donald Trump's second inauguration and immediate executive actions",
    },
    {
        "slug": "january-20-2025",
        "label": "January 20, 2025",
        "kind": "date",
        "date_from": date(2025, 1, 19),
        "date_to": date(2025, 1, 21),
        "description": "Inauguration Day 2025",
    },
    {
        "slug": "la-protests-2025",
        "label": "Los Angeles Protests 2025",
        "kind": "event",
        "date_from": date(2025, 6, 6),
        "date_to": date(2025, 6, 15),
        "description": "Immigration raids, protests, and federal response in Los Angeles",
    },
    {
        "slug": "nyc-mayoral-primary-2025",
        "label": "NYC Mayoral Primary 2025",
        "kind": "event",
        "date_from": date(2025, 6, 23),
        "date_to": date(2025, 6, 25),
        "description": "The New York City Democratic mayoral primary and Zohran Mamdani's victory",
    },
    {
        "slug": "may-day",
        "label": "May Day",
        "kind": "holiday",
        "date_from": date(1970, 5, 1),
        "date_to": date(1970, 5, 1),
        "recurring_month": 5,
        "recurring_day": 1,
        "description": "May Day streams across every archive year",
    },
    {
        "slug": "new-year",
        "label": "New Year",
        "kind": "holiday",
        "date_from": date(1970, 1, 1),
        "date_to": date(1970, 1, 1),
        "recurring_month": 1,
        "recurring_day": 1,
        "description": "New Year's Day streams across every archive year",
    },
    {
        "slug": "christmas",
        "label": "Christmas",
        "kind": "holiday",
        "date_from": date(1970, 12, 25),
        "date_to": date(1970, 12, 25),
        "recurring_month": 12,
        "recurring_day": 25,
        "description": "Christmas streams across every archive year",
    },
    {
        "slug": "april-fools-day",
        "label": "April Fools' Day",
        "kind": "holiday",
        "date_from": date(1970, 4, 1),
        "date_to": date(1970, 4, 1),
        "recurring_month": 4,
        "recurring_day": 1,
        "description": "April Fools' Day streams across every archive year",
    },
    {
        "slug": "juneteenth",
        "label": "Juneteenth",
        "kind": "holiday",
        "date_from": date(1970, 6, 19),
        "date_to": date(1970, 6, 19),
        "recurring_month": 6,
        "recurring_day": 19,
        "description": "Juneteenth streams and political coverage across every archive year",
    },
    {
        "slug": "independence-day",
        "label": "Independence Day",
        "kind": "holiday",
        "date_from": date(1970, 7, 4),
        "date_to": date(1970, 7, 4),
        "recurring_month": 7,
        "recurring_day": 4,
        "description": "July 4 streams across every archive year",
    },
    {
        "slug": "halloween",
        "label": "Halloween",
        "kind": "holiday",
        "date_from": date(1970, 10, 31),
        "date_to": date(1970, 10, 31),
        "recurring_month": 10,
        "recurring_day": 31,
        "description": "Halloween streams across every archive year",
    },
    {
        "slug": "new-years-eve",
        "label": "New Year's Eve",
        "kind": "holiday",
        "date_from": date(1970, 12, 31),
        "date_to": date(1970, 12, 31),
        "recurring_month": 12,
        "recurring_day": 31,
        "description": "New Year's Eve streams across every archive year",
    },
    {
        "slug": "russia-ukraine-invasion-leadup",
        "label": "Russia-Ukraine Invasion Leadup",
        "kind": "leadup",
        "date_from": date(2021, 11, 1),
        "date_to": date(2022, 2, 23),
        "description": "Days leading into the Russian invasion of Ukraine",
    },
    {
        "slug": "russia-ukraine-invasion",
        "label": "Russia-Ukraine Invasion",
        "kind": "event",
        "date_from": date(2022, 2, 24),
        "date_to": date(2022, 3, 31),
        "description": "The Russian invasion of Ukraine and immediate coverage",
    },
    {
        "slug": "russia-ukraine-invasion-fallout",
        "label": "Russia-Ukraine Invasion Fallout",
        "kind": "fallout",
        "date_from": date(2022, 2, 24),
        "date_to": date(2022, 12, 31),
        "description": "Longer aftermath of the Russian invasion of Ukraine",
    },
    {
        "slug": "september-11",
        "label": "September 11",
        "kind": "anniversary",
        "date_from": date(1970, 9, 11),
        "date_to": date(1970, 9, 11),
        "recurring_month": 9,
        "recurring_day": 11,
        "description": "September 11 streams across every archive year",
    },
    {
        "slug": "august-21",
        "label": "August 21",
        "kind": "anniversary",
        "date_from": date(1970, 8, 21),
        "date_to": date(1970, 8, 21),
        "recurring_month": 8,
        "recurring_day": 21,
        "description": "August 21 streams across every archive year",
    },
    {
        "slug": "january-6-anniversary",
        "label": "January 6 Anniversary",
        "kind": "anniversary",
        "date_from": date(1970, 1, 6),
        "date_to": date(1970, 1, 6),
        "recurring_month": 1,
        "recurring_day": 6,
        "description": "January 6 anniversary coverage across every archive year",
    },
    {
        "slug": "ukraine-invasion-anniversary",
        "label": "Ukraine Invasion Anniversary",
        "kind": "anniversary",
        "date_from": date(1970, 2, 24),
        "date_to": date(1970, 2, 24),
        "recurring_month": 2,
        "recurring_day": 24,
        "description": "Anniversary coverage of Russia's full-scale invasion of Ukraine",
    },
    {
        "slug": "george-floyd-anniversary",
        "label": "George Floyd Anniversary",
        "kind": "anniversary",
        "date_from": date(1970, 5, 25),
        "date_to": date(1970, 5, 25),
        "recurring_month": 5,
        "recurring_day": 25,
        "description": "George Floyd anniversary and racial-justice coverage across archive years",
    },
    {
        "slug": "dobbs-anniversary",
        "label": "Dobbs Anniversary",
        "kind": "anniversary",
        "date_from": date(1970, 6, 24),
        "date_to": date(1970, 6, 24),
        "recurring_month": 6,
        "recurring_day": 24,
        "description": "Anniversary coverage of the decision overturning Roe v. Wade",
    },
    {
        "slug": "trump-assassination-attempt-anniversary",
        "label": "Trump Assassination Attempt Anniversary",
        "kind": "anniversary",
        "date_from": date(1970, 7, 13),
        "date_to": date(1970, 7, 13),
        "recurring_month": 7,
        "recurring_day": 13,
        "description": "Anniversary coverage of the July 13 Butler rally shooting",
    },
    {
        "slug": "october-7-anniversary",
        "label": "October 7 Anniversary",
        "kind": "anniversary",
        "date_from": date(1970, 10, 7),
        "date_to": date(1970, 10, 7),
        "recurring_month": 10,
        "recurring_day": 7,
        "description": "October 7 anniversary coverage across every archive year",
    },
)

RETIRED_NAMED_PERIOD_SLUGS: tuple[str, ...] = (
    "october-7-leadup",
    "2023-labor-day",
    "2024-may-day",
    "2025-new-year",
    "2026-new-year",
    "thanksgiving-2025",
    "christmas-2025",
)

RETIRED_NAMED_PERIOD_PATTERNS: tuple[str, ...] = (r"^[0-9]{4}-august-21$",)


def _safe_video_metadata_map(db, video_ids: Sequence[object], published_only: bool = True):
    try:
        with db.begin_nested():
            return get_video_metadata_map(db, list(video_ids), published_only=published_only)
    except (OperationalError, ProgrammingError, AssertionError):
        return {str(video_id): {"people": [], "tags": []} for video_id in video_ids}


def _attach_video_metadata(rows: Iterable[dict], metadata_map: dict[str, dict[str, list[dict]]]) -> None:
    for row in rows:
        metadata = metadata_map.get(str(row["video_id"]), {"people": [], "tags": []})
        row["people"] = metadata.get("people", [])
        row["tags"] = metadata.get("tags", [])


def _in_clause(prefix: str, values: Sequence[object]) -> tuple[str, dict[str, object]]:
    params: dict[str, object] = {}
    placeholders: list[str] = []
    for idx, value in enumerate(values):
        key = f"{prefix}_{idx}"
        placeholders.append(f":{key}")
        params[key] = value
    return ", ".join(placeholders), params


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, str):
        try:
            loaded = json.loads(value)
        except json.JSONDecodeError:
            return []
        return loaded if isinstance(loaded, list) else [loaded]
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return [value]


def _coverage_model(value) -> PeriodCoverage | None:
    if isinstance(value, str):
        value = json.loads(value)
    return PeriodCoverage.model_validate(value) if value else None


def _coverage_json(coverage: dict | None) -> str | None:
    if coverage is None:
        return None
    return json.dumps({**coverage, "missing_dates": [day.isoformat() for day in coverage["missing_dates"]]})


def _period_key_coverage(day_index, period: str, granularity: str) -> PeriodCoverage | None:
    start = _period_start(period, granularity)
    end = query_domains.periods.period_end(period, granularity)
    if start is None or end is None:
        return None
    coverage = coverage_for_range(day_index, start.date(), end)
    return PeriodCoverage.model_validate(coverage) if coverage else None


def _broadcast_at(value: date | None) -> datetime | None:
    """Midnight UTC of a broadcast date, matching BROADCAST_AT_SQL."""

    return _coerce_datetime(value) if value is not None else None


def _seed_today() -> date:
    return date.today()


def _named_period_option_row(row) -> ArchivePeriodOption:
    return ArchivePeriodOption(
        slug=row["slug"],
        label=row["label"],
        kind=row["kind"],
        date_from=row["date_from"],
        date_to=row["date_to"],
        description=row.get("description"),
        recurring_month=row.get("recurring_month"),
        recurring_day=row.get("recurring_day"),
        video_count=int(row.get("video_count") or 0),
        total_duration_seconds=int(row.get("total_duration_seconds") or 0),
        coverage=_coverage_model(row.get("coverage")),
    )


def _named_period_model_row(row) -> ArchiveNamedPeriod:
    return ArchiveNamedPeriod(
        slug=row["slug"],
        label=row["label"],
        kind=row["kind"],
        date_from=row["date_from"],
        date_to=row["date_to"],
        description=row.get("description"),
        status=row.get("status") or "published",
        sort_order=int(row.get("sort_order") or 0),
        recurring_month=row.get("recurring_month"),
        recurring_day=row.get("recurring_day"),
        video_count=int(row.get("video_count") or 0),
        total_duration_seconds=int(row.get("total_duration_seconds") or 0),
        summary=row.get("summary") or "",
    )


def _named_period_admin_model_row(row) -> ArchiveNamedPeriodAdminResponse:
    return ArchiveNamedPeriodAdminResponse(
        id=row["id"],
        slug=row["slug"],
        label=row["label"],
        kind=row["kind"],
        date_from=row["date_from"],
        date_to=row["date_to"],
        description=row.get("description"),
        status=row.get("status") or "published",
        sort_order=int(row.get("sort_order") or 0),
        recurring_month=row.get("recurring_month"),
        recurring_day=row.get("recurring_day"),
        video_count=int(row.get("video_count") or 0),
        total_duration_seconds=int(row.get("total_duration_seconds") or 0),
        summary=row.get("summary") or "",
        calculated_at=row.get("calculated_at"),
    )


def _named_period_admin_rows(
    db, *, where_sql: str = "", params: dict[str, object] | None = None, limit: int | None = None, offset: int = 0
):
    sql_limit = ""
    sql_params: dict[str, object] = {}
    if params:
        sql_params.update(params)
    if limit is not None:
        sql_limit = " LIMIT :limit OFFSET :offset"
        sql_params["offset"] = offset
        sql_params["limit"] = limit
    rows = _safe_mappings(
        db,
        f"""
        SELECT
            p.id,
            p.slug,
            p.label,
            p.kind,
            p.date_from,
            p.date_to,
            p.description,
            p.status,
            p.sort_order,
            p.recurring_month,
            p.recurring_day,
            COALESCE(s.video_count, 0) AS video_count,
            COALESCE(s.total_duration_seconds, 0) AS total_duration_seconds,
            COALESCE(s.summary, '') AS summary,
            s.calculated_at
        FROM archive_named_periods p
        LEFT JOIN archive_named_period_stats s ON s.period_id = p.id
        {where_sql}
        ORDER BY p.sort_order DESC, p.date_from DESC, p.date_to DESC, p.slug ASC
        {sql_limit}
        """,
        sql_params,
    )
    return rows


def _named_period_admin_row_by_slug(db, period_slug: str):
    rows = _named_period_admin_rows(
        db, where_sql="WHERE p.slug = :period_slug", params={"period_slug": period_slug}, limit=1
    )
    return rows[0] if rows else None


def _named_period_admin_row_by_id(db, period_id):
    rows = _named_period_admin_rows(db, where_sql="WHERE p.id = :period_id", params={"period_id": period_id}, limit=1)
    return rows[0] if rows else None


def _named_period_evidence_rows(rows: Iterable[dict], topic_label: str, limit: int) -> list[dict]:
    return _public_topic_evidence_rows(rows, topic_label, limit)


def _rows_to_video_infos(rows: Iterable[dict], limit: int | None = None) -> list[VideoInfo]:
    videos: list[VideoInfo] = []
    seen: set[str] = set()
    for row in rows:
        video_id = str(row["video_id"])
        if video_id in seen:
            continue
        seen.add(video_id)
        videos.append(_video_from_row(row))
        if limit is not None and len(videos) >= limit:
            break
    return videos


def _video_row_to_public_payload(row) -> dict:
    video = _video_from_row(row)
    payload = video.model_dump(mode="json")
    payload["video_id"] = payload.pop("id")
    return payload


def _evidence_row_to_public_payload(row, *, topic: str | None = None) -> dict:
    return {
        "video": _video_from_row(row).model_dump(mode="json"),
        "start_ms": int(row["start_ms"] or 0),
        "end_ms": int(row["end_ms"] or 0),
        "snippet": row["snippet"],
        "topic": topic,
    }


def _named_period_public_option(option: ArchivePeriodOption) -> ArchivePeriodOption:
    return option


def _video_from_row(row) -> VideoInfo:
    return VideoInfo(
        id=row["video_id"],
        youtube_id=row["youtube_id"],
        title=row["title"],
        duration_seconds=row["duration_seconds"],
        state=row.get("state"),
        caption_ingest_state=row.get("caption_ingest_state"),
        diarization_state=row.get("diarization_state"),
        uploaded_at=row.get("uploaded_at"),
        broadcast_date=row.get("broadcast_date"),
        broadcast_date_source=row.get("broadcast_date_source"),
        broadcast_kind=row.get("broadcast_kind") or "vod",
        created_at=row.get("created_at"),
        updated_at=row.get("updated_at"),
        channel_name=row.get("channel_name"),
        language=row.get("language"),
        category=row.get("category"),
        has_whisper_transcript=bool(row.get("has_whisper_transcript")),
        has_youtube_transcript=bool(row.get("has_youtube_transcript")),
        people=list(row.get("people") or []),
        tags=list(row.get("tags") or []),
    )


def _evidence_from_row(row, *, topic: str | None = None) -> ArchiveEvidenceMoment:
    return ArchiveEvidenceMoment(
        video=_video_from_row(row),
        start_ms=int(row["start_ms"] or 0),
        end_ms=int(row["end_ms"] or 0),
        snippet=row["snippet"],
        topic=topic,
    )


def _public_topic_evidence_rows(rows: Iterable[dict], topic_label: str, limit: int) -> list[dict]:
    """Return public citation rows that visibly contain the displayed topic.

    Topic stats may use aliases for recall, but public citations should not look
    unrelated. If the card says "Gaza", its cited snippets need to contain
    "Gaza" rather than only an alias like "Israel".
    """
    matches = [row for row in rows if alias_matches_text(topic_label, row.get("snippet") or "")]
    return matches[:limit]


def _get_topics(db, topic_slug: str | None = None):
    params: dict[str, object] = {}
    where_parts = ["t.status = 'published'"]
    if topic_slug:
        where_parts.append("t.slug = :topic_slug")
        params["topic_slug"] = topic_slug
    where_sql = "WHERE " + " AND ".join(where_parts)

    rows = _safe_mappings(
        db,
        f"""
        SELECT
            t.id, t.slug, t.label, t.description, t.source, t.status, t.is_editable,
            COALESCE(
                json_agg(
                    json_build_object('alias', a.alias, 'weight', a.weight)
                    ORDER BY a.weight DESC, a.alias ASC
                ) FILTER (WHERE a.id IS NOT NULL),
                '[]'::json
            ) AS aliases
        FROM archive_topics t
        LEFT JOIN archive_topic_aliases a ON a.topic_id = t.id
            AND (t.source <> 'seed' OR lower(a.alias) = lower(t.label))
        {where_sql}
        GROUP BY t.id
        ORDER BY t.label ASC
        """,
        params,
    )
    return rows


def _table_has_rows(db, table_name: str) -> bool:
    try:
        row = db.execute(text(f"SELECT 1 FROM {table_name} LIMIT 1")).first()
        return row is not None
    except (OperationalError, ProgrammingError):
        db.rollback()
        return False


def seed_archive_topics(db):
    inserted = 0
    updated = 0
    for seed in (SEED_TOPICS if settings.ARCHIVE_EDITORIAL_PRESET == "hasanara" else ()):
        result = _safe_execute(
            db,
            """
            INSERT INTO archive_topics (slug, label, description, source, status, is_editable, created_at, updated_at)
            VALUES (:slug, :label, NULL, 'hybrid', 'published', true, now(), now())
            ON CONFLICT (slug) DO UPDATE SET
                label = EXCLUDED.label,
                source = 'hybrid',
                status = 'published',
                is_editable = true,
                updated_at = now()
            """,
            {"slug": seed.slug, "label": seed.label},
        )
        if result is None:
            continue
        inserted += 1
        for alias in dict.fromkeys(seed.aliases):
            _safe_execute(
                db,
                """
                INSERT INTO archive_topic_aliases (topic_id, alias, weight, created_at)
                SELECT id, :alias, 1, now() FROM archive_topics WHERE slug = :slug
                ON CONFLICT DO NOTHING
                """,
                {"slug": seed.slug, "alias": alias},
            )
        updated += 1
    return {"topics": inserted, "aliases": updated}


def _shift_years(value: date, years: int) -> date:
    try:
        return value.replace(year=value.year - years)
    except ValueError:
        return value.replace(year=value.year - years, day=28)


def _named_period_records_from_videos(db, years_back: int | None) -> list[dict[str, object]]:
    cutoff = _shift_years(date.today(), years_back) if years_back else date.min
    month_rows = _safe_mappings(
        db,
        """
        SELECT DISTINCT date_trunc('month', v.broadcast_date)::date AS period_start
        FROM videos v
        WHERE ("""
        + ARCHIVE_VIDEO_FILTER_SQL
        + """)
          AND v.broadcast_date IS NOT NULL
          AND v.broadcast_kind <> 'no_stream'
          AND v.broadcast_date >= :cutoff
        ORDER BY period_start DESC
        """,
        {"cutoff": cutoff},
    )
    week_rows = _safe_mappings(
        db,
        """
        SELECT DISTINCT date_trunc('week', v.broadcast_date)::date AS period_start
        FROM videos v
        WHERE ("""
        + ARCHIVE_VIDEO_FILTER_SQL
        + """)
          AND v.broadcast_date IS NOT NULL
          AND v.broadcast_kind <> 'no_stream'
          AND v.broadcast_date >= :cutoff
        ORDER BY period_start DESC
        """,
        {"cutoff": cutoff},
    )

    records: list[dict[str, object]] = []
    for row in month_rows:
        period_start = row.get("period_start")
        if not isinstance(period_start, date):
            continue
        date_from, date_to = _month_bounds(period_start)
        slug = date_from.strftime("%Y-%m")
        records.append(
            {
                "slug": slug,
                "label": date_from.strftime("%B %Y"),
                "kind": "month",
                "date_from": date_from,
                "date_to": date_to,
                "description": None,
                "status": "published",
                "sort_order": date_from.toordinal(),
            }
        )

    for row in week_rows:
        period_start = row.get("period_start")
        if not isinstance(period_start, date):
            continue
        date_from, date_to = _week_bounds(period_start)
        slug = date_from.strftime("%G-W%V")
        records.append(
            {
                "slug": slug,
                "label": f"Week of {date_from.strftime('%Y-%m-%d')}",
                "kind": "week",
                "date_from": date_from,
                "date_to": date_to,
                "description": None,
                "status": "published",
                "sort_order": date_from.toordinal(),
            }
        )

    for record in (CURATED_NAMED_PERIODS if settings.ARCHIVE_EDITORIAL_PRESET == "hasanara" else ()):
        curated_date_to = record["date_to"]
        assert isinstance(curated_date_to, date)
        records.append({**record, "status": "published", "sort_order": curated_date_to.toordinal()})

    return records


def seed_named_periods(db, years_back: int | None = None):
    for slug in (RETIRED_NAMED_PERIOD_SLUGS if settings.ARCHIVE_EDITORIAL_PRESET == "hasanara" else ()):
        _safe_execute(
            db,
            """
            UPDATE archive_named_periods
            SET status = 'hidden', updated_at = now()
            WHERE slug = :slug
            """,
            {"slug": slug},
        )
    for pattern in (RETIRED_NAMED_PERIOD_PATTERNS if settings.ARCHIVE_EDITORIAL_PRESET == "hasanara" else ()):
        _safe_execute(
            db,
            """
            UPDATE archive_named_periods
            SET status = 'hidden', updated_at = now()
            WHERE slug ~ :pattern
            """,
            {"pattern": pattern},
        )

    records = _named_period_records_from_videos(db, years_back)
    inserted = 0
    for record in records:
        result = _safe_execute(
            db,
            """
            INSERT INTO archive_named_periods (
                slug, label, kind, date_from, date_to, description, status, sort_order, recurring_month, recurring_day, created_at, updated_at
            ) VALUES (
                :slug, :label, :kind, :date_from, :date_to, :description, :status, :sort_order, :recurring_month, :recurring_day, now(), now()
            )
            ON CONFLICT (slug) DO UPDATE SET
                label = EXCLUDED.label,
                kind = EXCLUDED.kind,
                date_from = EXCLUDED.date_from,
                date_to = EXCLUDED.date_to,
                description = EXCLUDED.description,
                status = EXCLUDED.status,
                sort_order = EXCLUDED.sort_order,
                recurring_month = EXCLUDED.recurring_month,
                recurring_day = EXCLUDED.recurring_day,
                updated_at = now()
            """,
            {"recurring_month": None, "recurring_day": None, **record},
        )
        if result is not None:
            inserted += 1
    return {"periods": inserted}


def _validate_named_period_range(date_from: date | None, date_to: date | None):
    if date_from is not None and date_to is not None and date_from > date_to:
        raise ValidationError("date_from must be on or before date_to", field="date_from")


def _validate_recurring_date(recurring_month: int | None, recurring_day: int | None):
    if (recurring_month is None) != (recurring_day is None):
        raise ValidationError("recurring_month and recurring_day must be set together", field="recurring_month")
    if recurring_month is None or recurring_day is None:
        return
    try:
        date(2000, int(recurring_month), int(recurring_day))
    except ValueError as exc:
        raise ValidationError(
            "recurring_month/recurring_day must form a valid calendar date", field="recurring_day"
        ) from exc


def _pydantic_fields_set(payload) -> set[str]:
    return set(getattr(payload, "model_fields_set", getattr(payload, "__fields_set__", set())))


def create_named_period(db, payload: ArchiveNamedPeriodCreate):
    slug = (payload.slug or slugify_topic(payload.label)).strip() or slugify_topic(payload.label)
    _validate_named_period_range(payload.date_from, payload.date_to)
    _validate_recurring_date(payload.recurring_month, payload.recurring_day)
    params = {
        "slug": slug,
        "label": payload.label,
        "kind": payload.kind,
        "date_from": payload.date_from,
        "date_to": payload.date_to,
        "description": payload.description,
        "status": payload.status or "published",
        "sort_order": payload.sort_order or 0,
        "recurring_month": payload.recurring_month,
        "recurring_day": payload.recurring_day,
    }
    try:
        db.execute(
            text("""
                INSERT INTO archive_named_periods (
                    slug, label, kind, date_from, date_to, description, status, sort_order, recurring_month, recurring_day, created_at, updated_at
                ) VALUES (
                    :slug, :label, :kind, :date_from, :date_to, :description, :status, :sort_order, :recurring_month, :recurring_day, now(), now()
                )
                """),
            params,
        )
    except IntegrityError as exc:
        db.rollback()
        raise ValidationError(f"Archive period slug '{slug}' already exists", field="slug") from exc
    return _named_period_admin_row_by_slug(db, slug)


def update_named_period(db, period_slug: str, payload: ArchiveNamedPeriodUpdate):
    current_rows = _safe_mappings(
        db,
        """
        SELECT slug, label, kind, date_from, date_to, description, status, sort_order, recurring_month, recurring_day
        FROM archive_named_periods
        WHERE slug = :period_slug
        """,
        {"period_slug": period_slug},
    )
    if not current_rows:
        return None
    current = current_rows[0]
    fields_set = _pydantic_fields_set(payload)
    next_date_from = payload.date_from if payload.date_from is not None else current.get("date_from")
    next_date_to = payload.date_to if payload.date_to is not None else current.get("date_to")
    _validate_named_period_range(next_date_from, next_date_to)
    next_recurring_month = (
        payload.recurring_month if "recurring_month" in fields_set else current.get("recurring_month")
    )
    next_recurring_day = payload.recurring_day if "recurring_day" in fields_set else current.get("recurring_day")
    _validate_recurring_date(next_recurring_month, next_recurring_day)

    updates: list[str] = []
    params: dict[str, object] = {"period_slug": period_slug}
    for field in (
        "label",
        "kind",
        "date_from",
        "date_to",
        "description",
        "status",
        "sort_order",
        "recurring_month",
        "recurring_day",
    ):
        value = getattr(payload, field)
        if value is not None or field in fields_set:
            updates.append(f"{field} = :{field}")
            params[field] = value
    if not updates:
        return _named_period_admin_row_by_slug(db, period_slug)
    updates.append("updated_at = now()")
    db.execute(
        text(f"""
            UPDATE archive_named_periods
            SET {', '.join(updates)}
            WHERE slug = :period_slug
            """),
        params,
    )
    return _named_period_admin_row_by_slug(db, period_slug)


def list_named_periods_admin(
    db,
    kind: str | None = None,
    status: str | None = None,
    q: str | None = None,
    limit: int = 200,
    offset: int = 0,
) -> ArchiveNamedPeriodAdminListResponse:
    where_parts: list[str] = []
    params: dict[str, object] = {"limit": limit, "offset": offset}
    if kind:
        where_parts.append("p.kind = :kind")
        params["kind"] = kind
    if status:
        where_parts.append("p.status = :status")
        params["status"] = status
    if q:
        where_parts.append("(p.slug ILIKE :q OR p.label ILIKE :q OR COALESCE(p.description, '') ILIKE :q)")
        params["q"] = f"%{q}%"
    where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
    rows = _named_period_admin_rows(db, where_sql=where_sql, params=params, limit=limit, offset=offset)
    return ArchiveNamedPeriodAdminListResponse(items=[_named_period_admin_model_row(row) for row in rows])


def refresh_named_period_stats_for_slug(db, slug: str):
    refresh_named_period_stats(db, period_slug=slug)
    row = _named_period_admin_row_by_slug(db, slug)
    return _named_period_admin_model_row(row) if row else None


def list_period_options(db, kind: str | None = None, limit: int = 120) -> ArchivePeriodOptionsResponse:
    params: dict[str, object] = {"limit": limit}
    where_parts = ["p.status = 'published'"]
    if kind:
        where_parts.append("p.kind = :kind")
        params["kind"] = kind
    where_sql = "WHERE " + " AND ".join(where_parts)
    rows = _safe_mappings(
        db,
        f"""
        SELECT
            p.slug,
            p.label,
            p.kind,
            p.date_from,
            p.date_to,
            p.description,
            p.status,
            p.sort_order,
            p.recurring_month,
            p.recurring_day,
            COALESCE(s.video_count, 0) AS video_count,
            COALESCE(s.total_duration_seconds, 0) AS total_duration_seconds,
            s.coverage,
            COALESCE(s.summary, '') AS summary
        FROM archive_named_periods p
        LEFT JOIN archive_named_period_stats s ON s.period_id = p.id
        {where_sql}
        ORDER BY (COALESCE(s.video_count, 0) > 0) DESC, p.sort_order DESC, p.date_from DESC, p.slug ASC
        LIMIT :limit
        """,
        params,
    )
    periods = [_named_period_option_row(row) for row in rows]
    return ArchivePeriodOptionsResponse(periods=periods, selected_period=periods[0] if periods else None)


def _named_period_row_by_slug(db, period_slug: str):
    return _safe_mappings(
        db,
        """
        SELECT
            p.id,
            p.slug,
            p.label,
            p.kind,
            p.date_from,
            p.date_to,
            p.description,
            p.status,
            p.sort_order,
            p.recurring_month,
            p.recurring_day,
            COALESCE(s.video_count, 0) AS video_count,
            COALESCE(s.total_duration_seconds, 0) AS total_duration_seconds,
            s.coverage,
            COALESCE(s.top_topics, '[]'::jsonb) AS top_topics,
            COALESCE(s.representative_videos, '[]'::jsonb) AS representative_videos,
            COALESCE(s.evidence, '[]'::jsonb) AS evidence,
            COALESCE(s.summary, '') AS summary,
            s.calculated_at
        FROM archive_named_periods p
        LEFT JOIN archive_named_period_stats s ON s.period_id = p.id
        WHERE p.slug = :period_slug AND p.status = 'published'
        """,
        {"period_slug": period_slug},
    )


def _video_info_from_payload(payload: dict) -> VideoInfo:
    return VideoInfo.model_validate(
        {
            **payload,
            "id": payload.get("id") or payload.get("video_id"),
            "youtube_id": payload.get("youtube_id"),
        }
    )


def _evidence_from_payload(payload: dict) -> ArchiveEvidenceMoment:
    video_payload = payload.get("video") or {}
    return ArchiveEvidenceMoment(
        video=_video_info_from_payload(video_payload),
        start_ms=int(payload.get("start_ms") or 0),
        end_ms=int(payload.get("end_ms") or 0),
        snippet=payload.get("snippet") or "",
        topic=payload.get("topic"),
    )


def _topic_card_from_payload(payload: dict) -> ArchiveTopicCard:
    evidence = [_evidence_from_payload(item) for item in _as_list(payload.get("evidence"))]
    return ArchiveTopicCard(
        slug=str(payload.get("slug") or ""),
        label=str(payload.get("label") or ""),
        kind=payload.get("kind"),
        source=payload.get("source") or "hybrid",
        status=payload.get("status") or "published",
        is_editable=bool(payload.get("is_editable", True)),
        aliases=list(payload.get("aliases") or []),
        total_moments=int(payload.get("total_moments") or 0),
        total_videos=int(payload.get("total_videos") or 0),
        recent_mentions_90d=int(payload.get("recent_mentions_90d") or 0),
        trend_score=float(payload.get("trend_score") or 0),
        related_topics=list(payload.get("related_topics") or []),
        evidence=evidence,
    )


def published_label_cards_for_period(
    db,
    date_from: date | datetime | None = None,
    date_to: date | datetime | None = None,
    limit: int = 12,
) -> list[ArchiveTopicCard]:
    cards, _total = published_label_cards_page(db, date_from=date_from, date_to=date_to, limit=limit)
    return cards


def published_label_cards_page(
    db,
    *,
    date_from: date | datetime | None = None,
    date_to: date | datetime | None = None,
    limit: int,
    after: tuple[float, str] | None = None,
    query: str = "",
) -> tuple[list[ArchiveTopicCard], int]:
    # Recursive merge resolution inflates the estimated cost. LLVM compilation
    # alone can take a second even for a single exact directory match.
    _safe_execute(db, "SET LOCAL jit = off")
    params: dict[str, object] = {"limit": limit}
    boundary = ""
    if after is not None:
        params["after_score"], params["after_slug"] = after
        boundary = "WHERE trend_score < :after_score OR (trend_score = :after_score AND slug > :after_slug)"
    video_scope = ["v.broadcast_kind IS DISTINCT FROM 'no_stream'"]
    lower = _coerce_datetime(date_from)
    upper = _coerce_datetime(date_to, end=True)
    if lower is not None:
        video_scope.append("(v.broadcast_date::timestamp AT TIME ZONE 'UTC') >= :date_from")
        params["date_from"] = lower
    if upper is not None:
        video_scope.append("(v.broadcast_date::timestamp AT TIME ZONE 'UTC') < :date_to")
        params["date_to"] = upper

    valid_timing = """
        a.start_ms >= 0 AND a.end_ms > a.start_ms
        AND (COALESCE(v.duration_seconds, 0) <= 0 OR a.end_ms <= CAST(v.duration_seconds AS bigint) * 1000)
    """
    label_match = ""
    if query:
        params["query"] = query
        label_match = f"""
            AND (strpos(lower(l.label), lower(:query)) > 0 OR strpos(lower(l.slug), lower(:query)) > 0
                OR EXISTS (
                    SELECT 1 FROM archive_label_aliases alias
                    WHERE alias.label_id IN ({LABEL_FAMILY}) AND alias.status = 'active' AND NOT alias.is_ambiguous
                      AND strpos(lower(alias.alias), lower(:query)) > 0
                ))
        """

    rows = _safe_mappings(
        db,
        f"""
        WITH eligible_assignments AS MATERIALIZED (
            SELECT l.id AS label_id, a.video_id, a.start_ms, a.end_ms, a.confidence_score
            FROM archive_labels l
            JOIN LATERAL ({LABEL_FAMILY}) family ON TRUE
            JOIN archive_label_assignments a ON a.label_id = family.label_id
            JOIN videos v ON v.id = a.video_id
            WHERE ({PUBLIC_LABEL}) {label_match}
              AND ({PUBLIC_ASSIGNMENT})
              AND {' AND '.join(video_scope)}
              AND ((a.unit_type = 'vod' AND a.start_ms IS NULL AND a.end_ms IS NULL) OR ({valid_timing}))
        ), counts AS (
            SELECT l.id, l.slug, l.label, l.kind,
                   COUNT(DISTINCT (a.video_id, a.start_ms, a.end_ms)) FILTER (WHERE a.start_ms IS NOT NULL) AS total_moments,
                   COUNT(DISTINCT a.video_id) AS total_videos, AVG(a.confidence_score) AS confidence
            FROM eligible_assignments a JOIN archive_labels l ON l.id = a.label_id
            GROUP BY l.id, l.slug, l.label, l.kind
        ), ranked AS (
            SELECT *, round(2 * sqrt(total_moments::numeric) + 3 * total_videos + confidence, 3) AS trend_score
            FROM counts
        ), page AS (
            SELECT * FROM ranked {boundary} ORDER BY trend_score DESC, slug ASC LIMIT :limit
        ), totals AS (
            SELECT COUNT(*) AS total FROM ranked
        )
        SELECT l.*, totals.total, evidence.*, ARRAY(
            SELECT DISTINCT alias.alias FROM archive_label_aliases alias
            WHERE alias.label_id IN ({LABEL_FAMILY}) AND alias.status = 'active' AND NOT alias.is_ambiguous
            ORDER BY alias.alias
        ) AS aliases
        FROM totals LEFT JOIN page l ON TRUE
        LEFT JOIN LATERAL (
            SELECT a.video_id, a.start_ms, a.end_ms, citation.snippet,
                   row_number() OVER (
                       ORDER BY a.confidence_score DESC, a.evidence_count DESC, v.broadcast_date DESC NULLS LAST,
                                v.created_at DESC, a.id ASC
                   ) AS selection_order,
                   v.youtube_id, v.title, v.duration_seconds, v.state, v.caption_ingest_state,
                   v.diarization_state, v.uploaded_at, v.broadcast_date, v.broadcast_date_source,
                   v.broadcast_kind, v.created_at, v.updated_at, v.channel_name, v.language, v.category,
                   EXISTS (SELECT 1 FROM segments s WHERE s.video_id = v.id) AS has_whisper_transcript,
                   EXISTS (SELECT 1 FROM youtube_transcripts yt WHERE yt.video_id = v.id) AS has_youtube_transcript
            FROM archive_label_assignments a JOIN videos v ON v.id = a.video_id
            CROSS JOIN LATERAL (
                SELECT COALESCE(NULLIF(btrim(item->>'snippet'), ''), NULLIF(btrim(item->>'text'), ''),
                                NULLIF(btrim(item->>'quote'), '')) AS snippet
                FROM jsonb_array_elements(
                    CASE WHEN jsonb_typeof(a.evidence) = 'array' THEN a.evidence ELSE '[]'::jsonb END
                ) WITH ORDINALITY AS citations(item, position)
                WHERE COALESCE(NULLIF(btrim(item->>'snippet'), ''), NULLIF(btrim(item->>'text'), ''),
                               NULLIF(btrim(item->>'quote'), '')) IS NOT NULL
                ORDER BY position
                LIMIT 1
            ) citation
            WHERE a.label_id IN ({LABEL_FAMILY})
              AND ({PUBLIC_ASSIGNMENT})
              AND {' AND '.join(video_scope)}
              AND ({valid_timing})
            ORDER BY a.confidence_score DESC, a.evidence_count DESC, v.broadcast_date DESC NULLS LAST,
                     v.created_at DESC, a.id ASC
            LIMIT 2
        ) evidence ON TRUE
        ORDER BY l.trend_score DESC, l.slug ASC, evidence.selection_order ASC
        """,
        params,
    )
    if not rows:
        return [], 0

    evidence_rows = [row for row in rows if row.get("video_id") is not None]
    metadata_map = _safe_video_metadata_map(db, [row["video_id"] for row in evidence_rows])
    _attach_video_metadata(evidence_rows, metadata_map)
    grouped: dict[str, ArchiveTopicCard] = {}
    for row in rows:
        slug = row.get("slug")
        if slug is None:
            continue
        card = grouped.get(slug)
        if card is None:
            card = ArchiveTopicCard(
                slug=slug,
                label=row["label"],
                kind=row["kind"],
                source="label_assignments",
                status="published",
                is_editable=True,
                aliases=list(row["aliases"]),
                total_moments=int(row["total_moments"]),
                total_videos=int(row["total_videos"]),
                trend_score=float(row["trend_score"]),
            )
            grouped[slug] = card
        if row.get("video_id") is not None:
            card.evidence.append(_evidence_from_row(row, topic=card.label))
    return list(grouped.values()), int(rows[0]["total"])


def _is_public_topic_card(card: ArchiveTopicCard) -> bool:
    return card.source != "automatic" and not _is_junk_topic_label(card.label)


def merge_label_topic_cards(
    existing: list[ArchiveTopicCard], label_cards: list[ArchiveTopicCard], limit: int
) -> list[ArchiveTopicCard]:
    by_slug: dict[str, ArchiveTopicCard] = {card.slug: card for card in existing if _is_public_topic_card(card)}
    for card in label_cards:
        if not _is_public_topic_card(card):
            continue
        current = by_slug.get(card.slug)
        if current is None or (card.evidence and (not current.evidence or card.trend_score >= current.trend_score)):
            if current:
                card = card.model_copy(
                    update={
                        "aliases": list(dict.fromkeys([*card.aliases, *current.aliases])),
                        "related_topics": list(dict.fromkeys([*card.related_topics, *current.related_topics])),
                    }
                )
            by_slug[card.slug] = card
    return sorted(by_slug.values(), key=lambda card: card.trend_score, reverse=True)[:limit]


def _fallback_evidence_for_videos(db, videos: list[VideoInfo], limit: int = 200) -> list[ArchiveEvidenceMoment]:
    video_ids = [str(video.id) for video in videos if video.id]
    if not video_ids:
        return []
    placeholders, params = _in_clause("video_id", video_ids[:12])
    rows = _safe_mappings(
        db,
        f"""
        SELECT * FROM (
            SELECT
                v.id AS video_id,
                v.youtube_id,
                v.title,
                v.duration_seconds,
                v.state,
                v.caption_ingest_state,
                v.diarization_state,
                v.uploaded_at,
                v.broadcast_date,
                v.broadcast_date_source,
                v.broadcast_kind,
                v.created_at,
                v.updated_at,
                v.channel_name,
                v.language,
                v.category,
                EXISTS (SELECT 1 FROM segments s2 WHERE s2.video_id = v.id) AS has_whisper_transcript,
                EXISTS (SELECT 1 FROM youtube_transcripts yt WHERE yt.video_id = v.id) AS has_youtube_transcript,
                s.start_ms,
                s.end_ms,
                s.text AS snippet,
                0 AS transcript_source_priority
            FROM videos v
            JOIN segments s ON s.video_id = v.id AND s.end_ms > COALESCE(v.content_start_ms, 0)
            WHERE v.id IN ({placeholders})

            UNION ALL

            SELECT
                v.id AS video_id,
                v.youtube_id,
                v.title,
                v.duration_seconds,
                v.state,
                v.caption_ingest_state,
                v.diarization_state,
                v.uploaded_at,
                v.broadcast_date,
                v.broadcast_date_source,
                v.broadcast_kind,
                v.created_at,
                v.updated_at,
                v.channel_name,
                v.language,
                v.category,
                EXISTS (SELECT 1 FROM segments s2 WHERE s2.video_id = v.id) AS has_whisper_transcript,
                TRUE AS has_youtube_transcript,
                ys.start_ms,
                ys.end_ms,
                ys.text AS snippet,
                1 AS transcript_source_priority
            FROM videos v
            JOIN youtube_transcripts yt ON yt.video_id = v.id
            JOIN youtube_segments ys ON ys.youtube_transcript_id = yt.id AND ys.end_ms > COALESCE(v.content_start_ms, 0)
            WHERE v.id IN ({placeholders})
        ) transcript_segments
        ORDER BY COALESCE(broadcast_date::timestamp AT TIME ZONE 'UTC', created_at) DESC NULLS LAST, transcript_source_priority ASC, start_ms ASC
        LIMIT :limit
        """,
        {**params, "limit": limit},
    )
    if not rows:
        return []
    metadata_map = _safe_video_metadata_map(db, [row["video_id"] for row in rows])
    _attach_video_metadata(rows, metadata_map)
    return [_evidence_from_row(row, topic=None) for row in rows]


def _fallback_seed_topic_cards(evidence_pool: list[ArchiveEvidenceMoment], limit: int) -> list[ArchiveTopicCard]:
    cards: list[ArchiveTopicCard] = []
    for seed in (SEED_TOPICS if settings.ARCHIVE_EDITORIAL_PRESET == "hasanara" else ()):
        evidence: list[ArchiveEvidenceMoment] = []
        for moment in evidence_pool:
            if alias_matches_text(seed.label, moment.snippet):
                evidence.append(moment.model_copy(update={"topic": seed.label}))
            if len(evidence) >= 2:
                break
        if not evidence:
            continue
        cards.append(
            ArchiveTopicCard(
                slug=seed.slug,
                label=seed.label,
                kind="topic",
                source="hybrid",
                status="published",
                is_editable=True,
                aliases=list(seed.aliases),
                total_moments=len(evidence),
                total_videos=len({str(moment.video.id) for moment in evidence}),
                recent_mentions_90d=len(evidence),
                trend_score=float(len(evidence) * 3),
                related_topics=[],
                evidence=evidence,
            )
        )
    return sorted(cards, key=lambda card: card.trend_score, reverse=True)[:limit]


def _with_named_period_fallback_topics(
    db, period: ArchivePeriodIntelligence, topic_limit: int
) -> ArchivePeriodIntelligence:
    if period.top_topics and period.evidence:
        return period
    evidence_pool = _fallback_evidence_for_videos(db, period.videos)
    fallback_topics = _fallback_seed_topic_cards(evidence_pool, topic_limit)
    updates: dict[str, object] = {}
    if not period.top_topics and fallback_topics:
        updates["top_topics"] = fallback_topics
    if not period.evidence:
        cited = [moment for card in fallback_topics for moment in card.evidence]
        updates["evidence"] = cited[:5] if cited else evidence_pool[:5]
    return period.model_copy(update=updates) if updates else period


def _period_intelligence_from_row(row, topic_limit: int | None = None) -> ArchivePeriodIntelligence:
    top_topics_payload = _as_list(row.get("top_topics"))
    top_topics = [card for item in top_topics_payload if _is_public_topic_card(card := _topic_card_from_payload(item))][
        : topic_limit or len(top_topics_payload)
    ]
    evidence = [_evidence_from_payload(item) for item in _as_list(row.get("evidence"))]
    videos = [_video_info_from_payload(item) for item in _as_list(row.get("representative_videos"))]
    return ArchivePeriodIntelligence(
        period=row["slug"],
        label=row["label"],
        video_count=int(row.get("video_count") or 0),
        total_duration_seconds=int(row.get("total_duration_seconds") or 0),
        coverage=_coverage_model(row.get("coverage")),
        videos=videos,
        top_topics=top_topics,
        summary=row.get("summary") or "",
        evidence=evidence,
    )


def _period_option_from_row(row) -> ArchivePeriodOption:
    return ArchivePeriodOption(
        slug=row["slug"],
        label=row["label"],
        kind=row["kind"],
        date_from=row["date_from"],
        date_to=row["date_to"],
        description=row.get("description"),
        recurring_month=row.get("recurring_month"),
        recurring_day=row.get("recurring_day"),
        video_count=int(row.get("video_count") or 0),
        total_duration_seconds=int(row.get("total_duration_seconds") or 0),
        coverage=_coverage_model(row.get("coverage")),
    )


def _video_is_in_named_period(video: VideoInfo, period: ArchivePeriodOption) -> bool:
    # Payloads cached before broadcast dates existed carry only uploaded_at.
    video_date = video.broadcast_date or (video.uploaded_at.date() if video.uploaded_at else None)
    if video_date is None:
        return False
    if period.recurring_month and period.recurring_day:
        return video_date.month == period.recurring_month and video_date.day == period.recurring_day
    return period.date_from <= video_date <= period.date_to


def _scope_named_period_intelligence(
    period: ArchivePeriodIntelligence, option: ArchivePeriodOption
) -> ArchivePeriodIntelligence:
    """Never publish cached citations that fall outside the selected period."""

    videos = [video for video in period.videos if _video_is_in_named_period(video, option)]
    evidence = [moment for moment in period.evidence if _video_is_in_named_period(moment.video, option)]
    topics = []
    for topic in period.top_topics:
        scoped_evidence = [moment for moment in topic.evidence if _video_is_in_named_period(moment.video, option)]
        topics.append(
            topic.model_copy(
                update={
                    "evidence": scoped_evidence,
                    "aliases": [
                        alias
                        for alias in topic.aliases
                        if topic.source != "seed" or alias.casefold() == topic.label.casefold()
                    ],
                }
            )
        )
    return period.model_copy(update={"videos": videos, "evidence": evidence, "top_topics": topics})


def refresh_named_period_stats(db, limit: int | None = None, period_slug: str | None = None):
    params: dict[str, object] = {}
    where_sql = ""
    if period_slug:
        where_sql = "WHERE p.slug = :period_slug"
        params["period_slug"] = period_slug
    rows = _safe_mappings(
        db,
        f"""
        SELECT
            p.id,
            p.slug,
            p.label,
            p.kind,
            p.date_from,
            p.date_to,
            p.description,
            p.status,
            p.sort_order,
            p.recurring_month,
            p.recurring_day
        FROM archive_named_periods p
        {where_sql}
        ORDER BY p.sort_order DESC, p.date_from DESC, p.slug ASC
        """,
        params,
    )
    if limit is not None:
        rows = rows[:limit]
    if not rows:
        return {"rows": 0}

    topics = _get_topics(db)
    topic_rows_by_id = {str(row["id"]): row for row in topics}
    insert_rows: list[dict] = []
    day_index = load_day_index(db)

    for row in rows:
        start_dt = _coerce_datetime(row.get("date_from"))
        end_dt = _coerce_datetime(row.get("date_to"), end=True)
        recurring_month = row.get("recurring_month")
        recurring_day = row.get("recurring_day")
        is_recurring_date = recurring_month is not None and recurring_day is not None
        if not is_recurring_date and (start_dt is None or end_dt is None):
            continue

        if is_recurring_date:
            assert recurring_month is not None and recurring_day is not None
            video_period_sql = """
              AND EXTRACT(MONTH FROM v.broadcast_date) = :recurring_month
              AND EXTRACT(DAY FROM v.broadcast_date) = :recurring_day
            """
            mention_period_sql = """
              AND EXTRACT(MONTH FROM (v.broadcast_date::timestamp AT TIME ZONE 'UTC')) = :recurring_month
              AND EXTRACT(DAY FROM (v.broadcast_date::timestamp AT TIME ZONE 'UTC')) = :recurring_day
            """
            period_params: dict[str, object] = {
                "recurring_month": int(recurring_month),
                "recurring_day": int(recurring_day),
            }
        else:
            video_period_sql = """
              AND (v.broadcast_date::timestamp AT TIME ZONE 'UTC') >= :start_dt
              AND (v.broadcast_date::timestamp AT TIME ZONE 'UTC') < :end_dt
            """
            mention_period_sql = """
              AND (v.broadcast_date::timestamp AT TIME ZONE 'UTC') >= :start_dt
              AND (v.broadcast_date::timestamp AT TIME ZONE 'UTC') < :end_dt
            """
            period_params = {"start_dt": start_dt, "end_dt": end_dt}

        video_rows = _safe_mappings(
            db,
            f"""
            SELECT
                v.id AS video_id,
                v.youtube_id,
                v.title,
                v.duration_seconds,
                v.state,
                v.caption_ingest_state,
                v.diarization_state,
                v.uploaded_at,
                v.broadcast_date,
                v.broadcast_date_source,
                v.broadcast_kind,
                v.created_at,
                v.updated_at,
                v.channel_name,
                v.language,
                v.category,
                EXISTS (SELECT 1 FROM segments s WHERE s.video_id = v.id) AS has_whisper_transcript,
                EXISTS (SELECT 1 FROM youtube_transcripts yt WHERE yt.video_id = v.id) AS has_youtube_transcript,
                (v.broadcast_date::timestamp AT TIME ZONE 'UTC') AS when_at
            FROM videos v
            WHERE ({ARCHIVE_VIDEO_FILTER_SQL})
              AND v.broadcast_date IS NOT NULL AND v.broadcast_kind <> 'no_stream'
              {video_period_sql}
            ORDER BY (v.broadcast_date::timestamp AT TIME ZONE 'UTC') DESC NULLS LAST, v.created_at DESC
            """,
            period_params,
        )

        mention_rows = _safe_mappings(
            db,
            f"""
            SELECT
                m.topic_id,
                t.slug AS topic_slug,
                t.label AS topic_label,
                t.description,
                t.source,
                t.status,
                t.is_editable,
                m.video_id,
                v.youtube_id,
                v.title,
                v.duration_seconds,
                v.state,
                v.caption_ingest_state,
                v.diarization_state,
                v.uploaded_at,
                v.broadcast_date,
                v.broadcast_date_source,
                v.broadcast_kind,
                v.created_at,
                v.updated_at,
                v.channel_name,
                v.language,
                v.category,
                m.segment_id,
                m.start_ms,
                m.end_ms,
                m.snippet,
                m.score,
                (v.broadcast_date::timestamp AT TIME ZONE 'UTC') AS when_at,
                EXISTS (SELECT 1 FROM segments s2 WHERE s2.video_id = v.id) AS has_whisper_transcript,
                EXISTS (SELECT 1 FROM youtube_transcripts yt WHERE yt.video_id = v.id) AS has_youtube_transcript
            FROM archive_topic_mentions m
            JOIN archive_topics t ON t.id = m.topic_id
            JOIN videos v ON v.id = m.video_id
            WHERE t.status = 'published' AND ({PUBLIC_LEGACY_MENTION})
              AND ({ARCHIVE_VIDEO_FILTER_SQL})
              {mention_period_sql}
            ORDER BY (v.broadcast_date::timestamp AT TIME ZONE 'UTC') DESC NULLS LAST, m.start_ms ASC
            """,
            period_params,
        )
        metadata_map = _safe_video_metadata_map(db, [row["video_id"] for row in [*video_rows, *mention_rows]])
        _attach_video_metadata(video_rows, metadata_map)
        _attach_video_metadata(mention_rows, metadata_map)

        mention_rows_by_topic: dict[str, list[dict]] = defaultdict(list)
        topic_mentions_payload: list[dict] = []
        topic_aggregate: dict[str, dict] = defaultdict(
            lambda: {"mention_count": 0, "video_ids": set(), "trend_score": 0.0}
        )

        for mention_row in mention_rows:
            topic_id = str(mention_row["topic_id"])
            mention_rows_by_topic[topic_id].append(mention_row)
            topic_aggregate[topic_id]["mention_count"] += 1
            topic_aggregate[topic_id]["video_ids"].add(str(mention_row["video_id"]))
            topic_aggregate[topic_id]["trend_score"] += float(mention_row.get("score") or 1)

        for topic_id, agg in sorted(topic_aggregate.items(), key=lambda item: item[1]["trend_score"], reverse=True)[:8]:
            topic_row = topic_rows_by_id.get(topic_id)
            if topic_row is None:
                continue
            public_mentions = _named_period_evidence_rows(
                mention_rows_by_topic.get(topic_id, []), topic_row["label"], 6
            )
            evidence_payload = [
                _evidence_row_to_public_payload(mention_row, topic=topic_row["label"])
                for mention_row in public_mentions
            ]
            topic_mentions_payload.append(
                {
                    "slug": topic_row["slug"],
                    "label": topic_row["label"],
                    "source": topic_row.get("source") or "hybrid",
                    "status": topic_row.get("status") or "published",
                    "is_editable": bool(topic_row.get("is_editable", True)),
                    "aliases": [
                        alias_row.get("alias")
                        for alias_row in _as_list(topic_row.get("aliases"))
                        if (alias_row or {}).get("alias")
                    ],
                    "total_moments": int(agg["mention_count"]),
                    "total_videos": len(agg["video_ids"]),
                    "recent_mentions_90d": int(agg["mention_count"]),
                    "trend_score": float(agg["trend_score"]),
                    "related_topics": [],
                    "evidence": evidence_payload,
                }
            )

        representative_videos = [_video_row_to_public_payload(video_row) for video_row in video_rows[:4]]
        public_evidence_rows = [
            mention_row
            for mention_row in mention_rows
            if alias_matches_text(str(mention_row.get("topic_label") or ""), str(mention_row.get("snippet") or ""))
        ][:6]
        evidence_payload = [
            _evidence_row_to_public_payload(mention_row, topic=mention_row.get("topic_label"))
            for mention_row in public_evidence_rows
        ]
        snippets = [str(item.get("snippet")) for item in evidence_payload if item.get("snippet")]
        topic_labels = list(
            dict.fromkeys(str(item.get("label")) for item in topic_mentions_payload if item.get("label"))
        )
        summary_parts = [f"{row['label']}: {len(video_rows)} videos."]
        if topic_labels:
            summary_parts.append(f"Topics: {', '.join(topic_labels[:3])}.")
        if snippets:
            summary_parts.append("Evidence: " + " | ".join(snippets[:3]))

        insert_rows.append(
            {
                "period_id": row["id"],
                "video_count": len(video_rows),
                "total_duration_seconds": int(
                    sum(int(video_row.get("duration_seconds") or 0) for video_row in video_rows)
                ),
                "coverage": _coverage_json(
                    None if is_recurring_date else coverage_for_range(day_index, row["date_from"], row["date_to"])
                ),
                "top_topics": json.dumps(topic_mentions_payload),
                "representative_videos": json.dumps(representative_videos),
                "evidence": json.dumps(evidence_payload),
                "summary": " ".join(summary_parts),
            }
        )

    _safe_execute_many(
        db,
        """
        INSERT INTO archive_named_period_stats (
            period_id, video_count, total_duration_seconds, coverage, top_topics, representative_videos, evidence, summary,
            calculated_at
        ) VALUES (
            :period_id, :video_count, :total_duration_seconds, CAST(:coverage AS jsonb), CAST(:top_topics AS jsonb), CAST(:representative_videos AS jsonb), CAST(:evidence AS jsonb), :summary, now()
        )
        ON CONFLICT (period_id) DO UPDATE SET
            video_count = EXCLUDED.video_count,
            total_duration_seconds = EXCLUDED.total_duration_seconds,
            coverage = EXCLUDED.coverage,
            top_topics = EXCLUDED.top_topics,
            representative_videos = EXCLUDED.representative_videos,
            evidence = EXCLUDED.evidence,
            summary = EXCLUDED.summary,
            calculated_at = now()
        """,
        insert_rows,
    )
    return {"rows": len(insert_rows)}


def autopublish_search_topics(db, limit: int = 20):
    """Retain the legacy maintenance hook without promoting user queries.

    Search frequency is a demand signal, not evidence that a term belongs in
    the public taxonomy. Candidate creation now belongs in the evidence-backed
    label pipeline; this compatibility hook deliberately performs no writes.
    """
    _ = db, limit
    return {"topics": 0}


def hide_automatic_stop_topics(db):
    placeholders, params = _in_clause(
        "stop_slug",
        sorted(
            AUTO_TOPIC_STOP_TERMS
            if settings.ARCHIVE_EDITORIAL_PRESET == "hasanara"
            else AUTO_TOPIC_STOP_TERMS - {"hasan", "hasanabi", "hassan", "abi"}
        ),
    )
    result = _safe_execute(
        db,
        f"""
        UPDATE archive_topics
        SET status = 'hidden', updated_at = now()
        WHERE source = 'automatic' AND slug IN ({placeholders})
        """,
        params,
    )
    _ = result
    return {"topics": 0}


def refresh_topic_mentions(db, topic_slug: str | None = None, segment_limit: int | None = None):
    # Keep topic selection, segment scanning, and reconciliation serialized.  This
    # is transaction-scoped deliberately: callers own the transaction boundary.
    _safe_execute(db, "SELECT pg_advisory_xact_lock(hashtext('archive_topic_mentions_refresh'))")
    topics = _get_topics(db, topic_slug=topic_slug)
    if not topics:
        return {"topics": 0, "mentions": 0}

    topic_ids = [row["id"] for row in topics]
    topic_placeholders, topic_params = _in_clause("topic_id", topic_ids)
    _safe_execute(
        db,
        """
        CREATE TEMP TABLE archive_topic_mentions_stage (
            topic_id UUID NOT NULL,
            video_id UUID NOT NULL,
            segment_id BIGINT NOT NULL,
            start_ms INTEGER NOT NULL,
            end_ms INTEGER NOT NULL,
            snippet TEXT NOT NULL,
            score NUMERIC NOT NULL,
            occurred_at TIMESTAMPTZ,
            PRIMARY KEY (topic_id, video_id, segment_id, start_ms)
        ) ON COMMIT DROP
        """,
    )

    alias_map: dict[str, list[tuple[str, float]]] = {}
    alias_terms: list[str] = []
    for row in topics:
        aliases = []
        for alias_row in _as_list(row.get("aliases")):
            alias = (alias_row or {}).get("alias")
            if alias:
                aliases.append((alias.lower(), float((alias_row or {}).get("weight") or 1)))
                alias_terms.append(alias.lower())
        alias_map[str(row["id"])] = aliases

    alias_terms = sorted(set(alias_terms), key=lambda value: (len(value), value))
    params: dict[str, object] = {}
    alias_clauses: list[str] = []
    for idx, alias in enumerate(alias_terms):
        key = f"alias_{idx}"
        alias_clauses.append(f"LOWER(snippet) LIKE :{key}")
        params[key] = f"%{alias}%"
    alias_filter_sql = " OR ".join(alias_clauses) or "FALSE"
    # A full scan matches over a million lines. Select only what a mention
    # keeps and stream the rows, or the refresher runs out of memory. Only the
    # partial (quick) scan needs the newest lines first.
    order_sql = ""
    if segment_limit is not None:
        order_sql = """ORDER BY COALESCE(broadcast_date::timestamp AT TIME ZONE 'UTC', created_at) DESC NULLS LAST,
                 transcript_source_priority ASC, start_ms ASC
        LIMIT :segment_limit"""
        params["segment_limit"] = segment_limit

    segment_rows: Iterable[dict] = []
    if alias_terms:
        segment_rows = _safe_stream(
            db,
            f"""
        SELECT segment_id, video_id, start_ms, end_ms, snippet, broadcast_date FROM (
            SELECT
                s.id AS segment_id,
                s.video_id,
                s.start_ms,
                s.end_ms,
                s.text AS snippet,
                v.broadcast_date,
                v.created_at,
                0 AS transcript_source_priority
            FROM segments s
            JOIN videos v ON v.id = s.video_id AND s.end_ms > COALESCE(v.content_start_ms, 0)
            WHERE ({ARCHIVE_VIDEO_FILTER_SQL})

            UNION ALL

            SELECT
                -ys.id AS segment_id,
                yt.video_id,
                ys.start_ms,
                ys.end_ms,
                ys.text AS snippet,
                v.broadcast_date,
                v.created_at,
                1 AS transcript_source_priority
            FROM youtube_segments ys
            JOIN youtube_transcripts yt ON yt.id = ys.youtube_transcript_id
            JOIN videos v ON v.id = yt.video_id AND ys.end_ms > COALESCE(v.content_start_ms, 0)
            WHERE ({ARCHIVE_VIDEO_FILTER_SQL})
        ) transcript_segments
        WHERE {alias_filter_sql}
        {order_sql}
        """,
            params,
        )

    mentions_by_key: dict[tuple[str, str, int, int], dict] = {}
    for row in segment_rows:
        snippet = (row["snippet"] or "").lower()
        if not snippet:
            continue
        for topic in topics:
            topic_id = str(topic["id"])
            best_weight = 0.0
            matched = False
            for alias, weight in alias_map.get(topic_id, []):
                if alias and alias_matches_text(alias, snippet):
                    matched = True
                    best_weight = max(best_weight, weight)
            if not matched:
                continue
            mention_key = (topic_id, str(row["video_id"]), int(row["segment_id"]), int(row["start_ms"]))
            existing = mentions_by_key.get(mention_key)
            mention = {
                "topic_id": topic["id"],
                "video_id": row["video_id"],
                "segment_id": int(row["segment_id"]),
                "start_ms": int(row["start_ms"]),
                "end_ms": int(row["end_ms"]),
                "snippet": row["snippet"],
                "score": best_weight or 1,
                "occurred_at": _broadcast_at(row.get("broadcast_date")),
            }
            if existing is None or float(mention["score"]) > float(existing["score"]):
                mentions_by_key[mention_key] = mention

    mention_rows = list(mentions_by_key.values())
    _safe_execute_many(
        db,
        """
        INSERT INTO archive_topic_mentions_stage (
            topic_id, video_id, segment_id, start_ms, end_ms, snippet, score, occurred_at
        ) VALUES (
            :topic_id, :video_id, :segment_id, :start_ms, :end_ms, :snippet, :score, :occurred_at
        )
        """,
        mention_rows,
    )
    _safe_execute(db, "ANALYZE archive_topic_mentions_stage")

    if segment_limit is None:
        _safe_execute(
            db,
            f"""
            DELETE FROM archive_topic_mentions m
            WHERE m.topic_id IN ({topic_placeholders})
              AND NOT EXISTS (
                  SELECT 1
                  FROM archive_topic_mentions_stage s
                  WHERE s.topic_id = m.topic_id
                    AND s.video_id = m.video_id
                    AND s.segment_id = m.segment_id
                    AND s.start_ms = m.start_ms
              )
            """,
            topic_params,
        )

    _safe_execute(
        db,
        """
        INSERT INTO archive_topic_mentions AS m (
            topic_id, video_id, segment_id, start_ms, end_ms, snippet, score, occurred_at, created_at
        )
        SELECT
            s.topic_id, s.video_id, s.segment_id, s.start_ms,
            s.end_ms, s.snippet, s.score, s.occurred_at, now()
        FROM archive_topic_mentions_stage s
        LEFT JOIN archive_topic_mentions existing
          ON existing.topic_id = s.topic_id
         AND existing.video_id = s.video_id
         AND existing.segment_id = s.segment_id
         AND existing.start_ms = s.start_ms
        WHERE existing.id IS NULL
           OR existing.end_ms IS DISTINCT FROM s.end_ms
           OR existing.snippet IS DISTINCT FROM s.snippet
           OR existing.score IS DISTINCT FROM s.score
           OR existing.occurred_at IS DISTINCT FROM s.occurred_at
        ON CONFLICT (topic_id, video_id, segment_id, start_ms) DO UPDATE SET
            end_ms = EXCLUDED.end_ms,
            snippet = EXCLUDED.snippet,
            score = EXCLUDED.score,
            occurred_at = EXCLUDED.occurred_at
        WHERE m.end_ms IS DISTINCT FROM EXCLUDED.end_ms
           OR m.snippet IS DISTINCT FROM EXCLUDED.snippet
           OR m.score IS DISTINCT FROM EXCLUDED.score
           OR m.occurred_at IS DISTINCT FROM EXCLUDED.occurred_at
        """,
    )
    return {"topics": len(topics), "mentions": len(mention_rows)}


def refresh_topic_period_stats(db, granularity: str = "month"):
    if granularity not in {"month", "week"}:
        granularity = "month"

    topics = _get_topics(db)
    if not topics:
        return {"rows": 0}

    topic_ids = [row["id"] for row in topics]
    topic_placeholders, topic_params = _in_clause("topic_id", topic_ids)
    _safe_execute(
        db,
        f"""
        DELETE FROM archive_topic_period_stats
        WHERE topic_id IN ({topic_placeholders}) AND granularity = :granularity
        """,
        {**topic_params, "granularity": granularity},
    )

    rows = _safe_mappings(
        db,
        f"""
        SELECT
            m.topic_id,
            m.video_id,
            m.start_ms,
            m.end_ms,
            m.snippet,
            m.score,
            m.occurred_at,
            (v.broadcast_date::timestamp AT TIME ZONE 'UTC') AS when_at
        FROM archive_topic_mentions m
        JOIN archive_topics t ON t.id = m.topic_id
        JOIN videos v ON v.id = m.video_id
        WHERE m.topic_id IN ({topic_placeholders}) AND ({PUBLIC_LEGACY_MENTION})
        ORDER BY (v.broadcast_date::timestamp AT TIME ZONE 'UTC') DESC NULLS LAST, m.start_ms ASC
        """,
        topic_params,
    )

    grouped: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for row in rows:
        when_at = row.get("when_at")
        period = _period_key(when_at, granularity)
        if period is None:
            continue
        grouped[(str(row["topic_id"]), period)].append(row)

    insert_rows: list[dict] = []
    for (topic_id, period), mention_rows in grouped.items():
        mention_count = len(mention_rows)
        video_ids = list(dict.fromkeys(str(row["video_id"]) for row in mention_rows))
        recent_cutoff = _utc_now() - timedelta(days=90)
        recent_mentions_90d = sum(1 for row in mention_rows if row.get("when_at") and row["when_at"] >= recent_cutoff)
        trend_score = mention_count + (recent_mentions_90d * 2)
        top_video_ids = []
        video_counts = Counter(str(row["video_id"]) for row in mention_rows)
        for video_id, _count in video_counts.most_common(5):
            top_video_ids.append(video_id)
        insert_rows.append(
            {
                "topic_id": topic_id,
                "period": period,
                "granularity": granularity,
                "mention_count": mention_count,
                "video_count": len(video_ids),
                "recent_mentions_90d": recent_mentions_90d,
                "trend_score": trend_score,
                "top_video_ids": json.dumps(top_video_ids),
            }
        )

    _safe_execute_many(
        db,
        """
        INSERT INTO archive_topic_period_stats (
            topic_id, period, granularity, mention_count, video_count, recent_mentions_90d,
            trend_score, top_video_ids, calculated_at
        ) VALUES (
            :topic_id, :period, :granularity, :mention_count, :video_count, :recent_mentions_90d,
            :trend_score, CAST(:top_video_ids AS jsonb), now()
        )
        """,
        insert_rows,
    )
    return {"rows": len(insert_rows)}


def refresh_search_trends(db, granularity: str = "week"):
    if granularity not in {"month", "week"}:
        granularity = "week"

    deleted = _safe_execute(
        db,
        "DELETE FROM archive_search_trends WHERE granularity = :granularity",
        {"granularity": granularity},
    )
    _ = deleted

    rows = _safe_mappings(
        db,
        f"""
        SELECT
            LOWER(query) AS term,
            date_trunc('{granularity}', created_at) AS period_start,
            COUNT(*)::int AS search_count,
            MAX(result_count) AS result_count,
            COUNT(*)::numeric AS trend_score
        FROM user_searches
        GROUP BY LOWER(query), date_trunc('{granularity}', created_at)
        ORDER BY date_trunc('{granularity}', created_at) DESC, COUNT(*) DESC, LOWER(query) ASC
        """,
    )

    insert_rows: list[dict] = []
    if rows:
        for row in rows:
            period_start = row["period_start"]
            period = _period_key(period_start, granularity)
            if period is None:
                continue
            insert_rows.append(
                {
                    "term": row["term"],
                    "period": period,
                    "granularity": granularity,
                    "search_count": int(row["search_count"] or 0),
                    "result_count": row["result_count"],
                    "trend_score": float(row["trend_score"] or 0),
                    "source": "search",
                }
            )
    else:
        suggestion_rows = _safe_mappings(
            db,
            """
            SELECT term, frequency
            FROM search_suggestions
            ORDER BY frequency DESC, last_used DESC NULLS LAST, term ASC
            LIMIT 50
            """,
        )
        current_period = _period_key(_utc_now(), granularity)
        for row in suggestion_rows:
            insert_rows.append(
                {
                    "term": row["term"],
                    "period": current_period,
                    "granularity": granularity,
                    "search_count": int(row["frequency"] or 0),
                    "result_count": None,
                    "trend_score": float(row["frequency"] or 0),
                    "source": "search",
                }
            )

    _safe_execute_many(
        db,
        """
        INSERT INTO archive_search_trends (
            term, period, granularity, search_count, result_count, trend_score, source, calculated_at
        ) VALUES (
            :term, :period, :granularity, :search_count, :result_count, :trend_score, :source, now()
        )
        """,
        insert_rows,
    )
    return {"rows": len(insert_rows)}


def refresh_period_summaries(db, granularity: str = "month", limit: int | None = 120):
    if granularity not in {"month", "week"}:
        granularity = "month"

    _safe_execute(
        db,
        "DELETE FROM archive_period_summaries WHERE granularity = :granularity",
        {"granularity": granularity},
    )

    video_rows = _safe_mappings(
        db,
        f"""
        SELECT
            v.id AS video_id,
            v.youtube_id,
            v.title,
            v.duration_seconds,
            v.state,
            v.caption_ingest_state,
            v.diarization_state,
            v.uploaded_at,
            v.broadcast_date,
            v.broadcast_date_source,
            v.broadcast_kind,
            v.created_at,
            v.updated_at,
            v.channel_name,
            v.language,
            v.category,
            EXISTS (SELECT 1 FROM segments s WHERE s.video_id = v.id) AS has_whisper_transcript,
            EXISTS (SELECT 1 FROM youtube_transcripts yt WHERE yt.video_id = v.id) AS has_youtube_transcript,
            COALESCE((v.broadcast_date::timestamp AT TIME ZONE 'UTC'), v.created_at) AS when_at
        FROM videos v
        WHERE ({ARCHIVE_VIDEO_FILTER_SQL})
          AND v.broadcast_date IS NOT NULL AND v.broadcast_kind <> 'no_stream'
        ORDER BY (v.broadcast_date::timestamp AT TIME ZONE 'UTC') DESC NULLS LAST
        """,
    )
    video_metadata_map = _safe_video_metadata_map(db, [row["video_id"] for row in video_rows])
    for row in video_rows:
        metadata = video_metadata_map.get(str(row["video_id"]), {"people": [], "tags": []})
        row["people"] = metadata.get("people", [])
        row["tags"] = metadata.get("tags", [])

    mention_rows = _safe_mappings(
        db,
        f"""
        SELECT
            m.topic_id,
            t.slug AS topic_slug,
            t.label AS topic_label,
            m.video_id,
            v.youtube_id,
            v.title,
            v.duration_seconds,
            v.state,
            v.caption_ingest_state,
            v.diarization_state,
            v.uploaded_at,
            v.broadcast_date,
            v.broadcast_date_source,
            v.broadcast_kind,
            v.created_at,
            v.updated_at,
            v.channel_name,
            v.language,
            v.category,
            m.segment_id,
            m.start_ms,
            m.end_ms,
            m.snippet,
            m.score,
            (v.broadcast_date::timestamp AT TIME ZONE 'UTC') AS when_at,
            EXISTS (SELECT 1 FROM segments s2 WHERE s2.video_id = v.id) AS has_whisper_transcript,
            EXISTS (SELECT 1 FROM youtube_transcripts yt WHERE yt.video_id = v.id) AS has_youtube_transcript
        FROM archive_topic_mentions m
        JOIN archive_topics t ON t.id = m.topic_id
        JOIN videos v ON v.id = m.video_id
        WHERE t.status = 'published' AND ({PUBLIC_LEGACY_MENTION})
        ORDER BY (v.broadcast_date::timestamp AT TIME ZONE 'UTC') DESC NULLS LAST, m.start_ms ASC
        """,
    )
    mention_metadata_map = _safe_video_metadata_map(db, [row["video_id"] for row in mention_rows])
    for row in mention_rows:
        metadata = mention_metadata_map.get(str(row["video_id"]), {"people": [], "tags": []})
        row["people"] = metadata.get("people", [])
        row["tags"] = metadata.get("tags", [])

    mentions_by_period: dict[str, list[dict]] = defaultdict(list)
    mentions_by_period_topic: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for row in mention_rows:
        period = _period_key(row.get("when_at"), granularity)
        if period is None:
            continue
        mentions_by_period[period].append(row)
        mentions_by_period_topic[(period, str(row["topic_id"]))].append(row)

    videos_by_period: dict[str, list[dict]] = defaultdict(list)
    for row in video_rows:
        period = _period_key(row.get("when_at"), granularity)
        if period is None:
            continue
        videos_by_period[period].append(row)

    periods = sorted(set(videos_by_period) | set(mentions_by_period), reverse=True)[:limit]
    insert_rows: list[dict] = []
    for period in periods:
        videos = videos_by_period.get(period, [])
        mentions = mentions_by_period.get(period, [])
        evidence_payload = []
        public_mentions = [
            row for row in mentions if alias_matches_text(row.get("topic_label") or "", row.get("snippet") or "")
        ]
        for row in public_mentions[:5]:
            evidence_payload.append(
                {
                    "topic": row.get("topic_label"),
                    "video_id": str(row["video_id"]),
                    "youtube_id": row.get("youtube_id"),
                    "title": row.get("title"),
                    "start_ms": int(row["start_ms"] or 0),
                    "end_ms": int(row["end_ms"] or 0),
                    "snippet": row.get("snippet"),
                }
            )
        snippets = [entry["snippet"] for entry in evidence_payload if entry.get("snippet")]
        topic_names = list(dict.fromkeys(str(row["topic_label"]) for row in public_mentions if row.get("topic_label")))
        summary_parts = [f"{_period_label(period, granularity)}: {len(videos)} videos."]
        if topic_names:
            summary_parts.append(f"Topics: {', '.join(topic_names[:3])}.")
        if snippets:
            summary_parts.append("Evidence: " + " | ".join(snippets[:3]))
        insert_rows.append(
            {
                "period": period,
                "granularity": granularity,
                "video_count": len(videos),
                "total_duration_seconds": int(sum(int(row.get("duration_seconds") or 0) for row in videos)),
                "summary": " ".join(summary_parts),
                "evidence": json.dumps(evidence_payload),
            }
        )

    _safe_execute_many(
        db,
        """
        INSERT INTO archive_period_summaries (
            period, granularity, video_count, total_duration_seconds, summary, evidence, calculated_at
        ) VALUES (
            :period, :granularity, :video_count, :total_duration_seconds, :summary, CAST(:evidence AS jsonb), now()
        )
        """,
        insert_rows,
    )
    return {"rows": len(insert_rows)}


def refresh_archive_intelligence(db, quick: bool = False):
    # Titles can change after ingest; keep derived broadcast dates current
    # before anything is bucketed by them.
    stats = {"broadcast_dates_updated": refresh_broadcast_dates(db)}
    for prefix, result in (
        ("seed", seed_archive_topics(db)),
        ("seed_periods", seed_named_periods(db)),
    ):
        for key, value in result.items():
            stats[f"{prefix}_{key}"] = value

    # Later refresh steps intentionally use defensive helpers that can rollback
    # on optional-table/query failures. Persist seeded topics/periods first so a
    # later rollback cannot erase parent rows while downstream stats still hold
    # their IDs in memory.
    db.commit()

    for prefix, result in (
        ("hide_stop", hide_automatic_stop_topics(db)),
        ("auto", autopublish_search_topics(db, limit=20)),
        ("mentions", refresh_topic_mentions(db, segment_limit=1000 if quick else None)),
        ("topic_stats", refresh_topic_period_stats(db, granularity="month")),
        ("topic_stats_week", refresh_topic_period_stats(db, granularity="week")),
        ("named_period_stats", refresh_named_period_stats(db)),
        ("search_trends", refresh_search_trends(db, granularity="week")),
        ("period_summaries", refresh_period_summaries(db, granularity="month", limit=None if not quick else 72)),
        ("period_summaries_week", refresh_period_summaries(db, granularity="week", limit=None if not quick else 72)),
    ):
        for key, value in result.items():
            stats[f"{prefix}_{key}"] = value
    return stats


def _topic_evidence_for_period(db, topic_id, period: str, granularity: str, limit: int = 2):
    rows = _safe_mappings(
        db,
        f"""
        SELECT
            m.topic_id,
            m.video_id,
            v.youtube_id,
            v.title,
            v.duration_seconds,
            v.state,
            v.caption_ingest_state,
            v.diarization_state,
            v.uploaded_at,
            v.broadcast_date,
            v.broadcast_date_source,
            v.broadcast_kind,
            v.created_at,
            v.updated_at,
            v.channel_name,
            v.language,
            v.category,
            m.start_ms,
            m.end_ms,
            m.snippet,
            EXISTS (SELECT 1 FROM segments s2 WHERE s2.video_id = v.id) AS has_whisper_transcript,
            EXISTS (SELECT 1 FROM youtube_transcripts yt WHERE yt.video_id = v.id) AS has_youtube_transcript,
            (v.broadcast_date::timestamp AT TIME ZONE 'UTC') AS when_at
        FROM archive_topic_mentions m
        JOIN archive_topics t ON t.id = m.topic_id
        JOIN videos v ON v.id = m.video_id
        WHERE m.topic_id = :topic_id AND ({PUBLIC_LEGACY_MENTION})
        ORDER BY (v.broadcast_date::timestamp AT TIME ZONE 'UTC') DESC NULLS LAST, m.start_ms ASC
        """,
        {"topic_id": topic_id},
    )
    filtered = [row for row in rows if _period_key(row.get("when_at"), granularity) == period]
    return [_evidence_from_row(row, topic=None) for row in filtered[:limit]]


def _latest_named_period_slug(db) -> str | None:
    options = list_period_options(db, kind="month", limit=1).periods
    if options:
        return options[0].slug
    options = list_period_options(db, limit=1).periods
    return options[0].slug if options else None


def get_named_period_intelligence(db, period_slug: str, topic_limit: int = 8) -> ArchiveIntelligenceResponse | None:
    summary = archive_repository.get_summary(db, recent_limit=6, popular_limit=max(topic_limit, 8))
    period_rows = _named_period_row_by_slug(db, period_slug)
    if not period_rows:
        return None
    period_row = period_rows[0]
    period_option = _period_option_from_row(period_row)
    period_intelligence = _period_intelligence_from_row(period_row, topic_limit=topic_limit)
    period_intelligence = _scope_named_period_intelligence(period_intelligence, period_option)
    period_intelligence = _with_named_period_fallback_topics(db, period_intelligence, topic_limit=topic_limit)
    label_cards = published_label_cards_for_period(
        db, period_option.date_from, period_option.date_to, limit=topic_limit
    )
    period_intelligence = period_intelligence.model_copy(
        update={"top_topics": merge_label_topic_cards(period_intelligence.top_topics, label_cards, topic_limit)}
    )

    top_topic_cards = period_intelligence.top_topics[:topic_limit]
    top_topic_labels = {topic.label.lower() for topic in top_topic_cards}
    trending_searches = [
        ArchiveTrendingSearch(
            term=topic.label, frequency=topic.total_moments, trend_score=topic.trend_score, source="hybrid"
        )
        for topic in top_topic_cards
    ]
    search_trends_rows = _safe_mappings(
        db,
        """
        SELECT term, period, granularity, search_count, result_count, trend_score, source
        FROM archive_search_trends
        ORDER BY trend_score DESC, search_count DESC, term ASC
        """,
    )
    search_trends: list[ArchiveTrendingSearch] = []
    for row in search_trends_rows:
        period_value = row.get("period")
        if period_value is None:
            continue
        if isinstance(period_value, str):
            period_start = _period_start(period_value, row.get("granularity") or "week")
            if period_start is None:
                continue
            period_date = period_start.date()
        else:
            maybe_period_date = _as_date(period_value)
            if maybe_period_date is None:
                continue
            period_date = maybe_period_date
        if not (period_option.date_from <= period_date <= period_option.date_to):
            continue
        search_trends.append(
            ArchiveTrendingSearch(
                term=row["term"],
                frequency=int(row.get("search_count") or 0),
                trend_score=float(row.get("trend_score") or 0),
                source=row.get("source") or "search",
            )
        )

    for item in search_trends:
        if item.term.lower() not in top_topic_labels:
            trending_searches.append(item)
    trending_searches = sorted(trending_searches, key=lambda item: item.trend_score, reverse=True)[
        : max(topic_limit, 8)
    ]
    suggested_searches = trending_searches[: max(topic_limit, len(SEED_TOPICS))]
    period_options = list_period_options(db).periods

    return attach_archive_facets(
        ArchiveIntelligenceResponse(
            summary=summary,
            exploration_modes=["periods", "topics", "trending", "suggested"],
            trending_searches=trending_searches,
            suggested_searches=suggested_searches,
            topic_cards=top_topic_cards,
            periods=[period_intelligence],
            selected_period=period_option,
            period_options=period_options,
            query_time_ms=None,
        ),
        db=db,
    )


def get_durable_archive_intelligence(
    db,
    *,
    topic_limit: int = 8,
    period_limit: int = 8,
    granularity: str = "month",
    date_from: date | datetime | None = None,
    date_to: date | datetime | None = None,
    period_slug: str | None = None,
) -> ArchiveIntelligenceResponse | None:
    if granularity not in {"month", "week"}:
        granularity = "month"
    # An explicit range or week view asks for calendar buckets; only fall back
    # to the latest named period when nothing narrower was requested.
    custom_range = date_from is not None or date_to is not None
    wants_named_period = period_slug is not None or (not custom_range and granularity == "month")
    if (
        wants_named_period
        and _table_has_rows(db, "archive_named_periods")
        and _table_has_rows(db, "archive_named_period_stats")
    ):
        named_period_slug = period_slug or _latest_named_period_slug(db)
        named = (
            get_named_period_intelligence(db, named_period_slug, topic_limit=topic_limit) if named_period_slug else None
        )
        if named is not None:
            return named
    if not (
        _table_has_rows(db, "archive_topics")
        and _table_has_rows(db, "archive_topic_mentions")
        and _table_has_rows(db, "archive_topic_period_stats")
        and _table_has_rows(db, "archive_period_summaries")
    ):
        return None

    summary = archive_repository.get_summary(db, recent_limit=6, popular_limit=max(topic_limit, 8))
    topics = _get_topics(db)
    if not topics:
        return None

    topic_ids = [row["id"] for row in topics]
    topic_placeholders, topic_params = _in_clause("topic_id", topic_ids)
    mentions_rows = _safe_mappings(
        db,
        f"""
        SELECT
            m.topic_id,
            t.slug AS topic_slug,
            t.label AS topic_label,
            t.description,
            t.source,
            t.status,
            t.is_editable,
            m.video_id,
            v.youtube_id,
            v.title,
            v.duration_seconds,
            v.state,
            v.caption_ingest_state,
            v.diarization_state,
            v.uploaded_at,
            v.broadcast_date,
            v.broadcast_date_source,
            v.broadcast_kind,
            v.created_at,
            v.updated_at,
            v.channel_name,
            v.language,
            v.category,
            m.segment_id,
            m.start_ms,
            m.end_ms,
            m.snippet,
            m.score,
            m.occurred_at,
            EXISTS (SELECT 1 FROM segments s2 WHERE s2.video_id = v.id) AS has_whisper_transcript,
            EXISTS (SELECT 1 FROM youtube_transcripts yt WHERE yt.video_id = v.id) AS has_youtube_transcript,
            (v.broadcast_date::timestamp AT TIME ZONE 'UTC') AS when_at
        FROM archive_topic_mentions m
        JOIN archive_topics t ON t.id = m.topic_id
        JOIN videos v ON v.id = m.video_id
        WHERE m.topic_id IN ({topic_placeholders})
          AND t.status = 'published' AND ({PUBLIC_LEGACY_MENTION})
          AND v.broadcast_kind IS DISTINCT FROM 'no_stream'
        ORDER BY (v.broadcast_date::timestamp AT TIME ZONE 'UTC') DESC NULLS LAST, m.start_ms ASC
        """,
        topic_params,
    )
    mention_metadata_map = _safe_video_metadata_map(db, [row["video_id"] for row in mentions_rows])
    _attach_video_metadata(mentions_rows, mention_metadata_map)
    if date_from is not None:
        lower = _coerce_datetime(date_from)
        mentions_rows = [row for row in mentions_rows if row.get("when_at") is not None and row["when_at"] >= lower]
    if date_to is not None:
        upper = _coerce_datetime(date_to, end=True)
        mentions_rows = [row for row in mentions_rows if row.get("when_at") is not None and row["when_at"] < upper]

    mentions_by_topic: dict[str, list[dict]] = defaultdict(list)
    mentions_by_period: dict[str, list[dict]] = defaultdict(list)
    for row in mentions_rows:
        mentions_by_topic[str(row["topic_id"])].append(row)
        period = _period_key(row.get("when_at"), granularity)
        if period:
            mentions_by_period[period].append(row)

    topic_rows_by_id = {str(row["id"]): row for row in topics}
    topic_aggregate: dict[str, dict] = defaultdict(
        lambda: {"mention_count": 0, "video_count": 0, "recent_mentions_90d": 0, "trend_score": 0.0}
    )
    stats_by_period: dict[str, list[dict]] = defaultdict(list)
    recent_cutoff = _utc_now() - timedelta(days=90)
    for period, rows in mentions_by_period.items():
        by_topic: dict[str, list[dict]] = defaultdict(list)
        for row in rows:
            by_topic[str(row["topic_id"])].append(row)
        for topic_id, matches in by_topic.items():
            video_count = len({row["video_id"] for row in matches})
            recent_count = sum(row["when_at"] >= recent_cutoff for row in matches)
            trend_score = len(matches) + 2 * recent_count
            stats_by_period[period].append(
                {
                    "topic_id": topic_id,
                    "mention_count": len(matches),
                    "video_count": video_count,
                    "recent_mentions_90d": recent_count,
                    "trend_score": trend_score,
                }
            )
            agg = topic_aggregate[topic_id]
            agg["mention_count"] += len(matches)
            agg["video_count"] += video_count
            agg["recent_mentions_90d"] += recent_count
            agg["trend_score"] += trend_score

    topic_cards: list[ArchiveTopicCard] = []
    for topic_id, agg in sorted(topic_aggregate.items(), key=lambda item: item[1]["trend_score"], reverse=True)[
        :topic_limit
    ]:
        topic_row = topic_rows_by_id.get(topic_id)
        if topic_row is None:
            continue
        evidence_rows = _public_topic_evidence_rows(mentions_by_topic.get(topic_id, []), topic_row["label"], 2)
        evidence = [_evidence_from_row(row, topic=topic_row["label"]) for row in evidence_rows]
        snippets = [moment.snippet for moment in evidence]
        related_topics = []
        haystack = " ".join(snippets).lower()
        for other in topics:
            if str(other["id"]) == topic_id:
                continue
            if any(
                alias_matches_text((alias_row or {}).get("alias", ""), haystack)
                for alias_row in _as_list(other.get("aliases"))
            ):
                related_topics.append(other["label"])
        topic_cards.append(
            ArchiveTopicCard(
                slug=topic_row["slug"],
                label=topic_row["label"],
                kind=None,
                source=topic_row["source"],
                status=topic_row.get("status") or "published",
                is_editable=bool(topic_row.get("is_editable", True)),
                aliases=[
                    str((alias_row or {})["alias"])
                    for alias_row in _as_list(topic_row.get("aliases"))
                    if (alias_row or {}).get("alias")
                ],
                total_moments=int(agg["mention_count"]),
                total_videos=int(agg["video_count"]),
                recent_mentions_90d=int(agg["recent_mentions_90d"]),
                trend_score=float(agg["trend_score"]),
                related_topics=related_topics[:3],
                evidence=evidence,
            )
        )

    label_cards = published_label_cards_for_period(db, date_from, date_to, limit=topic_limit)
    topic_cards = merge_label_topic_cards(
        sorted(topic_cards, key=lambda topic: topic.trend_score, reverse=True), label_cards, topic_limit
    )

    topic_search_trends = [
        ArchiveTrendingSearch(
            term=topic.label, frequency=topic.total_moments, trend_score=topic.trend_score, source="hybrid"
        )
        for topic in topic_cards
    ]
    search_trends_rows = _safe_mappings(
        db,
        """
        SELECT term, period, granularity, search_count, result_count, trend_score, source
        FROM archive_search_trends
        WHERE granularity = :granularity
        ORDER BY trend_score DESC, search_count DESC, term ASC
        """,
        {"granularity": granularity},
    )
    search_trends_rows = [
        row for row in search_trends_rows if _within_period_range(row["period"], granularity, date_from, date_to)
    ]
    search_trends = [
        ArchiveTrendingSearch(
            term=row["term"],
            frequency=int(row.get("search_count") or 0),
            trend_score=float(row.get("trend_score") or 0),
            source=row.get("source") or "search",
        )
        for row in search_trends_rows
    ]
    trending_searches: list[ArchiveTrendingSearch] = []
    seen_terms: set[str] = set()
    for item in [*search_trends, *topic_search_trends]:
        key = item.term.lower()
        if key in seen_terms:
            continue
        trending_searches.append(item)
        seen_terms.add(key)
    trending_searches = sorted(trending_searches, key=lambda item: item.trend_score, reverse=True)[
        : max(topic_limit, 8)
    ]

    suggested_searches: list[ArchiveTrendingSearch] = []
    seen_terms.clear()
    for item in [*topic_search_trends, *search_trends]:
        key = item.term.lower()
        if key in seen_terms:
            continue
        suggested_searches.append(
            ArchiveTrendingSearch(
                term=item.term, frequency=item.frequency, trend_score=item.trend_score, source=item.source
            )
        )
        seen_terms.add(key)
        if len(suggested_searches) >= max(topic_limit, len(SEED_TOPICS)):
            break

    period_rows = _safe_mappings(
        db,
        """
        SELECT period, granularity, video_count, total_duration_seconds, summary, evidence, calculated_at
        FROM archive_period_summaries
        WHERE granularity = :granularity
        ORDER BY period DESC, calculated_at DESC
        """,
        {"granularity": granularity},
    )
    period_rows = [row for row in period_rows if _within_period_range(row["period"], granularity, date_from, date_to)]
    periods: list[ArchivePeriodIntelligence] = []
    day_index = load_day_index(db)
    for row in period_rows[:period_limit]:
        period = str(row["period"] or "")
        if not period:
            continue
        period_topic_stats = stats_by_period[period]
        period_start = _period_start(period, granularity)
        period_end = None
        if period_start is not None:
            period_end = period_start + (
                timedelta(days=7)
                if granularity == "week"
                else timedelta(days=calendar.monthrange(period_start.year, period_start.month)[1])
            )
        period_top_topics: list[ArchiveTopicCard] = []
        for stat_row in sorted(period_topic_stats, key=lambda item: float(item.get("trend_score") or 0), reverse=True)[
            :3
        ]:
            topic_row = topic_rows_by_id.get(str(stat_row["topic_id"]))
            if topic_row is None:
                continue
            evidence_rows = _public_topic_evidence_rows(
                [
                    ev_row
                    for ev_row in mentions_by_period.get(period, [])
                    if str(ev_row["topic_id"]) == str(stat_row["topic_id"])
                ],
                topic_row["label"],
                1,
            )
            evidence = [_evidence_from_row(ev_row, topic=topic_row["label"]) for ev_row in evidence_rows]
            period_top_topics.append(
                ArchiveTopicCard(
                    slug=topic_row["slug"],
                    label=topic_row["label"],
                    kind=None,
                    source=topic_row["source"],
                    status=topic_row.get("status") or "published",
                    is_editable=bool(topic_row.get("is_editable", True)),
                    aliases=[
                        str((alias_row or {})["alias"])
                        for alias_row in _as_list(topic_row.get("aliases"))
                        if (alias_row or {}).get("alias")
                    ],
                    total_moments=int(stat_row.get("mention_count") or 0),
                    total_videos=int(stat_row.get("video_count") or 0),
                    recent_mentions_90d=int(stat_row.get("recent_mentions_90d") or 0),
                    trend_score=float(stat_row.get("trend_score") or 0),
                    related_topics=[],
                    evidence=evidence,
                )
            )
        period_top_topics = merge_label_topic_cards(
            period_top_topics,
            published_label_cards_for_period(db, period_start, period_end, limit=3) if period_start is not None else [],
            3,
        )
        evidence_payload = _as_list(row.get("evidence"))
        period_evidence: list[ArchiveEvidenceMoment] = []
        for item in evidence_payload:
            if not isinstance(item, dict):
                continue
            video_row = next(
                (
                    candidate
                    for candidate in mentions_by_period.get(period, [])
                    if str(candidate["video_id"]) == str(item.get("video_id"))
                    and int(candidate["start_ms"] or 0) == int(item.get("start_ms") or 0)
                ),
                None,
            )
            if video_row is None:
                continue
            period_evidence.append(
                _evidence_from_row(
                    {
                        **video_row,
                        "start_ms": item.get("start_ms"),
                        "end_ms": item.get("end_ms"),
                        "snippet": item.get("snippet"),
                    },
                    topic=item.get("topic"),
                )
            )
        if not period_evidence:
            period_evidence = [
                _evidence_from_row(row_item, topic=row_item.get("topic_label"))
                for row_item in mentions_by_period.get(period, [])[:5]
            ]
        period_videos: list[dict] = []
        seen_video_ids: set[str] = set()
        for row_item in mentions_by_period.get(period, []):
            video_id = str(row_item["video_id"])
            if video_id in seen_video_ids:
                continue
            seen_video_ids.add(video_id)
            period_videos.append(row_item)
        periods.append(
            ArchivePeriodIntelligence(
                period=period,
                label=_period_label(period, granularity),
                video_count=int(row.get("video_count") or 0),
                total_duration_seconds=int(row.get("total_duration_seconds") or 0),
                coverage=_period_key_coverage(day_index, period, granularity),
                videos=[_video_from_row(video_row) for video_row in period_videos[:3]],
                top_topics=period_top_topics,
                summary=row.get("summary") or "",
                evidence=period_evidence,
            )
        )

    period_options = list_period_options(db).periods
    selected_period = None
    if not custom_range:
        selected_period = next((option for option in period_options if option.kind == granularity), None)

    return attach_archive_facets(
        ArchiveIntelligenceResponse(
            summary=summary,
            exploration_modes=["timeline", "topics", "trending", "suggested"],
            trending_searches=trending_searches,
            suggested_searches=suggested_searches,
            topic_cards=topic_cards,
            periods=periods,
            selected_period=selected_period,
            period_options=period_options,
            query_time_ms=None,
        ),
        db=db,
    )
