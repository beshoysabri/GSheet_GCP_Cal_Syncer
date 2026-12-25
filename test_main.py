"""Tests for the sync: every row in the sheet has one event in the calendar, never a second one.

Run them with:  python -m unittest

They run the real main.py against stand-ins for Google Sheets, Google Calendar and Cloud Storage, so
they need the packages in requirements.txt but no Google account.
"""
import logging
import os
import sqlite3
import tempfile
import threading
import unittest
from collections import Counter
from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

import httplib2
from googleapiclient.errors import HttpError

import main

HEADERS = ['Event ID', 'Event Name', 'Description', 'Start Date/Time', 'End Date/Time',
           'Color', 'Event Type', 'Focus Time', 'Last Modified']


def setUpModule():
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(logging.NOTSET)


def march(day, hour, minute=0):
    """A time in March 2026. Monday is the 2nd, and that is also when the tests start, at 8:00."""
    return datetime(2026, 3, 1, hour, minute) + timedelta(days=day - 1)


def row(event_id, name, start, hours=1):
    return {'id': event_id, 'name': name, 'start': start, 'end': start + timedelta(hours=hours)}


def google_error(status):
    return HttpError(httplib2.Response({'status': status}), b'{}')


class Call:
    """Like the Google client: nothing happens before execute()"""

    def __init__(self, action):
        self.execute = action


class FakeSheet:
    def __init__(self):
        self.rows = []

    def spreadsheets(self):
        return self

    def values(self):
        return self

    def get(self, spreadsheetId, range):
        return Call(lambda: {'values': [HEADERS] + [self.cells(r) for r in self.rows]})

    @staticmethod
    def cells(r):
        def show(moment):
            if not isinstance(moment, datetime):
                return moment
            return f"{moment.month}/{moment.day}/{moment.year}, {moment.strftime('%I:%M:%S %p').lstrip('0')}"
        return [r['id'], r['name'], '', show(r['start']), show(r['end'])]


class FakeCalendar:
    """The calls that main.py makes, answered the way the Calendar API documents them"""

    def __init__(self):
        self.stored = {}
        self.trouble = lambda method, done, event: None  # A test can raise an error here, before or after

    def events(self):
        return self

    def _call(self, method, event, action):
        def execute():
            self.trouble(method, False, event)
            answer = action()
            self.trouble(method, True, event)
            return answer
        return Call(execute)

    def _find(self, event_id):
        if event_id not in self.stored:
            raise google_error(404)
        return self.stored[event_id]

    @staticmethod
    def _with_offset(body):
        """Google takes a local time with a time zone and answers with an offset"""
        event = dict(body, status='confirmed')
        for side in ('start', 'end'):
            moment = datetime.fromisoformat(body[side]['dateTime']).replace(tzinfo=ZoneInfo(body[side]['timeZone']))
            event[side] = {'dateTime': moment.isoformat(), 'timeZone': body[side]['timeZone']}
        return event

    def insert(self, calendarId, body):
        def action():
            event_id = body.get('id') or f'google{len(self.stored)}'
            if event_id in self.stored:
                raise google_error(409)
            self.stored[event_id] = dict(self._with_offset(body), id=event_id)
            return self.stored[event_id]
        return self._call('insert', body, action)

    def get(self, calendarId, eventId):
        return self._call('get', eventId, lambda: self._find(eventId))  # Also a deleted event: it is 'cancelled'

    def patch(self, calendarId, eventId, body):
        def merge(old, changes):
            """The given fields change, None clears a field and the others stay"""
            merged = {key: value for key, value in old.items() if key not in changes}
            for key, value in changes.items():
                if value is not None:
                    merged[key] = merge(old.get(key, {}), value) if isinstance(value, dict) else value
            return merged

        def action():
            event = merge(self._find(eventId), body)
            if any({'date', 'dateTime'} <= event[side].keys() for side in ('start', 'end')):
                raise google_error(400)
            self.stored[eventId] = self._with_offset(event)
            return self.stored[eventId]
        return self._call('patch', eventId, action)

    def delete(self, calendarId, eventId):
        return self._call('delete', eventId, lambda: self._find(eventId).update(status='cancelled'))

    def list(self, calendarId, timeMin, timeMax, singleEvents, maxResults, orderBy=None, pageToken=None):
        def action():
            first, last = (datetime.fromisoformat(t.replace('Z', '+00:00')) for t in (timeMin, timeMax))
            found = [e for e in self.stored.values() if e['status'] != 'cancelled'
                     and 'dateTime' in e['start']  # Not the ones that last all day
                     and datetime.fromisoformat(e['end']['dateTime']) > first
                     and datetime.fromisoformat(e['start']['dateTime']) < last]
            page = int(pageToken or 0)
            answer = {'items': found[page:page + 2]}  # Small pages, to test that all of them are read
            if page + 2 < len(found):
                answer['nextPageToken'] = str(page + 2)
            return answer
        return self._call('list', None, action)

    def find(self, name):
        """The event with this name, if there is one"""
        return next((e for e in self.stored.values() if e['summary'] == name and e['status'] != 'cancelled'), None)

    def shown(self, *sides):
        """What someone sees in the calendar: name and start, or name, start and end"""
        return [(e['summary'], *(datetime.fromisoformat(e[side]['dateTime']).replace(tzinfo=None)
                                 for side in sides or ('start',)))
                for e in self.stored.values() if e['status'] != 'cancelled']


class FakeBucket:
    """Cloud Storage. It keeps the database, because a new container starts with an empty disk."""

    def __init__(self):
        self.saved = None

    def blob(self, name):
        return self

    def exists(self):
        return self.saved is not None

    def download_to_filename(self, path):
        with open(path, 'wb') as f:
            f.write(self.saved)

    def upload_from_filename(self, path, retry=None):
        with open(path, 'rb') as f:
            self.saved = f.read()


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.now = march(2, 8)
        self.sheet, self.calendar, self.bucket = FakeSheet(), FakeCalendar(), FakeBucket()
        disk = tempfile.TemporaryDirectory()
        self.addCleanup(disk.cleanup)
        self.disk = disk.name
        stand_ins = {
            'main.build': lambda name, version: {'sheets': self.sheet, 'calendar': self.calendar}[name],
            'main.storage.Client': lambda: mock.Mock(bucket=lambda name: self.bucket),
            'main.tempfile.gettempdir': lambda: self.disk,
            'main.time.sleep': lambda seconds: None,
            'main.local_now': lambda: self.now,
        }
        for name, stand_in in stand_ins.items():
            patch = mock.patch(name, stand_in)
            patch.start()
            self.addCleanup(patch.stop)
        self.web = main.app.test_client()

    def start_over(self):
        self.doCleanups()
        self.setUp()

    def sync(self, after=timedelta(minutes=5), new_container=True):
        """Sync again, five minutes later"""
        self.now += after
        if new_container:
            for name in os.listdir(self.disk):
                os.remove(os.path.join(self.disk, name))
        result = self.web.post('/sync').get_json()
        self.assertEqual(os.listdir(self.disk), [main.DB_FILE])  # No journal is left of an unfinished change
        if result.get('errors') == 0:
            events = self.calendar.shown('start', 'end')
            for r in self.sheet.rows:
                if isinstance(r['start'], datetime) and isinstance(r['end'], datetime) and r['start'] < r['end']:
                    self.assertIn((r['name'], r['start'], r['end']), events)
        return result

    def start(self, *rows):
        """The sheet as it is at the start, already in the calendar"""
        self.sheet.rows = list(rows)
        result = self.sync()
        self.assertEqual((result['created'], result['errors']), (len(rows), 0))

    def assertRows(self, *rows):
        """The calendar shows one event for each of these rows, and nothing else"""
        self.assertEqual(sorted(self.calendar.shown('start', 'end'), key=str),
                         sorted(((r['name'], r['start'], r['end']) for r in rows), key=str))

    def assertCalendar(self, *expected):
        shown = sorted(self.calendar.shown(), key=lambda e: (e[1], e[0]))
        self.assertEqual([f'{start:%a} {start.day} {start:%H:%M} {name}' for name, start in shown], list(expected))


class MovedRows(SyncTest):
    """A new start time moves the event. It does not make a second one."""

    def test_another_time_on_the_same_day(self):
        self.start(row('a', 'Dentist', march(4, 10)), row('b', 'Lunch', march(5, 12)))
        self.sheet.rows[0].update(start=march(4, 15), end=march(4, 16))
        result = self.sync()
        self.assertCalendar('Wed 4 15:00 Dentist', 'Thu 5 12:00 Lunch')
        self.assertEqual((result['created'], result['updated'], result['moved'], result['skipped']), (0, 1, 1, 1))
        self.assertEqual(self.sync()['skipped'], 2)

    def test_one_of_several_times_on_the_same_day(self):
        self.start(*(row('water', 'Water', march(2, hour), hours=0.5) for hour in (9, 11, 13)))
        self.sheet.rows[0] = row('water', 'Water', march(2, 15), hours=0.5)
        self.sync()  # At 8:10
        self.assertRows(*self.sheet.rows)

    def test_another_day(self):
        for name, old, new in [('first row', march(3, 10), march(5, 10)), ('middle row', march(5, 10), march(9, 10)),
                               ('last row', march(6, 10), march(20, 10)), ('earlier', march(6, 10), march(3, 10)),
                               ('a week later at another time', march(3, 10), march(10, 15))]:
            with self.subTest(name):
                self.start_over()
                others = [row('b', 'Lunch', march(4, 12)), row('c', 'Gym', march(6, 18))]
                self.start(row('a', 'Moving', old), *others)
                self.sheet.rows = [row('a', 'Moving', new), *others]
                self.sync()
                self.assertRows(*self.sheet.rows)

    def test_the_only_row(self):
        self.start(row('a', 'Dentist', march(2, 18)))
        for day in (3, 4, 12, 5):
            self.sheet.rows[0].update(start=march(day, 18), end=march(day, 19))
            self.sync()
            self.assertEqual(self.calendar.shown(), [('Dentist', march(day, 18))])

    def test_postponed_by_a_week_the_day_before(self):
        self.start(row('z', 'Yesterday', march(1, 10)), row('a', 'Dentist', march(3, 7)), row('b', 'Lunch', march(5, 12)))
        self.sheet.rows[1].update(start=march(10, 7), end=march(10, 8))
        self.sync()
        self.assertCalendar('Sun 1 10:00 Yesterday', 'Thu 5 12:00 Lunch', 'Tue 10 07:00 Dentist')

    def test_a_new_name_and_end_at_the_same_time(self):
        self.start(row('a', 'Dentist', march(4, 10)))
        self.sheet.rows[0] = row('a', 'Dentist, second try', march(5, 9), hours=2)
        self.sync()
        self.assertCalendar('Thu 5 09:00 Dentist, second try')

    def test_all_rows_move_by_a_week(self):
        self.start(*(row(f'lesson{n}', f'Lesson {n}', march(4 + 7 * n, 10)) for n in range(4)))
        for r in self.sheet.rows:
            r.update(start=r['start'] + timedelta(weeks=1), end=r['end'] + timedelta(weeks=1))
        self.sync()
        self.assertCalendar('Wed 11 10:00 Lesson 0', 'Wed 18 10:00 Lesson 1',
                            'Wed 25 10:00 Lesson 2', 'Wed 1 10:00 Lesson 3')

    def test_the_first_rows_of_a_plan(self):
        self.start(row('a', 'Welcome', march(18, 10)), row('b', 'Workshop', march(18, 14)), row('c', 'Panel', march(19, 10)))
        self.sheet.rows[0].update(start=march(19, 14), end=march(19, 15))
        self.sheet.rows[1].update(start=march(19, 16), end=march(19, 17))
        self.sync()
        self.assertCalendar('Thu 19 10:00 Panel', 'Thu 19 14:00 Welcome', 'Thu 19 16:00 Workshop')

    def test_a_whole_plan_moves_by_some_days(self):
        self.start(row('a', 'Welcome', march(18, 10)), row('b', 'Workshop', march(19, 10)), row('c', 'Panel', march(20, 10)))
        for days in (6, 2, -9):
            for r in self.sheet.rows:
                r.update(start=r['start'] + timedelta(days=days), end=r['end'] + timedelta(days=days))
            self.assertEqual(self.sync()['moved'], 3)
            self.assertRows(*self.sheet.rows)

    def test_one_row_to_the_middle_and_one_past_the_end(self):
        self.start(row('a', 'Dentist', march(4, 10)), row('b', 'Lunch', march(5, 12)), row('c', 'Gym', march(8, 18)))
        self.sheet.rows = [row('a', 'Dentist', march(6, 10)), row('b', 'Lunch', march(10, 12)), row('c', 'Gym', march(8, 18))]
        self.sync()
        self.assertCalendar('Fri 6 10:00 Dentist', 'Sun 8 18:00 Gym', 'Tue 10 12:00 Lunch')

    def test_next_to_a_row_that_is_removed(self):
        self.start(row('a', 'Yesterday', march(1, 10)), row('b', 'Dentist', march(3, 10)), row('c', 'Lunch', march(5, 12)))
        del self.sheet.rows[0]
        self.sheet.rows[0].update(start=march(4, 15), end=march(4, 16))
        self.sync()
        self.assertCalendar('Sun 1 10:00 Yesterday', 'Wed 4 15:00 Dentist', 'Thu 5 12:00 Lunch')

    def test_past_the_end_next_to_other_edits(self):
        """The first row moves past the last one, and at the same time another one in between changes"""
        dentist, dentist_later = row('a', 'Dentist', march(4, 10)), row('a', 'Dentist', march(9, 10))
        cinema, cinema_later = row('c', 'Cinema', march(6, 20)), row('c', 'Cinema', march(10, 20))
        others = [row('b', 'Lunch', march(5, 12)), row('d', 'Gym', march(7, 18))]
        for change, first, then, stay in [('removed', [cinema], [], [cinema]), ('added', [], [cinema], []),
                                          ('also past the end', [cinema], [cinema_later], [])]:
            with self.subTest(change):
                self.start_over()
                self.start(dentist, *others, *first)
                self.sheet.rows = [dentist_later, *others, *then]
                self.sync()
                self.assertRows(*self.sheet.rows, *stay)

    def test_one_time_of_a_recurring_event(self):
        for changed in range(4):
            for later in (timedelta(minutes=30), timedelta(hours=3)):
                with self.subTest(changed=changed, later=later):
                    self.start_over()
                    self.start(*(row('standup', 'Stand-up', march(day, 9)) for day in (3, 4, 5, 6)))
                    r = self.sheet.rows[changed]
                    r.update(start=r['start'] + later, end=r['end'] + later)
                    self.sync()
                    self.assertRows(*self.sheet.rows)

    def test_the_first_event_of_the_sheet_is_late(self):
        """At 9:05 it gets another start time, and other rows change in the same sync"""
        standups = [row('standup', 'Stand-up', march(day, 9)) for day in (2, 3, 4, 5, 6)]
        for name, first, then in [
            ('nothing else', [], []),
            ('another late event', [row('b', 'Call', march(2, 9))], [row('b', 'Call', march(2, 9, 45))]),
            ('a new row at the end', [], [row('b', 'Dinner', march(12, 20))]),
        ]:
            with self.subTest(name):
                self.start_over()
                self.start(*standups, *first)
                self.sheet.rows = [row('standup', 'Stand-up', march(2, 9, 30)), *standups[1:], *then]
                self.sync(after=timedelta(hours=1))
                self.assertRows(*self.sheet.rows)

    def test_events_of_several_days(self):
        """They overlap: the last one starts before the first one is over"""
        def away(name, day):
            return row(name, f'{name} is away', march(day, 0), hours=360)
        others = [away('Anna', 4), away('Carol', 13), away('Dan', 18)]
        for name, first, then in [
            ('a holiday', [away('Ben', 11), *others], [away('Ben', 18), *others]),
            ('one of two bookings', [away('Room 1', 10), away('Room 2', 11), away('Room 1', 26)],
                                    [away('Room 1', 9), away('Room 2', 11), away('Room 1', 26)]),
        ]:
            with self.subTest(name):
                self.start_over()
                self.start(*first)
                self.sheet.rows = then
                self.sync()
                self.assertRows(*then)

    def test_two_times_of_a_recurring_event(self):
        self.start(row('call', 'Call', march(2, 9)), row('call', 'Call', march(11, 10)))
        self.sheet.rows = [row('call', 'Call', march(2, 15)), row('call', 'Call', march(12, 10))]
        self.sync(after=timedelta(hours=2))  # Monday 10:05, when the first one has started
        self.assertCalendar('Mon 2 15:00 Call', 'Thu 12 10:00 Call')

    def test_a_whole_series_moves_by_a_day(self):
        self.start(*(row('course', 'Course', march(day, 10)) for day in (4, 11, 18, 25)))
        for days in (1, 2, -1):
            for r in self.sheet.rows:
                r.update(start=r['start'] + timedelta(days=days), end=r['end'] + timedelta(days=days))
            self.assertEqual(self.sync()['moved'], 4)
            self.assertRows(*self.sheet.rows)

    def test_a_series_is_typed_row_by_row(self):
        """Every lesson moves by a day. A sync comes when the first one already has the date of the second"""
        lessons = [row('course', 'Course', march(day, 10)) for day in (4, 5, 6, 7, 8)]
        around = [row('a', 'Lunch', march(3, 12)), row('b', 'Cinema', march(12, 20))]
        self.start(*around, *lessons[:4])
        for rows in (lessons[1:2] + lessons[1:4], lessons[1:5]):
            self.sheet.rows = around + rows
            self.sync()
        self.assertRows(*around, *lessons[1:5])

    def test_while_the_sheet_goes_on(self):
        """Two weeks from today, renewed once a day: what was edited arrives together with a new day"""
        gym = [row('gym', 'Gym', march(day, 18)) for day in (2, 9, 16)]
        others = [row('b', 'Lunch', march(4, 12)), row('c', 'Cinema', march(13, 20))]
        self.start(*gym[:2], row('a', 'Dentist', march(5, 10)), *others)
        self.sheet.rows = [*gym[1:], row('a', 'Dentist', march(12, 10)), *others]
        self.sync(after=timedelta(hours=16))  # Tuesday, 0:05
        self.assertRows(gym[0], *self.sheet.rows)

    def test_next_to_a_row_that_gets_the_date_of_next_week(self):
        meeting, meeting_then = row('m', 'Meeting', march(2, 9)), row('m', 'Meeting', march(9, 9))
        flight = row('f', 'Flight', march(51, 7))
        self.start(meeting, row('a', 'Dentist', march(4, 10)), flight)
        self.sheet.rows = [meeting_then, row('a', 'Dentist', march(5, 15)), flight]
        self.sync(after=timedelta(hours=2))  # Monday 10:05, when the meeting is over
        self.assertRows(meeting, *self.sheet.rows)

    def test_another_row_gets_the_earlier_time(self):
        others = [row('b', 'Lunch', march(3, 12)), row('c', 'Gym', march(6, 18))]
        self.start(row('a', 'Dentist', march(4, 10)), *others)
        self.sheet.rows = [row('a', 'Dentist', march(5, 15)), row('d', 'Dentist', march(4, 10)), *others]
        self.assertEqual(self.sync()['moved'], 1)
        self.assertRows(*self.sheet.rows)

    def test_to_the_time_of_another_event_with_the_same_name(self):
        self.start(row('a', 'Lunch', march(4, 12)), row('b', 'Lunch', march(5, 12)), row('c', 'Gym', march(6, 18)))
        self.sheet.rows[0].update(start=march(5, 12), end=march(5, 13))
        self.sync()
        self.assertRows(*self.sheet.rows)

    def test_two_events_swap_times(self):
        self.start(row('a', 'Dentist', march(4, 10)), row('b', 'Lunch', march(4, 12)))
        self.sheet.rows = [row('a', 'Dentist', march(4, 12)), row('b', 'Lunch', march(4, 10))]
        self.sync()
        self.assertCalendar('Wed 4 10:00 Lunch', 'Wed 4 12:00 Dentist')

    def test_a_sync_while_the_row_is_being_edited(self):
        for name, half_done in [('no start', {'start': ''}), ('start after end', {'start': march(5, 15)})]:
            with self.subTest(name):
                self.start_over()
                self.start(row('a', 'Dentist', march(4, 10)), row('b', 'Lunch', march(4, 12)))
                self.sheet.rows[0].update(half_done)
                self.sync()
                self.sync()
                self.sheet.rows[0].update(start=march(5, 15), end=march(5, 16))
                self.sync()
                self.assertCalendar('Wed 4 12:00 Lunch', 'Thu 5 15:00 Dentist')

    def test_next_to_a_row_that_is_being_edited(self):
        self.start(row('a', 'Dentist', march(4, 10)), row('b', 'Lunch', march(4, 12)), row('c', 'Gym', march(6, 18)))
        self.sheet.rows[0].update(start='')
        self.sheet.rows[1].update(start=march(9, 12), end=march(9, 13))
        self.sync()
        self.assertCalendar('Wed 4 10:00 Dentist', 'Fri 6 18:00 Gym', 'Mon 9 12:00 Lunch')

    def test_the_move_is_tried_again_after_an_error(self):
        self.start(row('a', 'Dentist', march(4, 10)), row('b', 'Lunch', march(4, 12)))
        self.sheet.rows[0].update(start=march(5, 15), end=march(5, 16))
        for method in ('get', 'patch'):
            def trouble(called, done, event):
                if called == method and not done:
                    raise google_error(503)
            self.calendar.trouble = trouble
            self.assertGreater(self.sync()['errors'], 0)
            self.assertCalendar('Wed 4 10:00 Dentist', 'Wed 4 12:00 Lunch')
        self.calendar.trouble = lambda *details: None
        self.assertEqual(self.sync()['moved'], 1)
        self.assertCalendar('Wed 4 12:00 Lunch', 'Thu 5 15:00 Dentist')

    def test_back_before_the_answer_arrives(self):
        """Google moves the event but the answer gets lost, and then the row goes back"""
        def trouble(called, done, event):
            if called == 'patch' and done:
                raise TimeoutError('timed out')
        self.start(row('a', 'Dentist', march(4, 10)), row('b', 'Lunch', march(5, 12)))
        self.calendar.trouble = trouble
        self.sheet.rows[0].update(start=march(5, 15), end=march(5, 16))
        self.assertEqual(self.sync()['errors'], 1)
        self.calendar.trouble = lambda *details: None
        self.sheet.rows[0].update(start=march(4, 10), end=march(4, 11))
        self.sync()
        self.assertCalendar('Wed 4 10:00 Dentist', 'Thu 5 12:00 Lunch')

    def test_what_was_added_in_the_calendar_stays(self):
        added = {'location': 'Main Street 5', 'attendees': [{'email': 'guest@example.com'}]}
        self.start(row('a', 'Dentist', march(4, 10)), row('b', 'Holiday', march(5, 0), hours=24))
        self.calendar.find('Dentist').update(added, description='Not from the sheet, which has none')
        self.calendar.find('Holiday').update(start={'date': '2026-03-05'}, end={'date': '2026-03-06'})
        for r in self.sheet.rows:
            r.update(start=r['start'] + timedelta(days=1), end=r['end'] + timedelta(days=1))
        self.assertEqual(self.sync()['moved'], 2)
        self.assertRows(*self.sheet.rows)
        dentist = self.calendar.find('Dentist')
        self.assertEqual({key: dentist.get(key) for key in (*added, 'description')}, {**added, 'description': None})

    def test_an_event_that_took_place_stays(self):
        review = row('a', 'Review', march(3, 10))
        for others in ([], [row('z', 'Breakfast', march(3, 8)), row('b', 'Lunch', march(3, 12))]):
            for then in (march(10, 10), march(5, 14)):
                with self.subTest(others=len(others), then=then):
                    self.start_over()
                    self.start(review, *others)
                    self.sheet.rows = [row('a', 'Review', then), *others]
                    self.sync(after=timedelta(days=2))
                    self.assertRows(review, *self.sheet.rows)

    def test_postponed_on_the_day_itself(self):
        for name, others in [('the only row', []), ('past the last row', [row('b', 'Lunch', march(3, 12))]),
                             ('before another day', [row('b', 'Lunch', march(4, 12))])]:
            with self.subTest(name):
                self.start_over()
                self.start(row('a', 'Review', march(3, 10)), *others)
                self.sheet.rows[0].update(start=march(3, 15), end=march(3, 16))
                self.sync(after=timedelta(days=1, hours=2, minutes=5))  # Tuesday 10:10
                self.assertRows(*self.sheet.rows)

    def test_not_clear(self):
        """A week later and past the last row: that can also be the next time of a weekly event, so both
        events stay. Later the row goes back, with or without the earlier event"""
        lunch = row('b', 'Lunch', march(5, 12))
        dentist, a_week_later = row('a', 'Dentist', march(4, 10)), row('a', 'Dentist', march(11, 10))
        for deleted in (False, True):
            with self.subTest(deleted=deleted):
                self.start_over()
                self.start(lunch, dentist)
                self.sheet.rows = [lunch, a_week_later]
                self.sync()
                self.assertRows(lunch, dentist, a_week_later)
                if deleted:
                    self.calendar.find('Dentist').update(status='cancelled')
                    self.sync()
                    self.assertRows(lunch, a_week_later)
                self.sheet.rows = [lunch, dentist]
                self.assertEqual(self.sync()['errors'], 0)
                self.assertRows(lunch, dentist, *([] if deleted else [a_week_later]))


class RecurringEventsGoOn(SyncTest):
    """The next time of a recurring event arrives in the sheet: the earlier one keeps its event"""

    def goes_on(self, first, then, after=timedelta(minutes=5)):
        """The sheet shows other rows, and all of them have their event, the earlier ones too"""
        self.start_over()
        self.start(*first)
        self.sheet.rows = list(then)
        self.sync(after)
        self.assertRows(*first, *(r for r in then if r not in first))

    @staticmethod
    def week(monday):
        """Stand-up on every day, and two weekly events at the weekend"""
        return ([row('standup', 'Stand-up', march(monday + day, 9)) for day in range(7)]
                + [row('match', 'Match', march(monday + 5, 18)), row('call', 'Family call', march(monday + 6, 19))])

    def test_next_week_is_loaded_early(self):
        """On Friday at 16:05, when the weekend is still to come"""
        friday = timedelta(days=4, hours=8)
        extra = row('match', 'Match', march(11, 18))
        for name, others, stay in [
            ('nothing else', [], False),
            ('something once', [row('once', 'Concert', march(7, 21))], False),
            ('several days, in both weeks', [row('trip', 'Trip', march(6, 17), hours=64)], True),
            ('two weeks long', [row('sprint', 'Sprint', march(2, 9), hours=272)], True),
            ('an old row that stays', [row('old', 'Kick-off', march(-10, 10))], True),
            ('a later row that stays', [row('flight', 'Flight', march(51, 7))], True),
        ]:
            with self.subTest(name):
                self.goes_on(self.week(2) + others, self.week(9) + (others if stay else []), friday)
                shown = self.calendar.shown()
                self.sheet.rows.append(extra)
                self.sync()
                self.assertEqual(self.calendar.shown(), shown + [(extra['name'], extra['start'])])

    def test_next_week_is_typed_while_a_row_has_no_date(self):
        no_date = dict(row('match', 'Match', march(11, 18)), start='TBD')
        kick_off, flight = row('old', 'Kick-off', march(-10, 10)), row('flight', 'Flight', march(51, 7))
        for name, first, then in [('all the time', [no_date], self.week(9) + [no_date]),
                                  ('only at that moment', [], self.week(9)[:7] + [no_date])]:
            for others in ([], [kick_off], [flight]):
                with self.subTest(name, others=[r['name'] for r in others]):
                    self.start_over()
                    self.start(*self.week(2), *others)
                    self.sheet.rows += first
                    self.sync()
                    self.sheet.rows = then + others
                    self.sync(after=timedelta(days=4, hours=8))
                    self.sheet.rows = self.week(9) + [row('match', 'Match', march(11, 18))] + others
                    self.sync()
                    self.assertRows(*self.week(2), *self.sheet.rows)

    def test_a_row_without_a_date_for_days(self):
        """Its earlier time does not matter any more when that day is over"""
        rows = [row('a', 'Dentist', march(4, 10)), row('b', 'Lunch', march(7, 12)), row('c', 'Flight', march(51, 7))]
        self.start(*rows)
        self.sheet.rows[0].update(start='')
        self.sync()
        self.sync(after=timedelta(days=4))
        self.sheet.rows = [row('a', 'Dentist', march(11, 10)), row('b', 'Lunch', march(14, 12)), rows[2]]
        self.sync()
        self.assertRows(row('a', 'Dentist', march(4, 10)), *self.sheet.rows)

    def test_only_recurring_events(self):
        """The next days are loaded before the first ones begin, so nothing in the sheet is over yet"""
        def weekly(*days):
            return lambda n: [row(f'class{day}', f'Class {day}', march(day + 7 * n, 10 + day)) for day in days]
        for name, rows in [
            ('three weekly events', weekly(3, 5, 7)),
            ('only at the weekend', weekly(7, 8)),
            ('one weekly event', weekly(4)),
            ('every weekday', lambda n: [row('standup', 'Stand-up', march(3 + 7 * n + day, 9)) for day in range(4)]),
            ('four weeks', lambda n: [row('yoga', 'Yoga', march(5 + 7 * week, 19)) for week in range(4 * n, 4 * n + 4)]),
            ('one of four weeks', lambda n: [row('yoga', 'Yoga', march(5 + 7 * week, 19)) for week in range(n, n + 4)]),
            ('a month', lambda n: [row(name, name, datetime(2026, 3 + n, day, 9)) for name, day in (('Rent', 5), ('Tax', 20))]),
        ]:
            with self.subTest(name):
                self.goes_on(rows(0), rows(1))

    def test_a_month_that_was_not_loaded_before(self):
        in_march = [row('match', 'Match', march(day, 18)) for day in (7, 14, 21, 28)]
        in_april = [row('match', 'Match', march(day, 18)) for day in (35, 42, 49, 56)]
        fair, trip = row('fair', 'Fair', march(5, 9)), row('trip', 'Trip', march(58, 9))
        for name, first, then in [('something leaves', [fair] + in_march, in_april),
                                  ('something arrives', in_march, in_april + [trip]),
                                  ('an earlier month', in_april + [trip], in_march)]:
            with self.subTest(name):
                self.start_over()
                self.start(*first)
                self.sheet.rows = list(then)
                self.sync()
                self.assertEqual(len(self.calendar.shown()), 9)

    def test_a_sheet_that_starts_tomorrow(self):
        """At midnight, the times of the new day leave the sheet before they take place"""
        conference = row('trip', 'Conference', march(3, 9), hours=56)
        every = {'day': 1, 'three days': 3, 'week': 7, 'month': 31}
        for name, series, others, length in [
            ('daily', ['day'], [], 5), ('weekly', ['week'], [], 7), ('monthly', ['month'], [], 31),
            ('several', ['day', 'three days', 'week'], [], 7),
            ('next to an event of several days', ['week'], [conference], 7),
            ('next to one that lasts longer than the sheet', ['week'], [row('trip', 'Trip', march(8, 9), hours=72)], 7),
            ('something else arrives as well', ['three days'], [row('once', 'Concert', march(6, 21))], 3),
            ('only tomorrow', ['day'], [row('pills', 'Pills', march(day, 8)) for day in range(3, 9)], 1),
        ]:
            def rows(today):
                times = [row(s, f'Every {s}', march(day, 20)) for s in series for day in range(3, 80, every[s])] + others
                return [r for r in times if r['end'] > march(today + 1, 0) and r['start'] < march(today + 1 + length, 0)]
            with self.subTest(name):
                self.goes_on(rows(2), rows(3), after=timedelta(hours=16))  # Tuesday, 0:05

    def test_the_next_time_is_at_another_hour_or_day(self):
        """So it does not look like the next time of a recurring event"""
        def classes(*times):
            return [row('class', 'Class', time) for time in times]
        lunch, gym = row('b', 'Lunch', march(4, 12)), row('c', 'Gym', march(6, 18))
        concert = row('d', 'Concert', march(11, 21))
        midnight, in_between = timedelta(hours=16), timedelta(minutes=5)  # Tuesday 0:05 or Monday 8:10
        for name, first, then, after in [
            ('from tomorrow, a week later', [*classes(march(3, 10)), lunch, gym], [lunch, gym, *classes(march(10, 14))], midnight),
            ('from tomorrow, twice a week', [*classes(march(3, 18)), lunch], [lunch, *classes(march(6, 18))], midnight),
            ('next week, and something leaves', [*classes(march(5, 18)), gym], classes(march(10, 17)), in_between),
            ('next week, and something arrives', classes(march(5, 18)), [*classes(march(10, 17)), concert], in_between),
            ('next week, twice a week', classes(march(5, 18), march(6, 10)), classes(march(10, 17), march(12, 11)), in_between),
        ]:
            with self.subTest(name):
                self.goes_on(first, then, after)

    def test_next_week_arrives_while_google_is_busy(self):
        """What was decided in a sync that failed halfway still holds in the next one"""
        this_week, next_week = self.week(2), self.week(9)
        self.start(*this_week)
        self.sheet.rows = list(next_week)
        refused = []

        def trouble(called, done, event):
            if called == 'insert' and event['summary'] == 'Match':
                refused.append(event)
                raise google_error(503)
        self.calendar.trouble = trouble
        self.sync(after=timedelta(days=4, hours=8))  # Friday, 16:05
        self.calendar.trouble = lambda *details: None
        self.sync()
        self.assertTrue(refused)
        self.assertRows(*this_week, *next_week)

    def test_several_times_on_one_day(self):
        self.start(*(row('water', 'Water', march(2, hour), hours=0.5) for hour in (9, 11, 13)))
        self.sheet.rows = self.sheet.rows[1:] + [row('water', 'Water', march(2, 15), hours=0.5)]
        self.sync(after=timedelta(hours=1, minutes=30))
        self.assertCalendar('Mon 2 09:00 Water', 'Mon 2 11:00 Water', 'Mon 2 13:00 Water', 'Mon 2 15:00 Water')


class AfterTheUpdate(SyncTest):
    def test_a_database_from_version_4_0(self):
        """The first sync only learns which times are in the sheet, the next ones move events"""
        self.start(row('a', 'Dentist', march(4, 10)), row('b', 'Lunch', march(5, 12)))
        path = os.path.join(self.disk, main.DB_FILE)
        self.bucket.download_to_filename(path)
        with sqlite3.connect(path) as old:
            old.execute('DROP TABLE last_sheet')
        old.close()
        self.bucket.upload_from_filename(path)

        self.assertEqual(self.sync()['skipped'], 2)
        self.sheet.rows[0].update(start=march(6, 15), end=march(6, 16))
        self.assertEqual(self.sync()['moved'], 1)
        self.assertCalendar('Thu 5 12:00 Lunch', 'Fri 6 15:00 Dentist')


class OneEventPerRow(SyncTest):
    """Other ways in which the service used to make a second event"""

    def test_deleted_in_the_calendar(self):
        self.start(row('a', 'Dentist', march(4, 10)), row('b', 'Lunch', march(4, 12)))
        for remove in (lambda event_id: self.calendar.delete('primary', event_id).execute(), self.calendar.stored.pop):
            remove(next(event_id for event_id, e in self.calendar.stored.items()
                        if e['summary'] == 'Dentist' and e['status'] != 'cancelled'))
            self.assertCalendar('Wed 4 12:00 Lunch')
            for _ in range(4):
                self.assertEqual(self.sync()['errors'], 0)
            self.assertCalendar('Wed 4 10:00 Dentist', 'Wed 4 12:00 Lunch')

    def test_moved_and_deleted_in_the_calendar(self):
        self.start(row('a', 'Dentist', march(4, 10)))
        self.calendar.delete('primary', next(iter(self.calendar.stored))).execute()
        self.sheet.rows[0].update(start=march(5, 15), end=march(5, 16))
        self.sync()
        self.sync()
        self.assertCalendar('Thu 5 15:00 Dentist')

    def test_reset_and_sync(self):
        rows = [row('a', 'Dentist', march(4, 10)), row('b', 'Lunch', march(4, 12)), row('c', 'Lunch', march(4, 12))]
        self.start(*rows, row('d', 'Summer', datetime(2026, 7, 1, 10)))  # Another offset: summer time
        for options in ({}, {'json': {'force': True}}):
            self.assertEqual(self.web.post('/reset', **options).get_json()['status'], 'success')
            self.assertEqual(self.web.get('/stats').get_json()['synced_events']['total'], 0)

            def trouble(called, done, event):
                if called == 'list':
                    raise google_error(503)
            self.calendar.trouble = trouble
            self.assertEqual(self.sync()['status'], 'error')
            self.calendar.trouble = lambda *details: None
            self.assertEqual(self.sync()['created'], 0)
            self.assertEqual(len(self.calendar.shown()), 4)
        self.sheet.rows[1].update(name='Late lunch')
        self.sync()
        self.assertCalendar('Wed 4 10:00 Dentist', 'Wed 4 12:00 Late lunch', 'Wed 4 12:00 Lunch', 'Wed 1 10:00 Summer')
        self.web.post('/reset')
        self.sheet.rows[0].update(end=march(4, 12))
        self.assertEqual(self.sync()['updated'], 1)
        self.assertRows(*self.sheet.rows)

    def test_stopped_before_the_database_was_saved(self):
        self.start(row('a', 'Dentist', march(4, 10)), row('b', 'Lunch', march(6, 12)))
        saved = self.bucket.saved
        self.sheet.rows[0].update(start=march(5, 15), end=march(5, 16))
        self.sheet.rows.append(row('c', 'Gym', march(6, 18)))
        self.sync()
        self.bucket.saved = saved
        self.sync()
        self.assertCalendar('Thu 5 15:00 Dentist', 'Fri 6 12:00 Lunch', 'Fri 6 18:00 Gym')

    def test_another_change_after_a_sync_that_was_not_saved(self):
        """The calendar has events that the database does not know. No other row may move there"""
        yoga = [row('yoga', 'Yoga', march(day, 18)) for day in (3, 4, 5, 6)]
        lunch = row('b', 'Lunch', march(9, 12))
        this_week = [row('a', 'Class 1', march(3, 10)), row('b', 'Class 2', march(7, 16))]
        next_week = [row('a', 'Class 1', march(10, 10)), row('b', 'Class 2', march(14, 16))]
        dentist = row('c', 'Dentist', march(4, 15))
        for name, first, not_saved, then, stay in [
            ('Thursday is added, then Wednesday moves to Friday', yoga[:2] + [lunch], yoga[:3] + [lunch],
             [yoga[0], *yoga[2:], lunch], []),
            ('next week is loaded, then a row is added', this_week, next_week, next_week + [dentist], this_week),
        ]:
            with self.subTest(name):
                self.start_over()
                self.start(*first)
                saved = self.bucket.saved
                for rows in (not_saved, then):
                    self.sheet.rows = list(rows)
                    self.sync()
                    self.bucket.saved = saved
                self.assertRows(*then, *stay)

    def test_storage_is_busy(self):
        """Without the database, the service does not know which event belongs to which row"""
        self.start(row('a', 'Dentist', march(4, 10)), row('b', 'Lunch', march(6, 12)))
        self.sheet.rows[0].update(start=march(5, 15), end=march(5, 16))
        for stand_in, method in [(main.storage, 'Client'), (self.bucket, 'exists'), (self.bucket, 'download_to_filename')]:
            with mock.patch.object(stand_in, method, side_effect=google_error(503)):
                self.assertEqual(self.web.post('/sync').status_code, 500)
        self.assertEqual(self.sync()['moved'], 1)
        self.assertCalendar('Thu 5 15:00 Dentist', 'Fri 6 12:00 Lunch')

    def test_the_database_can_not_be_saved(self):
        """That is an error, although the events are in the calendar. The next sync finds them there"""
        self.start(row('a', 'Dentist', march(4, 10)), row('b', 'Lunch', march(6, 12)))
        self.sheet.rows[0].update(start=march(5, 15), end=march(5, 16))
        self.sheet.rows.append(row('c', 'Gym', march(6, 18)))
        with mock.patch.object(self.bucket, 'upload_from_filename', side_effect=google_error(403)):
            for _ in range(2):
                self.assertEqual(self.web.post('/sync').status_code, 500)
                self.assertRows(*self.sheet.rows)
            self.assertEqual(self.web.post('/reset').get_json()['status'], 'error')
        self.sync()
        self.assertRows(*self.sheet.rows)

    def test_google_is_busy(self):
        self.start(row('a', 'Dentist', march(4, 10)), row('b', 'Lunch', march(4, 12)))
        self.sheet.rows.append({'id': 'c', 'name': 'Half typed', 'start': '', 'end': ''})  # Written to the database first
        for method in ('get', 'patch', 'list'):
            for status in (403, 429, 500):
                def trouble(called, done, event):
                    if called == method and not done:
                        raise google_error(status)
                self.calendar.trouble = trouble
                self.sheet.rows[0]['end'] += timedelta(minutes=5)
                self.sync()
                self.calendar.trouble = lambda *details: None
                self.assertEqual(self.sync(new_container=False)['updated'], 1)
                self.assertCalendar('Wed 4 10:00 Dentist', 'Wed 4 12:00 Lunch')

    def test_an_answer_that_got_lost(self):
        def trouble(called, done, event):
            if called == 'insert' and done and not lost:
                lost.append(event)
                raise TimeoutError('timed out')
        lost = []
        self.calendar.trouble = trouble
        self.start(row('a', 'Dentist', march(4, 10)))
        self.sync()
        self.assertEqual(len(lost), 1)
        self.assertCalendar('Wed 4 10:00 Dentist')

    def test_two_syncs_at_once(self):
        both_creating = threading.Barrier(2)

        def trouble(called, done, event):
            if called == 'insert' and not done:
                try:
                    both_creating.wait(timeout=0.5)
                except threading.BrokenBarrierError:
                    pass  # Only one sync is running, as it should be
        self.calendar.trouble = trouble
        self.sheet.rows = [row('a', 'Dentist', march(4, 10)), row('b', 'Lunch', march(4, 12))]
        syncs = [threading.Thread(target=lambda: main.app.test_client().post('/sync')) for _ in range(2)]
        for thread in syncs:
            thread.start()
        for thread in syncs:
            thread.join()
        self.assertCalendar('Wed 4 10:00 Dentist', 'Wed 4 12:00 Lunch')

    def test_a_request_does_not_wait_for_ever(self):
        self.start(row('a', 'Dentist', march(4, 10)))
        with mock.patch.object(main.Config, 'LOCK_TIMEOUT', 0.01), main.database_lock:
            self.assertEqual(self.web.post('/sync').status_code, 503)
        self.assertEqual(self.sync()['skipped'], 1)

    def test_a_new_event_id(self):
        self.start(row('a', 'Dentist', march(4, 10)), row('b', 'Lunch', march(4, 12)))
        self.sheet.rows[0]['id'] = 'another'
        self.sync()
        self.assertCalendar('Wed 4 10:00 Dentist', 'Wed 4 12:00 Lunch')


if __name__ == '__main__':
    unittest.main()
