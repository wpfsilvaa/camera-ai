import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from app.alerts import Alerts
from app.db import TZ, Database
from app.pacing import Greeter
from app.push import Push
from app.recognition import Recognition, check_relation, within_hours

KEYS = {'p256dh': 'BPUBLIC', 'auth': 'SECRET'}


def at(hour, minute=0):
    return datetime(2026, 12, 1, hour, minute, tzinfo=TZ).timestamp()


class RelationRules(unittest.TestCase):
    def test_validation(self):
        self.assertEqual(check_relation('friend', '08:00-17:00'), ('friend', None))   # Only a prestador has hours.
        self.assertEqual(check_relation('service', '8:00-17:00'), ('service', '08:00-17:00'))
        self.assertEqual(check_relation('service', ''), ('service', None))
        with self.assertRaises(ValueError):
            check_relation('vizinho')
        with self.assertRaises(ValueError):
            check_relation('service', 'de manhã')

    def test_window_including_one_that_crosses_midnight(self):
        self.assertTrue(within_hours(None, at(3)))
        self.assertTrue(within_hours('08:00-17:00', at(9)))
        self.assertFalse(within_hours('08:00-17:00', at(20)))
        self.assertTrue(within_hours('22:00-06:00', at(23)))
        self.assertTrue(within_hours('22:00-06:00', at(5)))
        self.assertFalse(within_hours('22:00-06:00', at(12)))


class VisitorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        path = Path(self.tmp.name)
        self.db = Database(path / 'history.sqlite3')
        self.recognition = Recognition(self.db, path / 'people')

    def tearDown(self):
        self.tmp.cleanup()

    def test_relation_is_stored_and_changed(self):
        pid = self.recognition.create_person('Marcos', 'friend')
        self.assertEqual(self.db.rows('SELECT relation,allowed_hours FROM people WHERE id=?', (pid,))[0], {'relation': 'friend', 'allowed_hours': None})
        self.recognition.set_relation(pid, 'service', '08:00-17:00')
        self.assertEqual(self.db.rows('SELECT relation,allowed_hours FROM people WHERE id=?', (pid,))[0], {'relation': 'service', 'allowed_hours': '08:00-17:00'})
        with self.assertRaises(KeyError):
            self.recognition.set_relation('nao-existe', 'friend')
        with self.assertRaises(ValueError):
            self.recognition.set_relation('father', 'friend')

    def test_old_profiles_default_to_family(self):
        self.db.execute('INSERT INTO people(id,name,created) VALUES(?,?,?)', ('ana', 'Ana', 1))
        self.assertEqual(self.db.rows("SELECT relation FROM people WHERE id='ana'")[0]['relation'], 'family')

    def test_prestador_is_a_stranger_outside_the_hours(self):
        pid = self.recognition.create_person('Diarista', 'service', '08:00-17:00')
        self.recognition.load_gallery() if self.recognition.encoder else None
        self.recognition.relations = {pid: ('service', '08:00-17:00')}
        self.assertEqual(self.recognition.relation_of(pid, at(10)), ('service', True))
        self.assertEqual(self.recognition.relation_of(pid, at(21)), ('service', False))
        self.assertEqual(self.recognition.relation_of('ana', at(21)), ('family', True))

    def _unknown_track(self, face=True):
        event = self.db.execute('INSERT INTO events(started,last_seen,ended) VALUES(?,?,?)', (1_000_000, 1_000_100, 1_000_100))
        track = self.db.execute("INSERT INTO person_tracks(event_id,track_key,started,last_seen,recognition_kind) VALUES(?,?,?,?,'face')", (event, 'k', 1_000_000, 1_000_100))
        if face:
            self.db.execute("INSERT INTO person_samples(id,track_id,created,quality,model,feature) VALUES(?,?,?,?,?,?)",
                            ('s1', track, 1_000_050, 80.0, 'sface-test', b'\0' * 512))
        return track

    def test_registering_an_unknown_face_names_it_in_one_step(self):
        track = self._unknown_track()
        self.assertEqual([t['id'] for t in self.recognition.unknown_visitors(since=0)], [track])
        pid = self.recognition.register_visitor(track, '  Marcos  ', 'friend')
        person = self.db.rows('SELECT name,relation FROM people WHERE id=?', (pid,))[0]
        self.assertEqual(person, {'name': 'Marcos', 'relation': 'friend'})
        self.assertEqual(self.db.rows('SELECT person_id,reviewed FROM person_tracks WHERE id=?', (track,))[0], {'person_id': pid, 'reviewed': 1})
        self.assertEqual(self.recognition.unknown_visitors(since=0), [])   # Named: leaves the list.

    def test_unknown_list_offers_the_systems_guess_and_a_known_person_can_be_confirmed(self):
        pid = self.recognition.create_person('Waldemar')
        track = self._unknown_track()
        self.db.execute('UPDATE person_tracks SET suggested_id=?,similarity=0.31 WHERE id=?', (pid, track))
        item = self.recognition.unknown_visitors(since=0)[0]
        self.assertEqual((item['suggested_id'], item['suggested_name']), (pid, 'Waldemar'))
        self.recognition.confirm(track, pid, sample_ids=[item['samples'][0]['id']])   # What "É esta pessoa" does.
        self.assertEqual(self.db.rows('SELECT person_id FROM person_samples WHERE id=?', ('s1',))[0]['person_id'], pid)
        self.assertEqual(self.recognition.unknown_visitors(since=0), [])

    def test_registering_without_a_clear_face_leaves_no_empty_profile(self):
        track = self._unknown_track(face=False)
        before = self.db.rows('SELECT COUNT(*) AS n FROM people')[0]['n']
        with self.assertRaises(ValueError):
            self.recognition.register_visitor(track, 'Marcos')
        self.assertEqual(self.db.rows('SELECT COUNT(*) AS n FROM people')[0]['n'], before)


class AnnouncementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / 'history.sqlite3')
        self.sent = []
        self.push = Push(self.db, sender=lambda **kw: self.sent.append(kw))
        self.push.subscribe('u1', {'endpoint': 'https://push/unk', 'keys': KEYS})
        self.push.set_presence('https://push/unk', True, 'unknown')
        self.told = []
        self.push.visit_handler = lambda *args: self.told.append(args)
        self.push.notify = self.push.send_all

    def tearDown(self):
        self.tmp.cleanup()

    def track(self, relation='friend', expected=True):
        return {'id': 1, 'person_id': 'marcos', 'name': 'Marcos', 'relation': relation, 'expected': expected, 'monitored': False}

    def test_a_named_friend_is_announced_once_per_cooldown(self):
        self.push.announce_visit(self.track(), 'main', 'Porta', 5_000_000)
        self.push.announce_visit(self.track(), 'main', 'Porta', 5_000_100)
        self.assertEqual(len(self.sent), 1)
        self.assertIn('Marcos (amigo(a)) chegou', self.sent[0]['data'])
        self.assertEqual([t[0] for t in self.told], ['visit'])

    def test_family_is_not_announced_as_a_visit(self):
        self.push.announce_visit(self.track('family'), 'main', 'Porta', 5_000_000)
        self.assertEqual((self.sent, self.told), ([], []))

    def test_prestador_outside_the_hours_is_flagged(self):
        self.push.announce_visit(self.track('service', expected=False), 'main', 'Porta', 5_000_000)
        self.assertIn('fora do horário combinado', self.sent[0]['data'])
        self.assertEqual([t[0] for t in self.told], ['late'])


class GreetingTests(unittest.TestCase):
    def test_visitor_is_welcomed_without_the_daily_briefing(self):
        greeter = Greeter()
        from datetime import date
        greeting = greeter.update([{'person_id': 'marcos', 'name': 'Marcos Silva', 'relation': 'friend'}], 1000, {'marcos': '1990-12-01'}, date(2026, 12, 1))
        self.assertEqual((greeting['name'], greeting.get('visitor')), ('Marcos', True))
        self.assertNotIn('birthday', greeting)
        self.assertNotIn('daily', greeting)


if __name__ == '__main__':
    unittest.main()
