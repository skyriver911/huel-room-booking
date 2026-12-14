import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from notifications import notify


class NotificationTests(unittest.TestCase):
    def test_disabled(self):
        with patch('notifications.smtplib.SMTP_SSL') as smtp:
            notify(None, 'sample', '2026-12-13', '09:00', '10:00', '预约成功')
        smtp.assert_not_called()

    def test_tls_login_and_message(self):
        with tempfile.TemporaryDirectory() as directory:
            password = Path(directory)/'smtp.password'
            password.write_text('secret\n')
            config = dict(host='smtp.example.com', sender='from@example.com',
                          username='user', password_file=str(password),
                          recipients=['to@example.com'])
            with patch('notifications.smtplib.SMTP_SSL') as smtp:
                smtp.return_value.__enter__.return_value.send_message.return_value = {}
                notify(config, 'sample', '2026-12-13', '09:00', '10:00', '待确认')
            client = smtp.return_value.__enter__.return_value
            client.login.assert_called_once_with('user', 'secret')
            message = client.send_message.call_args.args[0]
            self.assertEqual(message['To'], 'to@example.com')
            self.assertIn('待确认', message.get_content())
            self.assertIn('2026-12-13', message.get_content())
            self.assertNotIn('secret', message.as_string())

    def test_delivery_failure_is_sanitized_and_does_not_raise(self):
        config = dict(host='smtp.example.com', sender='from@example.com',
                      username='user', password_file='/missing', recipients=['to@example.com'])
        with patch('notifications.smtplib.SMTP_SSL', side_effect=OSError('sensitive')), \
                self.assertLogs(level='ERROR') as logs:
            notify(config, 'sample', '2026-12-13', '09:00', '10:00', '预约失败')
        self.assertNotIn('sensitive', str(logs.output))

    def test_service_notifies_once_for_each_terminal_result(self):
        from datetime import datetime
        from unittest.mock import Mock
        from booking import BJ, run_account
        gate = datetime(2026, 12, 12, tzinfo=BJ)
        config = dict(account='sample', start='09:00', end='10:00', email={'host': 'example'})
        for result in ('预约成功', '预约失败', '待确认'):
            with self.subTest(result=result), tempfile.TemporaryDirectory() as directory:
                stop = Mock()
                stop.is_set.side_effect = [False, False, True]
                stop.wait.return_value = False
                with patch('booking.Library'), patch('booking.now', return_value=gate), \
                        patch('booking.cycle', return_value=result), patch('booking.notify') as send:
                    run_account(config, gate, str(Path(directory)/'tasks.sqlite'), stop)
                send.assert_called_once_with(config['email'], 'sample', '2026-12-13',
                                             '09:00', '10:00', result)

    def test_login_failure_notifies(self):
        from datetime import datetime
        from unittest.mock import Mock
        from booking import BJ, LoginProblem, run_account
        gate = datetime(2026, 12, 12, tzinfo=BJ)
        config = dict(account='sample', start='09:00', end='10:00')
        with tempfile.TemporaryDirectory() as directory:
            stop = Mock()
            stop.is_set.side_effect = [False, False, True]
            stop.wait.return_value = False
            with patch('booking.Library'), patch('booking.now', return_value=gate), \
                    patch('booking.cycle', side_effect=LoginProblem('login failed')), \
                    patch('booking.notify') as send:
                run_account(config, gate, str(Path(directory)/'tasks.sqlite'), stop)
            self.assertIn('登录、预检或预约执行失败', send.call_args.args[-1])

    def test_cycle_classifies_persisted_outcomes(self):
        from datetime import datetime
        from unittest.mock import Mock
        from booking import BJ, cycle, save, store
        gate = datetime(2026, 12, 12, tzinfo=BJ)
        config = dict(account='sample', start='09:00', end='10:00')
        key = ('sample', '2026-12-13', '09:00', '10:00')
        for state, expected in (('confirmed', '预约成功'), ('pending', '待确认'),
                                ('rejected', '预约失败'), (None, '预约失败')):
            with self.subTest(state=state):
                db = store(':memory:')
                self.addCleanup(db.close)
                api = Mock()
                api.records.return_value = []
                api.prepare.return_value = ([123], {'resvMember': [1, 2]})
                def submit(*args, **kwargs):
                    if state:
                        save(db, key, 123, state)
                with patch('booking.clock_check'), patch('booking.now', return_value=gate), \
                        patch('booking.submit', side_effect=submit):
                    result = cycle(config, api, gate, db)
                self.assertIn(expected, result)

    def test_existing_booking_is_reported_without_submission(self):
        from datetime import datetime
        from unittest.mock import Mock
        from booking import BJ, cycle, store
        gate = datetime(2026, 12, 12, tzinfo=BJ)
        db = store(':memory:')
        self.addCleanup(db.close)
        api = Mock()
        api.prepare.return_value = ([123], {'resvMember': [1, 2]})
        with patch('booking.clock_check'), patch('booking.now', return_value=gate), \
                patch('booking.matching', return_value={'resvId': 1}), \
                patch('booking.submit') as submit:
            result = cycle(dict(account='sample', start='09:00', end='10:00'), api, gate, db)
        self.assertIn('已有时段重叠', result)
        submit.assert_not_called()

    def test_partial_recipient_refusal_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            password = Path(directory)/'smtp.password'
            password.write_text('secret')
            config = dict(host='smtp.example.com', sender='from@example.com',
                          username='user', password_file=str(password),
                          recipients=['one@example.com', 'two@example.com'])
            with patch('notifications.smtplib.SMTP_SSL') as smtp:
                smtp.return_value.__enter__.return_value.send_message.return_value = {
                    'two@example.com': (550, b'refused')}
                with self.assertLogs(level='ERROR') as logs:
                    notify(config, 'sample', '2026-12-13', '09:00', '10:00', '预约成功')
            self.assertIn('部分收件人被拒绝', str(logs.output))

    def test_email_config_inheritance_and_override(self):
        import json
        from booking import load
        config = json.loads((Path(__file__).parents[1]/'config.multi.example.json').read_text())
        default = dict(host='smtp.example.com', sender='from@example.com', username='user',
                       password_file='/private/smtp.password', recipients=['one@example.com'])
        override = dict(default, recipients=['two@example.com'])
        config['email'] = default
        config['accounts'][1]['email'] = override
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'config.json'
            path.write_text(json.dumps(config))
            loaded = load(path)
        self.assertEqual(loaded['accounts'][0]['email'], default)
        self.assertEqual(loaded['accounts'][1]['email'], override)

    def test_invalid_email_config_is_rejected(self):
        import json
        from booking import load, Problem
        config = json.loads((Path(__file__).parents[1]/'config.example.json').read_text())
        for mail in ({}, {'recipients': []}, 'smtp.example.com'):
            with self.subTest(mail=mail), tempfile.TemporaryDirectory() as directory:
                config['email'] = mail
                path = Path(directory)/'config.json'
                path.write_text(json.dumps(config))
                with self.assertRaises(Problem):
                    load(path)

    def test_read_only_commands_never_notify(self):
        from datetime import datetime
        from booking import BJ, run_account
        with patch('booking.Library'), patch('booking.cycle', return_value='已有预约'), \
                patch('booking.notify') as send:
            run_account({'account': 'sample'}, datetime(2026, 12, 12, tzinfo=BJ))
        send.assert_not_called()

    def test_cancelled_service_never_notifies(self):
        from datetime import datetime
        from unittest.mock import Mock
        from booking import BJ, run_account
        with tempfile.TemporaryDirectory() as directory:
            stop = Mock()
            stop.is_set.return_value = True
            with patch('booking.notify') as send, patch('booking.cycle') as cycle:
                run_account({'account': 'sample'}, datetime(2026, 12, 12, tzinfo=BJ),
                            str(Path(directory)/'tasks.sqlite'), stop)
            cycle.assert_not_called()
            send.assert_not_called()
