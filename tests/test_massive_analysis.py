import copy
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import massive_analysis as m


class MassiveTests(unittest.TestCase):
    def points(self, down=False):
        return [(date(2026, 6, 1) + timedelta(days=i), 100 + (-i if down else i), 1000) for i in range(65)]

    def test_returns_and_trend_use_sessions(self):
        result = m.metrics('SPY', self.points(), 'market')
        self.assertEqual(result['return_20_sessions_pct'], round((164 / 144 - 1) * 100, 4))
        self.assertEqual(result['trend'], '상승 추세 조건 충족')
        self.assertEqual(m.metrics('SPY', self.points(True), 'market')['trend'], '하락 추세 조건 충족')

    def test_bar_dates_use_new_york_and_reject_duplicates(self):
        timestamp = datetime(2026, 9, 30, 0, 0, tzinfo=m.NY).timestamp() * 1000
        row = {'t': timestamp, 'c': 12, 'v': 20}
        self.assertEqual(m.validate_bars([row], date(2026, 9, 30), date(2026, 9, 30))[0][0], date(2026, 9, 30))
        with self.assertRaises(m.DataError):
            m.validate_bars([row, row], date(2026, 9, 30), date(2026, 9, 30))
        with self.assertRaises(m.DataError):
            m.validate_bars([row], date(2026, 9, 29), date(2026, 9, 29))

    def test_bar_day_follows_massive_trade_date(self):
        cases = [
            (datetime(2026, 9, 30, 0, 0, tzinfo=m.NY), date(2026, 9, 30)),    # old custom bars, DST
            (datetime(2026, 9, 30, 16, 0, tzinfo=m.NY), date(2026, 9, 30)),   # old grouped daily close
            (datetime(2026, 12, 4, 0, 0, tzinfo=m.NY), date(2026, 12, 4)),    # old custom bars, EST
            (datetime(2026, 12, 6, 21, 0, tzinfo=m.NY), date(2026, 12, 7)),   # new custom bars: 9 PM ET before
            (datetime(2026, 12, 7, 20, 0, tzinfo=m.NY), date(2026, 12, 7)),   # end of trade date
            (datetime(2026, 12, 9, 21, 0, tzinfo=m.NY), date(2026, 12, 10)),
        ]
        for when, expected in cases:
            self.assertEqual(m.bar_day(when.timestamp() * 1000), expected, when)

    def test_universe_reports_clock_on_date_mismatch(self):
        stamp = datetime(2026, 12, 9, 16, 0, tzinfo=m.NY).timestamp() * 1000
        with self.assertRaises(m.DataError) as caught:
            m.universe([{'T': 'A', 't': stamp, 'c': 1, 'v': 1}], date(2026, 12, 10))
        self.assertIn('12-09 16:00', str(caught.exception))
        with self.assertRaises(m.DataError):
            m.universe([{'T': 'A', 't': stamp, 'c': 1, 'v': 1, 'otc': True}], date(2026, 12, 9))
        self.assertIn('A', m.universe([{'T': 'A', 't': stamp, 'c': 1, 'v': 1}], date(2026, 12, 9)))

    def test_breadth_excludes_unpaired_and_zero_volume(self):
        now = {'A': (11, 10), 'B': (8, 10), 'C': (10, 10), 'NEW': (10, 10), 'IDLE': (10, 0)}
        before = {'A': (10, 10), 'B': (10, 10), 'C': (10, 10), 'IDLE': (10, 10)}
        result = m.breadth(now, before)
        self.assertEqual(result['paired_traded_rows'], 3)
        self.assertEqual(result['excluded_current_rows'], 2)
        self.assertEqual(result['advancing_share_pct'], 33.33)
        self.assertIn('보통주만', result['scope'])

    def test_nonfinite_or_missing_data_never_become_zero(self):
        for value in (None, 'NaN', float('inf'), True):
            with self.assertRaises(m.DataError):
                m.numeric(value)
        with self.assertRaises(m.DataError):
            m.metrics('SPY', self.points()[:20], 'market')

    def test_safe_paths_and_output_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / 'result.json'
            m.write_output(output, {'data_date': '2026-09-30'}, 'secret-test-value')
            self.assertEqual(json.loads(output.read_text())['data_date'], '2026-09-30')
            with self.assertRaises(m.DataError):
                m.write_output(output, {'secret': 'secret-test-value'}, 'secret-test-value')
        with self.assertRaises(m.DataError):
            m.write_output(m.ROOT / 'public/test.json', {}, 'key')
        with self.assertRaises(m.DataError):
            m.Client('key').fetch('//untrusted.example/path')
        with self.assertRaises(m.DataError):
            m.watch_tickers(['NVDA?apiKey=secret'])

    def test_missing_key_and_no_redirect(self):
        with self.assertRaises(m.DataError):
            m.Client(' ')
        self.assertIsNone(m.NoRedirect().redirect_request(None, None, None, None, None, None))

    def test_auth_error_is_not_retried_or_leaked(self):
        from io import BytesIO
        error = urllib.error.HTTPError('https://host', 401, 'unauthorized', {}, BytesIO(b'{"message":"secret-test-value"}'))
        opener = unittest.mock.Mock()
        opener.open.side_effect = error
        with patch.object(m.urllib.request, 'build_opener', return_value=opener):
            with self.assertRaises(m.DataError) as raised:
                m.Client('secret-test-value', interval=0).fetch('/v1/open-close/AAPL/2026-09-30')
        self.assertEqual(opener.open.call_count, 1)
        self.assertNotIn('secret-test-value', str(raised.exception))

    def test_transient_error_retries_with_header_auth(self):
        from io import BytesIO
        error = urllib.error.HTTPError('https://host', 503, 'failure', {}, BytesIO(b'{}'))
        response = unittest.mock.MagicMock()
        response.__enter__.return_value.read.return_value = b'{"status":"OK"}'
        opener = unittest.mock.Mock()
        opener.open.side_effect = [error, response]
        with patch.object(m.urllib.request, 'build_opener', return_value=opener), patch.object(m.time, 'sleep'):
            m.Client('test-key', interval=0).fetch('/v1/open-close/AAPL/2026-09-30')
        req = opener.open.call_args.args[0]
        self.assertEqual(req.get_header('Authorization'), 'Bearer test-key')
        self.assertNotIn('test-key', req.full_url)

    def fake_client(self, short=()):
        days = [date(2026, 6, 1) + timedelta(days=i) for i in range(70)]
        stamp = lambda d: int(datetime(d.year, d.month, d.day, 12, tzinfo=m.NY).timestamp() * 1000)

        class Fake:
            requests = 0

            def bars(self, ticker, end):
                rows = [(d, 100 + i, 1000) for i, d in enumerate(days) if d <= end]
                return rows[-10:] if ticker in short else rows

            def fetch(self, path, params):
                day = date.fromisoformat(path.rsplit('/', 1)[-1])
                if '/grouped/' in path:
                    return {'adjusted': True, 'results': [{'T': 'AAA', 't': stamp(day), 'c': 10 + day.day, 'v': 5}]}
                ticker = path.split('/')[3]
                return {'symbol': ticker, 'from': day.isoformat(), 'close': 50 + day.day}
        return Fake(), days[-1]

    def test_watch_ticker_with_short_history_is_skipped(self):
        client, end = self.fake_client(short={'ANT'})
        with patch('builtins.print'):
            payload = m.collect(client, end, ['NVDA', 'ANT'])
        self.assertEqual([x['ticker'] for x in payload['watch']], ['NVDA'])
        self.assertEqual([x['ticker'] for x in payload['skipped_watch']], ['ANT'])

    def test_benchmark_with_short_history_still_fails(self):
        client, end = self.fake_client(short={'QQQ'})
        with patch('builtins.print'), self.assertRaisesRegex(m.DataError, 'QQQ'):
            m.collect(client, end, ['NVDA'])

    def test_all_watch_tickers_short_fails(self):
        client, end = self.fake_client(short={'ANT'})
        with patch('builtins.print'), self.assertRaisesRegex(m.DataError, '관찰 티커'):
            m.collect(client, end, ['ANT'])

if __name__ == '__main__':
    unittest.main()
