import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from garmin_personal_api import GarminPersonalApiError, HttpError

from garmin_data_handler import db, sync

D = date.fromisoformat


class PlanTest(unittest.TestCase):
    def test_full_history_split_by_max_days(self):
        chunks = sync.plan(D("2026-01-01"), D("2026-01-10"), set(), 4, refetch_days=1)
        self.assertEqual(chunks, [(D("2026-01-01"), D("2026-01-04")),
                                  (D("2026-01-05"), D("2026-01-08")),
                                  (D("2026-01-09"), D("2026-01-10"))])

    def test_only_gaps_and_refetch_window(self):
        covered = {D("2026-01-01") + timedelta(days=i) for i in range(10)} - {D("2026-01-03")}
        chunks = sync.plan(D("2026-01-01"), D("2026-01-10"), covered, 28, refetch_days=2)
        self.assertEqual(chunks, [(D("2026-01-03"), D("2026-01-03")),
                                  (D("2026-01-09"), D("2026-01-10"))])


class SettledDaysTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(Path(tempfile.mkdtemp()) / "test.sqlite")
        self.addCleanup(self.conn.close)

    def settled(self, start, end, finished, data_until):
        self.conn.execute("DELETE FROM sync_log")
        db.log(self.conn, "run", "sleep_daily", start, end, "ok", rows=1, data_until=data_until)
        self.conn.execute("UPDATE sync_log SET finished_at = ?", (finished + "T10:00:00+00:00",))
        return db.settled_days(self.conn, "sleep_daily", sync.REFETCH_DAYS - 1, sync.MAX_LATE_DAYS)

    def test_day_saved_before_backup_stopped_is_not_settled(self):
        self.assertEqual(self.settled("2026-01-10", "2026-01-10", "2026-01-10", "2026-01-10"), set())

    def test_day_settles_when_it_leaves_the_refetch_window(self):
        self.assertEqual(self.settled("2026-01-10", "2026-01-11", "2026-01-16", "2026-01-16"), {D("2026-01-10")})

    def test_days_wait_for_a_late_watch_sync(self):
        # last sync on 01-05: that day may be half complete, later ones only look empty
        self.assertEqual(self.settled("2026-01-04", "2026-01-10", "2026-01-20", "2026-01-05"), {D("2026-01-04")})

    def test_unused_watch_stops_waiting_after_max_late_days(self):
        self.assertEqual(self.settled("2026-01-10", "2026-01-12", "2026-02-10", "2026-01-05"),
                         {D("2026-01-10"), D("2026-01-11")})

    def test_old_log_rows_without_data_until_stay_settled(self):
        self.assertEqual(self.settled("2026-01-10", "2026-01-10", "2026-01-20", None), {D("2026-01-10")})


class FakeApi:
    """Answers every endpoint with one small item; fails steps once."""

    def __init__(self, person_dir, api_key):
        self.calls = []
        self.fail_steps = True
        self.last_watch_sync = ""  # daily summaries up to this date have watch data

    def get(self, path, params=None):
        self.calls.append(path)
        p = params or {}
        if "activities/search" in path:
            if p.get("sortOrder") == "asc":
                return [{"startTimeLocal": "2026-01-01 08:00:00"}]
            return [{"activityId": 7, "activityName": "Run"}] if p["start"] == 0 else []
        if "steps/daily" in path:
            if self.fail_steps:
                self.fail_steps = False
                raise HttpError(status_code=400, method="GET", url=path, response_text="bad")
            return [{"calendarDate": path.split("/")[-2], "totalSteps": 1000}]
        if "dailysummaries" in path:
            if p["startDate"] < "2026-01-01":
                return {"data": []}
            if p["startDate"] != p["endDate"]:
                raise HttpError(status_code=500, method="GET", url=path, response_text="")
            return {"data": [{"calendarDate": p["startDate"],
                              "includesWellnessData": p["startDate"] <= self.last_watch_sync}]}
        if "/hrv-service/hrv/2" in path:
            return {"hrvSummary": {"weeklyAvg": 50}, "hrvReadings": [{"hrvValue": 40}]}
        return None

    def download(self, activity_id):
        return b"PK-zip"


class SyncPersonTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.person = self.tmp / "anna"
        self.person.mkdir()

    def test_empty_person_root_stops(self):
        self.person.rmdir()
        self.assertEqual(sync.main(self.tmp), 1)

    def test_missing_key_creates_files_and_stops(self):
        res = sync.sync_person(self.person, api_factory=FakeApi)
        self.assertIn("needs API key", res.status)
        for name in ("api_key.txt", "sync.log", "garmin.sqlite", "datasets.txt"):
            self.assertTrue((self.person / name).exists(), name)
        self.assertEqual((self.person / "api_key.txt").stat().st_mode & 0o777, 0o600)

    def test_full_then_incremental(self):
        sync.prepare(self.person)
        (self.person / "api_key.txt").write_text("key\n")
        (self.person / "datasets.txt").write_text("steps_daily\nhrv_detail\n# spo2\nactivities\ndaily_summary\n")
        fake = FakeApi(None, None)
        today = D("2026-01-20")

        first = sync.sync_person(self.person, today=today, api_factory=lambda *a: fake)
        self.assertEqual(first.origin, "2026-01-01")
        self.assertEqual(first.failed, 1)  # first steps chunk
        self.assertFalse(any("spo2" in c for c in fake.calls))

        conn = sqlite3.connect(self.person / "garmin.sqlite")
        self.assertEqual(conn.execute("SELECT count(*) FROM hrv_detail").fetchone()[0], 20)
        self.assertEqual(conn.execute("SELECT json_extract(hrvSummary, '$.weeklyAvg') FROM hrv_detail LIMIT 1").fetchone()[0], 50)
        self.assertEqual(conn.execute("SELECT zip FROM activity_file WHERE _key='7'").fetchone()[0], b"PK-zip")
        self.assertGreater(conn.execute("SELECT count(*) FROM _catalog WHERE table_name='steps_daily'").fetchone()[0], 3)
        # 5xx ranges are split down to single days instead of failing
        self.assertEqual(conn.execute("SELECT count(*) FROM daily_summary").fetchone()[0], 20)

        fake.calls.clear()
        second = sync.sync_person(self.person, today=today, api_factory=lambda *a: fake)
        self.assertEqual(second.failed, 0)
        hrv_days = [c for c in fake.calls if c.startswith("/hrv-service/hrv/2")]
        self.assertEqual(len(hrv_days), sync.REFETCH_DAYS)  # only the refetch window
        steps = [c for c in fake.calls if "steps/daily" in c]
        self.assertEqual(steps, ["/usersummary-service/stats/steps/daily/2026-01-01/2026-01-20"])
        self.assertIn("FAIL steps_daily", (self.person / "sync.log").read_text())

    def test_two_week_gap_is_downloaded_again_until_the_watch_has_synced(self):
        sync.prepare(self.person)
        (self.person / "api_key.txt").write_text("key\n")
        (self.person / "datasets.txt").write_text("daily_summary\nhrv_detail\n")
        (self.person / "start_date.txt").write_text("2026-01-01\n")
        fake = FakeApi(None, None)

        def hrv_days(today, last_watch_sync):
            fake.calls.clear()
            fake.last_watch_sync = last_watch_sync
            with mock.patch.object(db, "_now", return_value=f"{today}T10:00:00+00:00"):
                res = sync.sync_person(self.person, today=D(today), api_factory=lambda *a: fake)
            self.assertEqual((res.status, res.failed), ("ok", 0))
            return [c.rsplit("/", 1)[1] for c in fake.calls if c.startswith("/hrv-service/hrv/2")]

        def days(first, last):
            return [(D(first) + timedelta(days=i)).isoformat() for i in range((D(last) - D(first)).days + 1)]

        self.assertEqual(hrv_days("2026-01-10", "2026-01-10"), days("2026-01-01", "2026-01-10"))
        # Backup off for two weeks, and the watch has not synced either: 01-05..01-10 were downloaded too early.
        self.assertEqual(hrv_days("2026-01-24", "2026-01-10"), days("2026-01-05", "2026-01-24"))
        # The watch syncs: everything from its previous last day on is downloaded again.
        self.assertEqual(hrv_days("2026-01-25", "2026-01-25"), days("2026-01-10", "2026-01-25"))
        # That run started without knowing about the sync, so the next one checks once more.
        self.assertEqual(hrv_days("2026-01-26", "2026-01-26"), days("2026-01-10", "2026-01-26"))
        # Back to normal: only the refetch window.
        self.assertEqual(hrv_days("2026-01-27", "2026-01-27"), days("2026-01-21", "2026-01-27"))

    def setup_person(self, datasets, start_date=None, name="anna"):
        person = self.tmp / name
        person.mkdir(exist_ok=True)
        sync.prepare(person)
        (person / "api_key.txt").write_text("key\n")
        (person / "datasets.txt").write_text(datasets)
        if start_date:
            (person / "start_date.txt").write_text(start_date)
        return person

    def test_origin_is_not_saved_until_there_is_data(self):
        self.setup_person("hrv_detail\n")
        empty = mock.Mock(**{"get.return_value": None})
        first = sync.sync_person(self.person, today=D("2026-01-20"), api_factory=lambda *a: empty)
        self.assertEqual((first.status, first.origin), ("ok", "2026-01-20"))
        fake = FakeApi(None, None)
        second = sync.sync_person(self.person, today=D("2026-01-21"), api_factory=lambda *a: fake)
        self.assertEqual(second.origin, "2026-01-01")
        self.assertIn("/hrv-service/hrv/2026-01-01", fake.calls)

    def test_origin_is_found_when_garmin_fails_for_large_ranges(self):
        def get(path, params):
            if "activities" in path:
                return []
            if params["startDate"] != params["endDate"]:
                raise HttpError(status_code=500, method="GET", url=path, response_text="")
            return {"data": [{"calendarDate": params["startDate"],
                              "includesWellnessData": "2025-11-05" <= params["startDate"]}]}
        self.assertEqual(sync.detect_origin(mock.Mock(get=get), D("2026-01-20")), D("2025-11-05"))

    def test_problem_with_one_person_does_not_stop_the_others(self):
        self.setup_person("hrv_detail\n", "2026/01/01")
        self.setup_person("hrv_detail\n", "2026-01-01", name="ben")
        self.setup_person("hrv_detail\n", "2026-01-01", name="carl")

        def factory(person_dir, key):
            if person_dir.name == "ben":
                raise RuntimeError("unexpected")
            return FakeApi(None, None)

        results = []
        run = sync.sync_person
        with mock.patch.object(sync, "sync_person", lambda p: results.append(
                run(p, today=D("2026-01-20"), api_factory=factory)) or results[-1]):
            self.assertEqual(sync.main(self.tmp), 1)
        self.assertIn("invalid date in", results[0].status)
        self.assertEqual(results[1].status, "failed: RuntimeError: unexpected")
        self.assertEqual((results[2].status, results[2].rows), ("ok", 20))
        self.assertIn("unexpected", (self.tmp / "ben" / "sync.log").read_text())

    def test_all_pages_of_activities_are_read_when_garmin_returns_short_pages(self):
        self.setup_person("activities\n", "2026-01-01")
        fake = FakeApi(None, None)
        ids = list(range(1, 251))
        get = fake.get
        fake.get = lambda path, params=None: (
            [{"activityId": i} for i in ids[params["start"]:params["start"] + 40]]
            if "activities/search" in path else get(path, params))
        res = sync.sync_person(self.person, today=D("2026-01-20"), api_factory=lambda *a: fake)
        self.assertEqual((res.failed, res.rows), (0, 250))

    def test_failed_activity_part_does_not_block_others_and_is_retried(self):
        self.setup_person("activities\n", "2026-01-01")
        broken = {"file": True, "detail": True}
        locked = []

        def get(path, params=None):
            if "search" in path:
                return [{"activityId": i} for i in (3, 2, 1)] if params["start"] == 0 else []
            if path.endswith("/2") and broken["detail"]:
                raise HttpError(status_code=400, method="GET", url=path, response_text="")
            return [] if path.endswith("workouts") else {"activityId": int(path.split("/")[-1])}

        def download(activity_id):
            other = sqlite3.connect(self.person / "garmin.sqlite", timeout=0)
            try:
                other.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError:
                locked.append(activity_id)
            other.close()
            if broken["file"] and activity_id == "3":
                raise GarminPersonalApiError("The original activity file response was empty")
            return None if broken["file"] and activity_id == "1" else b"PK"

        def run(day):
            api = mock.Mock(get=mock.Mock(side_effect=get), download=mock.Mock(side_effect=download))
            res = sync.sync_person(self.person, today=D(day), api_factory=lambda *a: api)
            return res, [c.args[0] for c in api.download.call_args_list]

        def query(sql):
            conn = sqlite3.connect(self.person / "garmin.sqlite")
            self.addCleanup(conn.close)
            return conn.execute(sql).fetchall()

        res, _ = run("2026-01-20")
        self.assertEqual((res.ok, res.rows, res.failed), (1, 3, 2))
        self.assertEqual(query("SELECT _key, zip FROM activity_file ORDER BY 1"), [("1", None), ("2", b"PK")])
        self.assertEqual(locked, [])  # other programs can write during downloads

        broken.update(file=False, detail=False)
        res, downloads = run("2026-02-20")
        self.assertEqual((res.failed, sorted(downloads)), (0, ["1", "3"]))
        self.assertEqual(query("SELECT count(*) FROM activity_file WHERE zip = x'504B'"), [(3,)])
        self.assertEqual(query("SELECT count(*) FROM activity_detail"), [(3,)])

    def test_saved_activity_details_are_not_replaced_by_nothing(self):
        self.setup_person("activities\n", "2026-01-01")
        fake = FakeApi(None, None)
        get = fake.get
        detail = [{"activityId": 7, "activityName": "Run"}, None]
        fake.get = lambda path, params=None: (
            detail.pop(0) if path == "/activity-service/activity/7" else get(path, params))
        for _ in range(2):
            sync.sync_person(self.person, today=D("2026-01-20"), api_factory=lambda *a: fake)
        self.assertEqual(detail, [])
        conn = sqlite3.connect(self.person / "garmin.sqlite")
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT activityName FROM activity_detail").fetchall(), [("Run",)])

    def test_second_sync_of_the_same_person_is_skipped(self):
        self.setup_person("hrv_detail\n", "2026-01-01")
        other = []

        def factory(*args):
            other.append(sync.sync_person(self.person, today=D("2026-01-20"), api_factory=FakeApi))
            return FakeApi(*args)

        first = sync.sync_person(self.person, today=D("2026-01-20"), api_factory=factory)
        self.assertEqual((other[0].status, other[0].ok), ("skipped: another sync is running", 0))
        self.assertEqual((first.status, first.ok), ("ok", 20))
        self.assertEqual(sync.sync_person(self.person, today=D("2026-01-20"), api_factory=FakeApi).status, "ok")

    def test_database_that_cannot_be_opened_is_reported(self):
        self.setup_person("hrv_detail\n", "2026-01-01")
        with mock.patch.object(db, "connect", side_effect=sqlite3.OperationalError("database is locked")):
            res = sync.sync_person(self.person, today=D("2026-01-20"), api_factory=FakeApi)
        self.assertEqual(res.status, "failed: OperationalError: database is locked")

    def test_unexpected_response_is_reported_and_tried_again(self):
        self.setup_person("daily_summary\nsteps_daily\nsleep_daily\nhrv_summary\nweight_daily\n", "2026-01-01")

        def run(answers):
            api = mock.Mock(get=lambda path, params=None: next(v for k, v in answers.items() if k in path))
            return sync.sync_person(self.person, today=D("2026-01-20"), api_factory=lambda *a: api)

        changed = run({"dailysummaries": {"summaries": [{}]}, "steps": {"message": "moved"},
                       "sleep": [{"day": "2026-01-02"}], "hrv": [], "weight": {"totalAverage": {}}})
        self.assertEqual([f.split(":")[0].split()[0] for f in changed.failures],
                         ["daily_summary", "steps_daily", "sleep_daily"])
        self.assertEqual((changed.ok, changed.rows), (2, 0))  # nothing for HRV and weight is a normal answer
        normal = run({"dailysummaries": {"data": [{"calendarDate": "2026-01-02"}]},
                      "steps": [{"calendarDate": "2026-01-02"}],
                      "sleep": [{"calendarDate": "2026-01-02"}, {"calendarDate": None}],
                      "hrv": {"userProfilePk": 1}, "weight": None})
        self.assertEqual((normal.failed, normal.rows), (0, 3))

    def test_personal_data_stays_private(self):
        self.setup_person("hrv_detail\n", "2026-01-20")
        error = HttpError(status_code=400, method="GET", url="https://garmin.test/hrv", response_text="PRIVATE")
        for api in (mock.Mock(**{"get.side_effect": error}), None):
            factory = mock.Mock(return_value=api) if api else mock.Mock(side_effect=error)
            res = sync.sync_person(self.person, today=D("2026-01-20"), api_factory=factory)
            self.assertIn("returned HTTP 400", res.status + str(res.failures))
            self.assertNotIn("PRIVATE", res.status + str(res.failures))
        for path in self.person.iterdir():
            self.assertNotIn(b"PRIVATE", path.read_bytes(), path.name)
        for name in ("garmin.sqlite", "sync.log", "api_key.txt"):
            self.assertEqual((self.person / name).stat().st_mode & 0o777, 0o600, name)

    def test_day_with_only_a_nap_is_saved_under_its_own_date(self):
        self.setup_person("sleep_daily\n", "2026-01-10")
        nights = [{"calendarDate": "2026-01-10", "sleepTimeSeconds": 28800},
                  {"napTimeSeconds": 1200, "sleepNeed": {"calendarDate": "2026-01-11"},
                   "nextSleepNeed": {"calendarDate": "2026-01-12"}},
                  {"napTimeSeconds": 600, "dailyNapDTOS": [{"calendarDate": "2026-01-12"}]},
                  {"retro": False}]
        api = mock.Mock(**{"get.return_value": nights})
        res = sync.sync_person(self.person, today=D("2026-01-13"), api_factory=lambda *a: api)
        self.assertEqual((res.failed, res.rows), (0, 3))
        conn = sqlite3.connect(self.person / "garmin.sqlite")
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT _key, sleepTimeSeconds, napTimeSeconds FROM sleep_daily ORDER BY 1").fetchall(),
                         [("2026-01-10", 28800, None), ("2026-01-11", None, 1200), ("2026-01-12", None, 600)])
        self.assertIn("1 items without a date", (self.person / "sync.log").read_text())

    def test_missing_only_fills_gaps_before_today_and_writes_report(self):
        sync.prepare(self.person)
        (self.person / "api_key.txt").write_text("key\n")
        (self.person / "datasets.txt").write_text("hrv_detail\nactivities\n")
        (self.person / "start_date.txt").write_text("2026-01-01\n")
        fake = FakeApi(None, None)
        today = D("2026-01-20")
        sync.sync_person(self.person, today=today, api_factory=lambda *a: fake)
        conn = sqlite3.connect(self.person / "garmin.sqlite")
        conn.execute("DELETE FROM hrv_detail WHERE _key IN ('2026-01-05', '2026-01-06', '2026-01-20')")
        conn.commit()
        conn.close()

        fake.calls.clear()
        res = sync.sync_person(self.person, today=today, api_factory=lambda *a: fake, missing_only=True)
        self.assertEqual(res.missing, {"hrv_detail": (2, 0)})  # today is not a gap; activities are skipped
        self.assertEqual(sorted(fake.calls), ["/hrv-service/hrv/2026-01-05", "/hrv-service/hrv/2026-01-06"])
        report = sync.write_missing_report(self.tmp, [res]).read_text()
        self.assertIn("hrv_detail: 2 missing days, 2 retrieved, 0 still missing", report)


if __name__ == "__main__":
    unittest.main()
