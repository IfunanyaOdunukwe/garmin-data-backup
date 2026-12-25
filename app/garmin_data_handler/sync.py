"""Backup workflow: check person folders, plan missing dates, download, store, log."""

from __future__ import annotations

import logging
import time
import traceback
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterator

import requests
from garmin_personal_api import (GarminPersonalApiClient, GarminPersonalApiError, HttpError,
                                 PersonalApiAuthenticator)

try:
    import fcntl
except ImportError:  # Windows: no protection against two syncs at once
    fcntl = None

from . import db
from .datasets import ACTIVITY_DETAIL, ACTIVITY_WORKOUTS, BY_NAME, DATASETS, Dataset

API_KEY_FILE = "api_key.txt"
LOG_FILE = "sync.log"
MISSING_LOG_FILE = "missing_data.log"
DB_FILE = "garmin.sqlite"
DATASETS_FILE = "datasets.txt"
START_DATE_FILE = "start_date.txt"
TOKEN_FILE = "token.json"
LOCK_FILE = "sync.lock"

REFETCH_DAYS = 7  # Garmin finalizes recent days later (sleep, HRV), so these are always downloaded again
MAX_LATE_DAYS = 30  # how long to keep asking for days the watch has not synced yet
PAGE_SIZE = 99  # Garmin's default
EARLIEST = date(2000, 1, 1)

log = logging.getLogger("garmin_data_handler")


class StopRun(Exception):
    """Further requests are pointless now. Stop this person; the next run continues."""


class AuthError(StopRun):
    """The API key or token is not accepted."""


def is_server_error(e: Exception) -> bool:
    """Garmin failed on this request. A smaller date range may still work."""
    return isinstance(e, requests.ReadTimeout) or isinstance(e, HttpError) and e.status_code >= 500


def describe(e: Exception) -> str:
    """Error text for logs. Without Garmin's response, which can hold personal data."""
    if isinstance(e, HttpError):
        return f"{e.method} {e.url} returned HTTP {e.status_code}"
    return str(e)


# ---------- planning ----------

def plan(origin: date, today: date, covered: set[date], max_days: int,
         refetch_days: int = REFETCH_DAYS) -> list[tuple[date, date]]:
    """Return inclusive date chunks still to download, max ``max_days`` long."""
    window_start = today - timedelta(days=refetch_days - 1)
    chunks: list[tuple[date, date]] = []
    d = origin
    while d <= today:
        if d not in covered or d >= window_start:
            if chunks and (d - chunks[-1][1]).days == 1 and (d - chunks[-1][0]).days < max_days:
                chunks[-1] = (chunks[-1][0], d)
            else:
                chunks.append((d, d))
        d += timedelta(days=1)
    return chunks


# ---------- API with retry ----------

class Api:
    """Garmin client that waits and tries again, and ends the run when Garmin is not available."""

    PROBE = "/userprofile-service/userprofile/settings"  # small request that shows whether Garmin answers at all

    def __init__(self, person_dir: Path, api_key: str):
        self._key = api_key
        self._auth = PersonalApiAuthenticator(bearer_token_cache_file=person_dir / TOKEN_FILE)
        self._server_errors: dict[str, int] = {}  # service -> failed requests in a row
        self.client = GarminPersonalApiClient(self._token())

    def _token(self, force_refresh: bool = False) -> str:
        try:
            return self._retry("token", self._auth.obtain_token, self._key, force_refresh=force_refresh).access_token
        except HttpError as e:
            if e.status_code in (400, 401, 403):
                raise AuthError(f"API key rejected: HTTP {e.status_code}") from e
            raise StopRun(f"no access token: HTTP {e.status_code}") from e
        except (requests.RequestException, GarminPersonalApiError) as e:
            raise StopRun(f"no access token: {type(e).__name__}") from e

    def _call(self, service: str, fn, *args, **kwargs) -> Any:
        try:
            return self._retry(service, fn, *args, **kwargs)
        except HttpError as e:
            if e.status_code != 401:
                raise
        self.client.update_bearer_token(self._token(force_refresh=True))
        try:
            return self._retry(service, fn, *args, **kwargs)
        except HttpError as e:
            if e.status_code == 401:
                raise AuthError("HTTP 401 after token refresh") from e
            raise

    def _retry(self, service: str, fn, *args, **kwargs) -> Any:
        attempt = 0
        while True:
            try:
                result = fn(*args, **kwargs)
                self._server_errors.pop(service, None)
                return result
            except requests.JSONDecodeError:
                raise  # an answer, but not JSON: asking again does not help
            except (HttpError, requests.RequestException) as e:
                reason = f"HTTP {e.status_code}" if isinstance(e, HttpError) else type(e).__name__
                if is_server_error(e):
                    # Retry briefly, then the caller splits the range into smaller parts.
                    # A service that keeps failing while others work gets no more waiting.
                    if attempt >= 2 or self._server_errors.get(service, 0) >= 3:
                        self._count_server_error(service)
                        raise
                elif isinstance(e, HttpError) and e.status_code != 429:
                    raise
                elif attempt >= 5:
                    raise StopRun(f"{reason} after {attempt + 1} attempts") from e
            self._wait(attempt, reason)
            attempt += 1

    def _count_server_error(self, service: str) -> None:
        """After every third failure in a row, end the run if the whole of Garmin is down."""
        count = self._server_errors[service] = self._server_errors.get(service, 0) + 1
        if count % 3 or service == "token":
            return
        try:
            self.client.get(self.PROBE)
        except (HttpError, requests.RequestException) as e:
            if not isinstance(e, HttpError) or e.status_code >= 500 or e.status_code == 429:
                raise StopRun("Garmin is not available") from e

    @staticmethod
    def _wait(attempt: int, reason: str) -> None:
        seconds = min(300, 10 * 2 ** attempt)
        log.warning("%s, retry in %ss", reason, seconds)
        time.sleep(seconds)

    def get(self, path: str, params: dict | None = None) -> Any:
        try:
            return self._call(path.split("/")[1], self.client.get, path, params=params or None)
        except HttpError as e:
            if e.status_code == 404:  # Garmin uses 404 for "no data for this day"
                return None
            raise

    def download(self, activity_id: str) -> bytes | None:
        try:
            return self._call("download-service", self.client.download_activity, activity_id)
        except HttpError as e:
            if e.status_code == 404:  # e.g. manual activity: no original file
                return None
            raise


# ---------- person folder ----------

def datasets_template() -> str:
    lines = ["# Garmin data sets to back up. Put # in front of a line to turn it off.",
             "# Turning a data set on later downloads its full history.", ""]
    lines += [f"{'' if d.default_on else '#'}{d.name:<20}# {d.cost}" if d.cost else d.name
              for d in DATASETS]
    return "\n".join(lines) + "\n"


def read_datasets(path: Path) -> list[Dataset]:
    enabled = []
    for line in path.read_text().splitlines():
        name = line.split("#", 1)[0].strip()
        if not name:
            continue
        if name not in BY_NAME:
            log.warning("Unknown data set in %s: %s", path.name, name)
            continue
        enabled.append(BY_NAME[name])
    return enabled


def prepare(person_dir: Path) -> str | None:
    """Create missing files. Return the API key, or None when it is still empty."""
    key_file = person_dir / API_KEY_FILE
    if not key_file.exists():
        key_file.touch(mode=0o600)
    key_file.chmod(0o600)
    for name in (LOG_FILE, DB_FILE):  # health data: new files are only for the owner
        (person_dir / name).touch(mode=0o600)
    if not (person_dir / DATASETS_FILE).exists():
        (person_dir / DATASETS_FILE).write_text(datasets_template())
    db.connect(person_dir / DB_FILE).close()
    return key_file.read_text().strip() or None


@contextmanager
def person_lock(person_dir: Path) -> Iterator[bool]:
    """Yield False when another sync of this person is running. A crash or power cut releases the lock."""
    with (person_dir / LOCK_FILE).open("a") as f:
        try:
            if fcntl:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def _setup_logging(person_dir: Path) -> None:
    for h in list(log.handlers):
        log.removeHandler(h)
        h.close()
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    for h in (logging.FileHandler(person_dir / LOG_FILE), logging.StreamHandler()):
        h.setFormatter(fmt)
        log.addHandler(h)
    log.setLevel(logging.INFO)
    log.propagate = False


# ---------- download ----------

def summary_days(api: Api, start: date, end: date) -> list[date]:
    """Days with data in a range of daily summaries. Ranges that Garmin fails for are split."""
    try:
        resp = api.get("/usersummary-service/v2/dailysummaries",
                       {"startDate": start.isoformat(), "endDate": end.isoformat()})
    except (HttpError, requests.ReadTimeout) as e:
        if not is_server_error(e) or start >= end:
            raise
        mid = start + (end - start) // 2
        return summary_days(api, start, mid) + summary_days(api, mid + timedelta(days=1), end)
    return [date.fromisoformat(x["calendarDate"]) for x in (resp or {}).get("data") or []
            if x.get("includesWellnessData") or x.get("includesActivityData")]


def detect_origin(api: Api, today: date) -> date | None:
    """First day with data: oldest activity, or oldest daily summary found going back a year at a time.

    None when there is no data yet."""
    found = None
    oldest = api.get(BY_NAME["activities"].path,
                     {"start": 0, "limit": 1, "sortOrder": "asc", "excludeChildren": "false"})
    if oldest:
        found = date.fromisoformat(oldest[0]["startTimeLocal"][:10])
    end, empty_years = today, 0
    while empty_years < 2 and end > EARLIEST:
        start = end - timedelta(days=364)
        days = summary_days(api, start, end)
        if days:
            found, empty_years = min([*days, found or today]), 0
        else:
            empty_years += 1
        end = start - timedelta(days=1)
    return found


def fetch_chunk(api: Api, conn, ds: Dataset, start: date, end: date, today: date) -> int:
    values = {"start": start.isoformat(), "end": end.isoformat(),
              "date": start.isoformat(), "today": today.isoformat()}
    resp = api.get(ds.path.format(**values), {k: v.format(**values) for k, v in ds.params.items()})
    items = ds.rows(resp)
    keyed = [(key, item) for item in items if (key := ds.key(item, start.isoformat()))]
    if items and not keyed:
        raise ValueError("unexpected response: items without a date")
    if len(keyed) < len(items):
        log.warning("SKIP %s %s..%s: %d items without a date", ds.name, start, end, len(items) - len(keyed))
    for key, item in keyed:
        db.upsert(conn, ds, key, item)
    return len(keyed)


class ActivityFetcher:
    """Downloads activities. A part that fails (details, workouts, file) does not stop the rest."""

    def __init__(self, api: Api, conn, on_fail: Callable[[str, str, Exception], None]):
        self.api, self.conn, self.on_fail = api, conn, on_fail
        self._tried: set[str] = set()

    def fetch(self, ds: Dataset, start: date, end: date, refresh: bool) -> int:
        """List the activities of a date range and download their parts."""
        seen: set[str] = set()
        offset = 0
        while True:
            items = self.api.get(ds.path, {"start": offset, "limit": PAGE_SIZE, "startDate": start.isoformat(),
                                           "endDate": end.isoformat(), "excludeChildren": "false"}) or []
            # A page can be shorter than asked for, so only a page without new activities is the end.
            if all(str(item["activityId"]) in seen for item in items):
                return len(seen)
            for item in items:
                aid = str(item["activityId"])
                db.upsert(self.conn, ds, aid, item)
                self.conn.commit()  # no open transaction during the next downloads
                self.fetch_parts(aid, refresh)
                seen.add(aid)
            offset += len(items)

    def retry_missing(self) -> None:
        """Try missing parts again for a while after the activity was last listed."""
        for aid in db.incomplete_activities(self.conn, REFETCH_DAYS):
            if aid not in self._tried:
                self.fetch_parts(aid, refresh=False)

    def fetch_parts(self, aid: str, refresh: bool) -> None:
        self._tried.add(aid)
        for ds in (ACTIVITY_DETAIL, ACTIVITY_WORKOUTS):
            if refresh or not db.has_part(self.conn, ds.name, aid):
                self._part(aid, ds.name, lambda: self.api.get(ds.path.format(id=aid)),
                           lambda item: db.upsert(self.conn, ds, aid, item))
        if not db.has_part(self.conn, "activity_file", aid):
            self._part(aid, "activity_file", lambda: self.api.download(aid),
                       lambda data: db.save_file(self.conn, aid, data))

    def _part(self, aid: str, name: str, download: Callable[[], Any], save: Callable[[Any], None]) -> None:
        try:
            data = download()
            # None = Garmin has nothing. Never replace a saved part with that.
            if data is not None or not db.has_row(self.conn, name, aid):
                save(data)
            self.conn.commit()
        except StopRun:
            raise
        except Exception as e:
            self.conn.rollback()
            self.on_fail(name, aid, e)


@dataclass
class Result:
    person: str
    status: str = "ok"
    ok: int = 0
    failed: int = 0
    rows: int = 0
    origin: str = ""
    failures: list[str] = field(default_factory=list)
    # missing-data mode: data set -> (missing days found, still missing after the retrieval)
    missing: dict[str, tuple[int, int]] = field(default_factory=dict)


def sync_person(person_dir: Path, today: date | None = None, api_factory=Api,
                full: bool = False, missing_only: bool = False) -> Result:
    """``missing_only``: download only the days before today that have no row yet."""
    try:
        with person_lock(person_dir) as locked:
            if not locked:
                return Result(person_dir.name, status="skipped: another sync is running")
            return _sync_person(person_dir, today, api_factory, full, missing_only)
    except Exception as e:  # the folder or database cannot be used, so there may be no log either
        return Result(person_dir.name, status=f"failed: {type(e).__name__}: {describe(e)}")


def _sync_person(person_dir: Path, today: date | None, api_factory, full: bool, missing_only: bool) -> Result:
    res = Result(person_dir.name)
    api_key = prepare(person_dir)
    if api_key is None:
        res.status = f"needs API key: put it in {person_dir / API_KEY_FILE} and run again"
        return res
    _setup_logging(person_dir)
    today = today or date.today()
    run_id = datetime.now().strftime("%Y%m%dT%H%M%S")
    conn = db.connect(person_dir / DB_FILE)
    try:
        log.info("=== run %s for %s ===", run_id, person_dir.name)
        api = api_factory(person_dir, api_key)
        start_file = person_dir / START_DATE_FILE
        if start_file.exists() and start_file.read_text().strip():
            try:
                origin = date.fromisoformat(start_file.read_text().strip())
            except ValueError:
                raise StopRun(f"invalid date in {start_file} (use yyyy-MM-dd)") from None
        elif db.get_meta(conn, "origin_date"):
            origin = date.fromisoformat(db.get_meta(conn, "origin_date"))
        else:
            origin = detect_origin(api, today)
            if origin:
                db.set_meta(conn, "origin_date", origin.isoformat())
                conn.commit()
                log.info("Origin date detected: %s", origin)
            else:  # not saved: the watch may not have synced yet, so the next run looks again
                origin = today
                log.warning("No data found yet")
        res.origin = origin.isoformat()
        window_start = today - timedelta(days=REFETCH_DAYS - 1)
        datasets = read_datasets(person_dir / DATASETS_FILE)
        # Read once, before any download: days that arrive in this run are checked again in the next one.
        # With daily_summary turned off its last day is outdated, so the watch sync is unknown.
        data_until = db.last_data_day(conn) if BY_NAME["daily_summary"] in datasets else None

        def part_failed(name: str, activity_id: str, e: Exception) -> None:
            what = f"{name} of activity {activity_id}"
            db.log(conn, run_id, name, None, None, "failed", error=f"{what}: {describe(e)}"[:2000])
            conn.commit()
            res.failed += 1
            res.failures.append(f"{what}: {describe(e)[:200]}")
            log.warning("FAIL %s: %s", what, describe(e))

        activities = ActivityFetcher(api, conn, part_failed)

        for ds in datasets:
            gaps: set[date] = set()
            if missing_only:
                last = today - timedelta(days=1)
                if ds.kind not in ("range", "day") or ds.sparse:
                    continue
                gaps = db.missing_days(conn, ds, origin, last)
                if not gaps:
                    continue
                all_days = {origin + timedelta(days=i) for i in range((last - origin).days + 1)}
                chunks = plan(origin, last, all_days - gaps, ds.max_days, refetch_days=0)
            elif ds.kind == "once":
                chunks = [(today, today)]
            else:
                # The refetch window includes today, so a day's last download in it is REFETCH_DAYS - 1 days later.
                settled = set() if full else db.settled_days(conn, ds.name, REFETCH_DAYS - 1, MAX_LATE_DAYS)
                chunks = plan(origin, today, settled, ds.max_days)
            while chunks:
                start, end = chunks.pop(0)
                try:
                    if ds.kind == "activities":
                        n = activities.fetch(ds, start, end, refresh=full or end >= window_start)
                    else:
                        n = fetch_chunk(api, conn, ds, start, end, today)
                except StopRun:
                    raise
                except Exception as e:
                    conn.rollback()
                    # Garmin fails for some large ranges that work in smaller parts
                    if is_server_error(e) and start < end:
                        mid = start + (end - start) // 2
                        chunks[:0] = [(start, mid), (mid + timedelta(days=1), end)]
                        log.warning("SPLIT %s %s..%s after %s", ds.name, start, end,
                                    f"HTTP {e.status_code}" if isinstance(e, HttpError) else type(e).__name__)
                        continue
                    db.log(conn, run_id, ds.name, start.isoformat(), end.isoformat(), "failed", error=describe(e)[:2000],
                           data_until=data_until)
                    conn.commit()
                    res.failed += 1
                    res.failures.append(f"{ds.name} {start}..{end}: {describe(e)[:200]}")
                    log.warning("FAIL %s %s..%s: %s", ds.name, start, end, describe(e))
                    continue
                db.log(conn, run_id, ds.name, start.isoformat(), end.isoformat(), "ok", rows=n,
                       data_until=data_until)
                conn.commit()
                res.ok += 1
                res.rows += n
                log.info("OK   %s %s..%s rows=%d", ds.name, start, end, n)
            if ds.kind == "activities":
                activities.retry_missing()
            if missing_only:
                res.missing[ds.name] = (len(gaps), len(db.missing_days(conn, ds, origin, last)))
                log.info("MISSING %s: %d days without data, %d left after retrieval",
                         ds.name, *res.missing[ds.name])
    except StopRun as e:
        res.status = f"{'auth failed' if isinstance(e, AuthError) else 'stopped'}: {e}"
        log.error("STOP %s: %s", person_dir.name, e)
    except Exception as e:  # the other people must still be backed up
        res.status = f"failed: {type(e).__name__}: {describe(e)}"
        log.error("STOP %s: %s\n%s", person_dir.name, res.status, "".join(traceback.format_tb(e.__traceback__)))
    finally:
        conn.close()
    log.info("=== done: ok=%d failed=%d rows=%d ===", res.ok, res.failed, res.rows)
    return res


def write_missing_report(person_root: Path, results: list[Result]) -> Path:
    """Append the outcome of a missing-data retrieval to one log file in the person root."""
    path = person_root / MISSING_LOG_FILE
    path.touch(mode=0o600)
    with path.open("a") as f:
        f.write(f"=== missing data retrieval {datetime.now().isoformat(timespec='seconds')} ===\n")
        for r in results:
            f.write(f"{r.person}: {r.status} | requests ok={r.ok} failed={r.failed} rows={r.rows}\n")
            for name, (found, left) in r.missing.items():
                f.write(f"  {name}: {found} missing days, {found - left} retrieved, {left} still missing\n")
            if not r.missing and r.status == "ok":
                f.write("  no missing days\n")
            for fail in r.failures:
                f.write(f"  FAIL {fail}\n")
    return path


def main(person_root: Path, missing: bool = False) -> int:
    person_root.mkdir(parents=True, exist_ok=True)
    people = sorted(p for p in person_root.iterdir() if p.is_dir() and not p.name.startswith("."))
    if not people:
        print(f"No person folders in {person_root}. Create {person_root}/<name>/ and run again.")
        return 1
    if missing:
        print(f"Missing data report: {write_missing_report(person_root, [sync_person(p, missing_only=True) for p in people])}")
    results = [sync_person(p) for p in people]
    print("\nSummary:")
    for r in results:
        print(f"  {r.person}: {r.status} | ok={r.ok} failed={r.failed} rows={r.rows}"
              + (f" | data from {r.origin}" if r.origin else ""))
        for f in r.failures[:5]:
            print(f"    - {f}")
        if len(r.failures) > 5:
            print(f"    ... {len(r.failures) - 5} more, see sync.log")
    return 0 if all(r.status == "ok" and not r.failed for r in results) else 1
