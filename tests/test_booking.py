import json
from datetime import timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from booking import BJ, Library, Problem, cycle, datetime, matching, opening, recover, store, submit

GATE = datetime(2026, 12, 12, tzinfo=BJ)
KEY = ("sample", "2026-12-13", "07:30", "09:30")
ROOM = 100455356
ROW = json.loads((Path(__file__).parent/"fixtures/confirmed.json").read_text())["data"][0]
OK = {"code": 0, "data": {"resvId": 123}}


class BookingTests(unittest.TestCase):
    def setUp(self):
        self.db = store(":memory:")
        self.addCleanup(self.db.close)
        self.api = Mock()
        self.api.records.return_value = [ROW]
        self.at = GATE

    def book(self, rooms=(ROOM,)):
        def sleep(seconds):
            self.at += timedelta(seconds=seconds)
        submit(self.api, self.db, KEY, rooms, {}, GATE, lambda: self.at, sleep)

    def test_calendar(self):
        gate = opening(datetime(2026, 12, 31, 23, 55, tzinfo=BJ))
        self.assertEqual(str((gate+timedelta(days=1)).date()), "2027-01-02")
        self.assertEqual(opening(GATE), GATE)

    def test_conflict_fallback_and_duplicate(self):
        self.api.call.side_effect = [{"code": 1, "message": "已被预约"}, OK]
        self.api.records.side_effect = [[], [ROW]]
        self.book((111, ROOM))
        self.book()
        self.assertEqual([c.kwargs["body"]["resvDev"] for c in self.api.call.call_args_list],
                         [[111], [ROOM]])
        self.assertEqual(self.db.execute("select state from attempts").fetchone()[0], "confirmed")

    def test_explicit_rejection_retries_five_times(self):
        self.api.records.return_value = []
        self.api.call.return_value = {"code": 1, "message": "资格限制"}
        self.book()
        self.assertEqual(self.api.call.call_count, 5)
        self.assertEqual((self.at-GATE).total_seconds(), 12)
        self.assertEqual(self.db.execute("SELECT state FROM attempts").fetchone(), ("rejected",))

    def test_retry_checks_records_before_resubmitting(self):
        self.api.call.return_value = {"code": 1, "message": "失败"}
        self.api.records.return_value = [ROW]
        self.book()
        self.api.call.assert_called_once()
        self.assertEqual(self.db.execute("SELECT state FROM attempts").fetchone(), ("confirmed",))

    def test_cancelled_retry_never_resubmits(self):
        self.api.call.return_value = {"code": 1, "message": "失败"}
        submit(self.api, self.db, KEY, [ROOM], {}, GATE, lambda: GATE,
               sleep=lambda seconds: True)
        self.api.call.assert_called_once()

    def test_retry_query_failure_blocks_resubmission(self):
        self.api.call.return_value = {"code": 1, "message": "失败"}
        self.api.records.side_effect = Problem("查询失败")
        with self.assertRaises(Problem):
            self.book()
        self.api.call.assert_called_once()

    def test_five_attempt_limit_includes_room_fallbacks(self):
        self.api.records.return_value = []
        self.api.call.return_value = {"code": 1, "message": "已被占用"}
        self.book((111, ROOM))
        self.assertEqual(self.api.call.call_count, 5)
        self.assertEqual([c.kwargs["body"]["resvDev"] for c in self.api.call.call_args_list],
                         [[111], [ROOM], [111], [ROOM], [111]])

    def test_retry_stays_within_sixty_second_window(self):
        self.at = GATE+timedelta(seconds=58)
        self.api.call.return_value = {"code": 1, "message": "失败"}
        self.book()
        self.api.call.assert_called_once()

    def test_delayed_open(self):
        self.api.records.side_effect = [[], [], [ROW]]
        self.api.call.side_effect = [{"code": 1, "message": "尚未开放预约"}]*2+[OK]
        self.book()
        self.assertEqual((self.at-GATE).total_seconds(), 6)

    def test_arm_before_gate_and_wait_without_disk_write_at_opening(self):
        self.at = GATE-timedelta(seconds=1)
        writes = []
        self.db.set_trace_callback(lambda sql: writes.append(sql) if sql.startswith("INSERT") else None)
        def call(*args, **kwargs):
            self.assertEqual(len(writes), 1)
            self.assertEqual(self.at, GATE)
            return OK
        self.api.call.side_effect = call
        def wait(seconds):
            self.assertEqual(self.db.execute("SELECT state FROM attempts").fetchone(),
                             ("pending",))
            self.at += timedelta(seconds=seconds)
        submit(self.api, self.db, KEY, [ROOM], {}, GATE,
               lambda: self.at, wait, ready=lambda: wait(1))
        self.api.call.assert_called_once()
        self.assertEqual(self.at, GATE)

    def test_monotonic_wait_and_cancellation(self):
        from booking import wait_until
        tick = [0.0]
        def wait(seconds):
            tick[0] += seconds
        self.assertFalse(wait_until(1.25, wait, lambda: tick[0]))
        self.assertAlmostEqual(tick[0], 1.25)
        self.assertTrue(wait_until(2, lambda seconds: True, lambda: tick[0]))

    def test_cancelled_armed_request_is_never_sent(self):
        submit(self.api, self.db, KEY, [ROOM], {}, GATE,
               lambda: GATE, ready=lambda: True)
        self.api.call.assert_not_called()
        self.assertEqual(self.db.execute("SELECT state FROM attempts").fetchone(),
                         ("pending",))

    @patch("booking.clock_check")
    def test_cycle_sends_at_gate_on_prepared_connection(self, clock_check):
        tick = [0.0]
        stop = Mock()
        stop.is_set.return_value = False
        def wait(seconds):
            tick[0] += seconds
            return False
        stop.wait.side_effect = wait
        self.api.prepare.return_value = ([ROOM], {"resvMember": [1, 2]})
        self.api.records.return_value = []
        def call(*args, **kwargs):
            self.assertAlmostEqual(tick[0], 3.0)
            self.assertEqual(self.api.records.call_count, 2)
            self.api.conn.close.assert_called_once()
            return OK
        self.api.call.side_effect = call
        from booking import wait_until as real_wait_until
        with patch("booking.now", return_value=GATE-timedelta(seconds=3)), \
                patch("booking.time.monotonic", side_effect=lambda: tick[0]), \
                patch("booking.wait_until", side_effect=lambda deadline, wait:
                      real_wait_until(deadline, wait, lambda: tick[0])):
            cycle(dict(account=KEY[0], start=KEY[2], end=KEY[3]),
                  self.api, GATE, self.db, stop)
        self.api.call.assert_called_once()

    @patch("booking.clock_check")
    def test_cycle_delays_second_account_within_original_window(self, clock_check):
        tick = [0.0]
        stop = Mock()
        stop.is_set.return_value = False
        def wait(seconds):
            tick[0] += seconds
            return False
        stop.wait.side_effect = wait
        self.api.prepare.return_value = ([ROOM], {"resvMember": [1, 2]})
        self.api.records.return_value = []
        sent = []
        def call(*args, **kwargs):
            sent.append(tick[0])
            self.assertEqual(self.api.records.call_count, 2)
            self.api.conn.close.assert_called_once()
            return OK
        self.api.call.side_effect = call
        from booking import wait_until as real_wait_until
        with patch("booking.now", return_value=GATE-timedelta(seconds=3)), \
                patch("booking.time.monotonic", side_effect=lambda: tick[0]), \
                patch("booking.wait_until", side_effect=lambda deadline, wait:
                      real_wait_until(deadline, wait, lambda: tick[0])):
            cycle(dict(account=KEY[0], start=KEY[2], end=KEY[3], submit_delay_seconds=5),
                  self.api, GATE, self.db, stop)
        self.api.call.assert_called_once()
        self.assertEqual(sent, [8.0])

    def test_window_bounds(self):
        for seconds in (-1, 60):
            self.at = GATE+timedelta(seconds=seconds)
            self.book()
        self.api.call.assert_not_called()

    def test_timeout_with_record(self):
        self.api.call.side_effect = TimeoutError()
        self.book()
        self.assertEqual(self.db.execute("select state,receipt from attempts").fetchone(),
                         ("confirmed", "123"))

    def test_restart_reconciles_persisted_attempt(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder)/"tasks.sqlite")
            db = store(path)
            self.api.records.return_value = []
            self.api.call.side_effect = TimeoutError()
            submit(self.api, db, KEY, [ROOM], {}, GATE, lambda: GATE)
            db.close()
            db = store(path)
            self.api.records.return_value = [ROW]
            recover(self.api, db, KEY[0])
            submit(self.api, db, KEY, [ROOM], {}, GATE, lambda: GATE)
            self.assertEqual(self.api.call.call_count, 1)
            self.assertEqual(db.execute("select state from attempts").fetchone(), ("confirmed",))
            db.close()

    @patch("library_api.renew")
    def test_fresh_login_even_with_existing_session(self, renew):
        import json
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "session.json"
            (path.parent / "session.password").write_text("dummy")
            api = Library({"session_file": str(path), "account": "user"})
            path.write_text('{"cookie":"previous","token":"previous"}')
            renew.return_value = "session=test"
            ok = {"code": 0, "data": {"logonName": "user", "token": "new", "accNo": 1}}
            api.call = Mock(return_value=ok)
            self.assertEqual(api.login(), 1)
            self.assertEqual(api.login(), 1)
            renew.assert_called_once()
            self.assertEqual(json.loads(path.read_text())["token"], "new")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    @patch("library_api.renew")
    def test_failed_verification_preserves_session(self, renew):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "session.json"
            path.write_text("previous")
            (path.parent / "session.password").write_text("dummy")
            api = Library({"session_file": str(path), "account": "user"})
            renew.return_value = "cookie"
            api.call = Mock(side_effect=TimeoutError)
            with self.assertRaises(TimeoutError):
                api.login()
            self.assertEqual(path.read_text(), "previous")
            self.assertIsNone(api.owner)

    def test_existing_booking(self):
        self.assertIs(matching([ROW], KEY), ROW)
        self.assertIsNone(matching([ROW], KEY, 42))

    @patch("booking.clock_check")
    def test_dry_run(self, clock_check):
        self.api.prepare.return_value = ([ROOM], {"resvMember":[1, 2]})
        self.api.records.return_value = []
        cycle(dict(account=KEY[0], start=KEY[2], end=KEY[3]), self.api, GATE)
        self.api.call.assert_not_called()


class MultiAccountTests(unittest.TestCase):
    def config(self, account="one"):
        return dict(account=account, start="07:30", end="09:30", rooms=[ROOM],
                    members=["friend"], purpose="study", session_file=f"/{account}.json",
                    floor_id=100455315, password_file=f"/{account}.password")

    def test_load_legacy_and_multi(self):
        from booking import load
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)/"config.json"
            for config in (self.config(), dict(accounts=[self.config(), self.config("two")])):
                path.write_text(json.dumps(config))
                self.assertEqual(load(path), config)

    def test_reject_shared_sessions_and_duplicate_accounts(self):
        from booking import load
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)/"config.json"
            for second in (self.config(), dict(self.config("two"), session_file="/one.json")):
                path.write_text(json.dumps(dict(accounts=[self.config(), second])))
                with self.assertRaises(Problem):
                    load(path)

    @patch("booking.cycle")
    @patch("booking.Library")
    def test_concurrent_isolated_accounts(self, library, cycle_mock):
        from threading import Barrier
        from booking import run_accounts
        barrier = Barrier(2)
        clients = [Mock(), Mock()]
        def check(config, api, gate):
            self.assertEqual(api.config, config)
            barrier.wait(timeout=3)
        def create(config):
            api = clients[0] if config["account"] == "one" else clients[1]
            api.config = config
            return api
        library.side_effect = create
        cycle_mock.side_effect = check
        run_accounts([self.config(), self.config("two")], GATE)
        for api in clients:
            api.conn.close.assert_called_once()

    @patch("booking.cycle")
    @patch("booking.Library")
    def test_failure_does_not_stop_other_account(self, library, cycle_mock):
        from booking import run_accounts
        def check(config, api, gate):
            if config["account"] == "one":
                raise Problem("预检失败")
        cycle_mock.side_effect = check
        with self.assertRaises(Problem):
            run_accounts([self.config(), self.config("two")], GATE)
        self.assertEqual(cycle_mock.call_count, 2)
        self.assertEqual(library.return_value.conn.close.call_count, 2)

    def test_floor_and_individual_booking_body(self):
        c = dict(self.config("two"), floor_id=222, rooms=[ROOM],
                 start="10:00", end="12:00", members=["other"])
        api = Library(c)
        self.addCleanup(api.conn.close)
        room = dict(devId=ROOM, minUser=2, maxUser=4,
                    resvRule=dict(minResvTime=30, maxResvTime=240),
                    openTimes=[dict(openStartTime="07:00", openEndTime="22:00")])
        api.read = Mock(side_effect=[dict(data=[]),
                                    dict(data=[dict(accNo=9, logonName="other")]),
                                    dict(data=[room])])
        rooms, body = api.prepare("2026-12-13", GATE.date(), 8)
        self.assertEqual(api.read.call_args.kwargs["labIds"], 222)
        self.assertEqual(rooms, [ROOM])
        self.assertEqual(body["resvMember"], [8, 9])
        self.assertEqual(body["resvBeginTime"], "2026-12-13 10:00:00")
        self.assertEqual(body["resvEndTime"], "2026-12-13 12:00:00")

    def test_shared_database_keeps_accounts_separate(self):
        from booking import save
        with tempfile.TemporaryDirectory() as root:
            path = str(Path(root)/"tasks.sqlite")
            first, second = store(path), store(path)
            try:
                save(first, KEY, ROOM, "pending")
                other = ("other", *KEY[1:])
                save(second, other, ROOM, "confirmed", "456")
                api = Mock()
                submit(api, first, KEY, [ROOM], {}, GATE, lambda: GATE)
                api.call.assert_not_called()
                self.assertEqual(second.execute("SELECT count(*) FROM attempts").fetchone()[0], 2)
            finally:
                first.close()
                second.close()


    def test_cross_floor_room_priority(self):
        c = dict(self.config(), rooms=[100455356, 100455376],
                 floor_ids=[100455315, 100455319], members=[])
        api = Library(c)
        self.addCleanup(api.conn.close)
        def room(rid):
            return dict(devId=rid, minUser=1, maxUser=4,
                        resvRule=dict(minResvTime=30, maxResvTime=240),
                        openTimes=[dict(openStartTime="07:00", openEndTime="22:00")])
        api.read = Mock(side_effect=[dict(data=[]), dict(data=[room(100455356)]),
                                    dict(data=[room(100455376)])])
        rooms, _ = api.prepare("2026-12-13", GATE.date(), 8)
        self.assertEqual(rooms, [100455356, 100455376])
        self.assertEqual([call.kwargs["labIds"] for call in api.read.call_args_list[1:]],
                         [100455315, 100455319])

    @patch("booking.Library")
    def test_serve_accounts_reach_cycle_concurrently(self, library):
        from threading import Barrier
        from booking import run_accounts, save
        class EndCycle(BaseException):
            pass
        barrier = Barrier(2)
        completed = []
        connections = []
        def check(config, api, gate, db, stop=None):
            connections.append(db)
            barrier.wait(timeout=3)
            save(db, (config["account"], *KEY[1:]), ROOM, "pending")
            completed.append(config["account"])
            raise EndCycle()
        with tempfile.TemporaryDirectory() as root:
            path = str(Path(root)/"tasks.sqlite")
            with patch("booking.cycle", side_effect=check):
                with self.assertRaises(EndCycle):
                    run_accounts([self.config(), self.config("two")], GATE-timedelta(days=1), path)
            self.assertCountEqual(completed, ["one", "two"])
            self.assertIsNot(connections[0], connections[1])
            db = store(path)
            try:
                self.assertEqual(db.execute("SELECT count(*) FROM attempts").fetchone()[0], 2)
            finally:
                db.close()

    def test_invalid_multi_account_configs(self):
        from booking import load
        cases = [dict(accounts=[]), dict(accounts="wrong")]
        for changes in (dict(floor_ids=[]), dict(floor_ids=[True]),
                        dict(floor_ids="100455315"), dict(password_file=""),
                        *(dict(submit_delay_seconds=v) for v in (-1, 10, True, "5", 1.5)),
                        dict(start="15:00", end="09:30"), dict(rooms=[]),
                        dict(rooms=["402"]), dict(members="friend")):
            cases.append(dict(accounts=[dict(self.config(), **changes)]))
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)/"config.json"
            for config in cases:
                with self.subTest(config=config):
                    path.write_text(json.dumps(config))
                    with self.assertRaises(Problem):
                        load(path)

    def test_pending_recovery_only_touches_own_account(self):
        from booking import save
        db = store(":memory:")
        self.addCleanup(db.close)
        save(db, KEY, ROOM, "pending")
        save(db, ("other", *KEY[1:]), ROOM, "pending")
        api = Mock()
        api.records.return_value = [ROW]
        recover(api, db, KEY[0])
        self.assertEqual(db.execute("SELECT account,state FROM attempts ORDER BY account").fetchall(),
                         [("other", "pending"), ("sample", "confirmed")])
        api.records.assert_called_once()

    def test_two_accounts_submit_concurrently_with_failure_isolation(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from library_api import RateLimited
        barrier = Barrier(2)
        def reserve(account, path):
            db = store(path)
            api = Mock()
            key = (account, *KEY[1:])
            def call(*args, **kwargs):
                barrier.wait(timeout=3)
                if account == "one":
                    raise RateLimited("限流")
                return OK
            api.call.side_effect = call
            api.records.return_value = [ROW]
            try:
                submit(api, db, key, [ROOM], {}, GATE, lambda: GATE)
                submit(api, db, key, [ROOM], {}, GATE, lambda: GATE)
                self.assertEqual(api.call.call_count, 1)
            finally:
                db.close()
        with tempfile.TemporaryDirectory() as root:
            path = str(Path(root)/"tasks.sqlite")
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(reserve, account, path) for account in ("one", "two")]
                for future in futures:
                    future.result()
            db = store(path)
            try:
                self.assertEqual(db.execute("SELECT account,state FROM attempts ORDER BY account").fetchall(),
                                 [("one", "pending"), ("two", "confirmed")])
            finally:
                db.close()

    def test_masked_member_with_verified_id(self):
        c = dict(self.config(), members=[dict(login="friend", accNo=9)])
        api = Library(c)
        self.addCleanup(api.conn.close)
        room = dict(devId=ROOM, minUser=2, maxUser=4,
                    resvRule=dict(minResvTime=60, maxResvTime=420),
                    openTimes=[dict(openStartTime="07:30", openEndTime="21:30")])
        api.read = Mock(side_effect=[dict(data=[]),
                                    dict(data=[dict(logonName="f***", accNo=9)]),
                                    dict(data=[room])])
        _, body = api.prepare(KEY[1], GATE.date(), 8)
        self.assertEqual(body["resvMember"], [8, 9])

    def test_unverified_masked_member_is_rejected(self):
        api = Library(self.config())
        self.addCleanup(api.conn.close)
        api.read = Mock(side_effect=[dict(data=[]),
                                    dict(data=[dict(logonName="f***", accNo=9)])])
        with self.assertRaises(Problem):
            api.prepare(KEY[1], GATE.date(), 8)

    @patch("booking.run_accounts")
    def test_cli_check_and_dry_run_never_submit(self, runner):
        from booking import main
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)/"config.json"
            path.write_text(json.dumps(dict(accounts=[self.config(), self.config("two")],
                                            database=str(Path(root)/"tasks.sqlite"))))
            for command in (["check"], ["run", "--dry-run"]):
                with patch("sys.argv", ["booking.py", "--config", str(path), *command]):
                    main()
                self.assertEqual(len(runner.call_args.args), 2)
                self.assertEqual(len(runner.call_args.args[0]), 2)

    @patch("booking.run_accounts")
    def test_cli_serve_uses_shared_database_and_exclusive_lock(self, runner):
        import fcntl
        from booking import main
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)/"config.json"
            database = str(Path(root)/"tasks.sqlite")
            path.write_text(json.dumps(dict(accounts=[self.config(), self.config("two")],
                                            database=database)))
            with patch("sys.argv", ["booking.py", "--config", str(path), "serve"]):
                main()
                self.assertEqual(runner.call_args.args[2], database)
                with open(database+".lock", "a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    with self.assertRaises(BlockingIOError):
                        main()

    def test_verified_member_id_must_still_be_in_search_results(self):
        c = dict(self.config(), members=[dict(login="friend", accNo=9)])
        api = Library(c)
        self.addCleanup(api.conn.close)
        api.read = Mock(side_effect=[dict(data=[]),
                                    dict(data=[dict(logonName="f***", accNo=10)])])
        with self.assertRaises(Problem):
            api.prepare(KEY[1], GATE.date(), 8)

    @patch("booking.clock_check")
    def test_failed_record_query_never_submits(self, clock_check):
        api = Mock()
        api.prepare.return_value = ([ROOM], dict(resvMember=[1, 2]))
        api.records.side_effect = TimeoutError()
        db = store(":memory:")
        self.addCleanup(db.close)
        with self.assertRaises(TimeoutError):
            cycle(self.config(), api, GATE, db)
        api.call.assert_not_called()
        self.assertEqual(db.execute("SELECT count(*) FROM attempts").fetchone()[0], 0)

    def test_invalid_preferred_room_keeps_valid_backup(self):
        c = dict(self.config(), rooms=[100455356, 100455376],
                 floor_ids=[100455315, 100455319], members=[])
        api = Library(c)
        self.addCleanup(api.conn.close)
        def room(rid, minimum):
            return dict(devId=rid, minUser=minimum, maxUser=4,
                        resvRule=dict(minResvTime=60, maxResvTime=420),
                        openTimes=[dict(openStartTime="07:30", openEndTime="21:30")])
        api.read = Mock(side_effect=[dict(data=[]), dict(data=[room(100455356, 2)]),
                                    dict(data=[room(100455376, 1)])])
        rooms, _ = api.prepare(KEY[1], GATE.date(), 8)
        self.assertEqual(rooms, [100455376])

    def test_fatal_worker_failure_stops_waiting_peer(self):
        from threading import Barrier
        from booking import run_accounts
        barrier = Barrier(2)
        stopped = []
        def worker(c, gate, database, stop):
            barrier.wait(timeout=3)
            if c["account"] == "two":
                raise Problem("数据库不可用")
            stopped.append(stop.wait(timeout=3))
        with patch("booking.run_account", side_effect=worker):
            with self.assertRaises(Problem):
                run_accounts([self.config(), self.config("two")], GATE, "unused.sqlite")
        self.assertEqual(stopped, [True])

    @patch("booking.clock_check")
    def test_stopped_cycle_never_submits(self, clock_check):
        from threading import Event
        stop = Event()
        stop.set()
        api = Mock()
        api.prepare.return_value = ([ROOM], dict(resvMember=[1, 2]))
        api.records.return_value = []
        db = store(":memory:")
        self.addCleanup(db.close)
        cycle(self.config(), api, GATE, db, stop=stop)
        api.call.assert_not_called()
        self.assertEqual(db.execute("SELECT count(*) FROM attempts").fetchone()[0], 0)

    def test_sigint_stops_service_waiting_for_next_day(self):
        import subprocess
        import sys
        script = '''
import sys
import booking
original = booking.store
def store(path):
    db = original(path)
    print("READY", flush=True)
    return db
booking.store = store
try:
    booking.run_accounts([{"account":"one"}, {"account":"two"}],
                         booking.opening(booking.now()) + booking.DAY, sys.argv[1])
except KeyboardInterrupt:
    print("STOPPED", flush=True)
'''
        with tempfile.TemporaryDirectory() as root:
            process = subprocess.Popen([sys.executable, "-u", "-c", script,
                                        str(Path(root)/"tasks.sqlite")],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertEqual(process.stdout.readline().strip(), "READY")
                self.assertEqual(process.stdout.readline().strip(), "READY")
                import signal
                process.send_signal(signal.SIGINT)
                stdout, stderr = process.communicate(timeout=5)
                self.assertEqual(process.returncode, 0, stderr)
                self.assertIn("STOPPED", stdout)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate()
