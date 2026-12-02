import json
import sqlite3
import threading
from bisect import bisect_right
from contextlib import contextmanager
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .config import DATA

TZ = ZoneInfo('America/Sao_Paulo')


class Database:
    def __init__(self, path=DATA / 'history.sqlite3'):
        self.path = path
        self.local = threading.local()   # One open connection per thread: opening one per query was a steady cost on the notebook.
        with self.connect() as db:
            db.executescript('''
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY, started REAL NOT NULL, ended REAL,
                    last_seen REAL NOT NULL, max_people INTEGER NOT NULL DEFAULT 1,
                    identity TEXT NOT NULL DEFAULT 'unknown', note TEXT NOT NULL DEFAULT '',
                    reason TEXT
                );
                CREATE TABLE IF NOT EXISTS clips (
                    id TEXT PRIMARY KEY, event_id INTEGER NOT NULL REFERENCES events(id),
                    started REAL NOT NULL, ended REAL, duration REAL NOT NULL DEFAULT 0,
                    state TEXT NOT NULL DEFAULT 'recording',
                    delivery TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                    retry_at REAL NOT NULL DEFAULT 0, error TEXT, message_id TEXT,
                    recipient TEXT, sent_at REAL
                );
                CREATE TABLE IF NOT EXISTS clip_deliveries (
                    clip_id TEXT NOT NULL REFERENCES clips(id) ON DELETE CASCADE,
                    recipient TEXT NOT NULL, father_only INTEGER NOT NULL DEFAULT 1,
                    delivery TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                    retry_at REAL NOT NULL DEFAULT 0, error TEXT, message_id TEXT, sent_at REAL,
                    PRIMARY KEY(clip_id,recipient)
                );
                CREATE INDEX IF NOT EXISTS idx_clips_event ON clips(event_id);
                CREATE INDEX IF NOT EXISTS idx_events_started ON events(started);
                -- The job loops poll these states every few seconds.
                CREATE INDEX IF NOT EXISTS idx_clips_state ON clips(state);
                CREATE INDEX IF NOT EXISTS idx_deliveries_state ON clip_deliveries(delivery);
                CREATE TABLE IF NOT EXISTS people (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, is_father INTEGER NOT NULL DEFAULT 0,
                    created REAL NOT NULL
                );
                -- is_father marks the people the family monitors (the father, plus any other elderly relative or child).
                DROP INDEX IF EXISTS one_father;
                INSERT OR IGNORE INTO people(id,name,is_father,created) VALUES('father','Meu pai',1,0);
                CREATE TABLE IF NOT EXISTS person_tracks (
                    id INTEGER PRIMARY KEY, event_id INTEGER NOT NULL REFERENCES events(id),
                    track_key TEXT NOT NULL, started REAL NOT NULL, last_seen REAL NOT NULL,
                    person_id TEXT REFERENCES people(id) ON DELETE SET NULL,
                    suggested_id TEXT REFERENCES people(id) ON DELETE SET NULL,
                    similarity REAL, reviewed INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(event_id,track_key)
                );
                CREATE TABLE IF NOT EXISTS person_samples (
                    id TEXT PRIMARY KEY, track_id INTEGER NOT NULL REFERENCES person_tracks(id),
                    created REAL NOT NULL, feature BLOB NOT NULL, model TEXT NOT NULL,
                    quality REAL NOT NULL, person_id TEXT REFERENCES people(id) ON DELETE SET NULL
                );
                CREATE INDEX IF NOT EXISTS sample_track ON person_samples(track_id);
                CREATE INDEX IF NOT EXISTS sample_person ON person_samples(person_id);
                CREATE TABLE IF NOT EXISTS recognition_meta (id INTEGER PRIMARY KEY, revision INTEGER NOT NULL);
                INSERT OR IGNORE INTO recognition_meta VALUES(1,0);
                CREATE TABLE IF NOT EXISTS push_subscriptions (
                    endpoint TEXT PRIMARY KEY, user_id TEXT, keys TEXT NOT NULL, agent TEXT NOT NULL DEFAULT '',
                    created REAL NOT NULL, last_ok REAL, presence INTEGER NOT NULL DEFAULT 1,
                    presence_filter TEXT NOT NULL DEFAULT 'all', presence_quiet INTEGER NOT NULL DEFAULT 0,
                    muted TEXT NOT NULL DEFAULT '[]'
                );
                CREATE TABLE IF NOT EXISTS learning_suggestions (
                    sample_id TEXT PRIMARY KEY REFERENCES person_samples(id) ON DELETE CASCADE,
                    person_id TEXT NOT NULL REFERENCES people(id) ON DELETE CASCADE,
                    score REAL NOT NULL, created REAL NOT NULL, state TEXT NOT NULL DEFAULT 'pending'
                );
                CREATE TABLE IF NOT EXISTS alerts (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, created REAL NOT NULL, message TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_alerts_created ON alerts(created);
                CREATE TABLE IF NOT EXISTS alert_deliveries (
                    alert_id TEXT NOT NULL REFERENCES alerts(id) ON DELETE CASCADE, recipient TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                    retry_at REAL NOT NULL DEFAULT 0, error TEXT, sent_at REAL, PRIMARY KEY(alert_id,recipient)
                );
                -- Restricted mode keeps a few photos of records recorded without video.
                CREATE TABLE IF NOT EXISTS event_photos (
                    id TEXT PRIMARY KEY, event_id INTEGER NOT NULL REFERENCES events(id), created REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_photos_event ON event_photos(event_id);
                -- Family photos for the kitchen screen's photo frame (files live in data/photos).
                CREATE TABLE IF NOT EXISTS photos (
                    id TEXT PRIMARY KEY, author TEXT NOT NULL, user_id TEXT, created REAL NOT NULL
                );
                -- Messages for one person, shown on the kitchen screen when they are recognised.
                CREATE TABLE IF NOT EXISTS person_messages (
                    id TEXT PRIMARY KEY, to_person TEXT NOT NULL REFERENCES people(id) ON DELETE CASCADE, author TEXT NOT NULL, user_id TEXT,
                    text TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL, once INTEGER NOT NULL DEFAULT 1,
                    shown INTEGER NOT NULL DEFAULT 0, last_shown REAL, read_at REAL, single INTEGER NOT NULL DEFAULT 0
                );
                -- Notes left for the kitchen screen; each one disappears at its expiry.
                CREATE TABLE IF NOT EXISTS reminders (
                    id TEXT PRIMARY KEY, author TEXT NOT NULL, user_id TEXT, text TEXT NOT NULL,
                    created REAL NOT NULL, expires REAL NOT NULL
                );
                -- Each time someone goes into a restricted area (the fridge), so the family can follow how often.
                CREATE TABLE IF NOT EXISTS restricted_visits (
                    id INTEGER PRIMARY KEY, camera_id TEXT NOT NULL, started REAL NOT NULL, person TEXT, area TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_restricted_visits_started ON restricted_visits(started);
                -- Each time a person who was named on the camera turns "unknown" while still around, and whether the name came back.
                CREATE TABLE IF NOT EXISTS identity_log (
                    id INTEGER PRIMARY KEY, at REAL NOT NULL, camera_id TEXT NOT NULL DEFAULT '', person_id TEXT NOT NULL, track_key TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL, source TEXT NOT NULL DEFAULT '', age REAL, detail TEXT NOT NULL DEFAULT '', recovered_after REAL
                );
                CREATE INDEX IF NOT EXISTS idx_identity_log_at ON identity_log(at);
                -- Family logbook: dated notes written in the dashboard.
                CREATE TABLE IF NOT EXISTS journal (
                    id TEXT PRIMARY KEY, author TEXT NOT NULL, user_id TEXT, text TEXT NOT NULL, tag TEXT NOT NULL DEFAULT 'geral', created REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_journal_created ON journal(created);
                -- Faces taken out of recognition by the smart clean-up; kept for a while so they can be restored.
                CREATE TABLE IF NOT EXISTS gallery_quarantine (
                    sample_id TEXT PRIMARY KEY REFERENCES person_samples(id) ON DELETE CASCADE,
                    person_id TEXT NOT NULL REFERENCES people(id) ON DELETE CASCADE, created REAL NOT NULL
                );
                -- How usable each saved face is (clear / profile / unclear), measured once.
                CREATE TABLE IF NOT EXISTS sample_views (
                    sample_id TEXT PRIMARY KEY REFERENCES person_samples(id) ON DELETE CASCADE, score REAL, yaw REAL
                );
                CREATE TABLE IF NOT EXISTS face_enrollments (
                    id TEXT PRIMARY KEY, person_id TEXT NOT NULL REFERENCES people(id) ON DELETE CASCADE,
                    created REAL NOT NULL, feature BLOB NOT NULL, model TEXT NOT NULL, quality REAL NOT NULL
                );
            ''')
            # Import legacy delivery evidence only once, without backfilling newly
            # added recipients onto already sent or intentionally skipped clips.
            db.execute("""INSERT OR IGNORE INTO clip_deliveries
                (clip_id,recipient,delivery,attempts,retry_at,error,message_id,sent_at)
                SELECT c.id,c.recipient,c.delivery,c.attempts,c.retry_at,c.error,c.message_id,c.sent_at
                FROM clips c WHERE c.recipient IS NOT NULL AND c.recipient!=''
                AND c.delivery IN ('sent','sending','uncertain','failed','retry')
                AND NOT EXISTS(SELECT 1 FROM clip_deliveries d WHERE d.clip_id=c.id)""")
            columns = {r['name'] for r in db.execute('PRAGMA table_info(events)')}
            if 'identity_source' not in columns:
                db.execute("ALTER TABLE events ADD COLUMN identity_source TEXT NOT NULL DEFAULT 'legacy'")
            for name,definition in [('kind',"TEXT NOT NULL DEFAULT 'presence'"),
                                    ('analysis_state',"TEXT NOT NULL DEFAULT 'none'"),
                                    ('analysis_progress','REAL NOT NULL DEFAULT 0'),
                                    ('analysis_error','TEXT'),
                                    ('camera_id',"TEXT NOT NULL DEFAULT 'main'"),
                                    ('camera_name',"TEXT NOT NULL DEFAULT ''"),
                                    ('camera_settings',"TEXT NOT NULL DEFAULT '{}'"),
                                    ('hidden','INTEGER NOT NULL DEFAULT 0')]:
                if name not in columns:
                    db.execute(f'ALTER TABLE events ADD COLUMN {name} {definition}')
            db.execute('CREATE INDEX IF NOT EXISTS idx_events_camera_started ON events(camera_id,started)')
            clip_columns = {r['name'] for r in db.execute('PRAGMA table_info(clips)')}
            if 'analyzed' not in clip_columns:
                db.execute('ALTER TABLE clips ADD COLUMN analyzed INTEGER NOT NULL DEFAULT 0')
            push_columns = {r['name'] for r in db.execute('PRAGMA table_info(push_subscriptions)')}
            for name, definition in (('presence', 'INTEGER NOT NULL DEFAULT 1'), ('presence_filter', "TEXT NOT NULL DEFAULT 'all'"),
                                     ('presence_quiet', 'INTEGER NOT NULL DEFAULT 0'), ('muted', "TEXT NOT NULL DEFAULT '[]'")):
                if name not in push_columns:
                    db.execute(f'ALTER TABLE push_subscriptions ADD COLUMN {name} {definition}')
            if 'person_id' not in columns:
                db.execute('ALTER TABLE events ADD COLUMN person_id TEXT')   # Who the family said was in a record that has no individual tracks.
            visit_columns = {r['name'] for r in db.execute('PRAGMA table_info(restricted_visits)')}
            if 'kind' not in visit_columns:
                db.execute("ALTER TABLE restricted_visits ADD COLUMN kind TEXT NOT NULL DEFAULT ''")   # father / family / unknown, as seen when it happened.
            if 'seconds' not in visit_columns:
                db.execute('ALTER TABLE restricted_visits ADD COLUMN seconds REAL')   # How long the visit lasted.
            if 'verdict' not in visit_columns:
                db.execute('ALTER TABLE restricted_visits ADD COLUMN verdict TEXT')   # What a person said afterwards: father / other.
            if 'person_id' not in visit_columns:
                db.execute('ALTER TABLE restricted_visits ADD COLUMN person_id TEXT')   # Who the review said it was (a registered person), when it said.
            if 'area' not in {r['name'] for r in db.execute('PRAGMA table_info(restricted_visits)')}:
                db.execute("ALTER TABLE restricted_visits ADD COLUMN area TEXT NOT NULL DEFAULT ''")
            if db.execute('PRAGMA user_version').fetchone()[0] < 1:
                # "Someone appeared" for every presence was too noisy: devices move to "only when the father is recognised" once (they can switch back).
                db.execute("UPDATE push_subscriptions SET presence_filter='father' WHERE presence_filter='all'")
                db.execute('PRAGMA user_version = 1')
            if 'image' not in {r['name'] for r in db.execute('PRAGMA table_info(alerts)')}:
                db.execute('ALTER TABLE alerts ADD COLUMN image INTEGER NOT NULL DEFAULT 0')
            message_columns = {r['name'] for r in db.execute('PRAGMA table_info(person_messages)')}
            if 'read_at' not in message_columns:
                db.execute('ALTER TABLE person_messages ADD COLUMN read_at REAL')   # When the person tapped "Li" on the screen.
            if 'single' not in message_columns:
                db.execute('ALTER TABLE person_messages ADD COLUMN single INTEGER NOT NULL DEFAULT 0')   # View-once: shown 30 s, then gone.
            if 'phone' not in {r['name'] for r in db.execute('PRAGMA table_info(people)')}:
                db.execute('ALTER TABLE people ADD COLUMN phone TEXT')   # WhatsApp number (digits with country code) of a family member the screen can call by name.
            if 'birthday' not in {r['name'] for r in db.execute('PRAGMA table_info(people)')}:
                db.execute('ALTER TABLE people ADD COLUMN birthday TEXT')   # ISO date (YYYY-MM-DD), used for the kitchen screen's greeting.
            people_columns = {r['name'] for r in db.execute('PRAGMA table_info(people)')}
            if 'relation' not in people_columns:
                db.execute("ALTER TABLE people ADD COLUMN relation TEXT NOT NULL DEFAULT 'family'")   # family / friend / visitor / service (prestador).
            if 'allowed_hours' not in people_columns:
                db.execute('ALTER TABLE people ADD COLUMN allowed_hours TEXT')   # "HH:MM-HH:MM": a prestador fora dessa janela conta como desconhecido.
            track_columns = {r['name'] for r in db.execute('PRAGMA table_info(person_tracks)')}
            if 'diagnostic' not in track_columns:
                db.execute("ALTER TABLE person_tracks ADD COLUMN diagnostic TEXT NOT NULL DEFAULT '{}'")
            if 'recognition_kind' not in track_columns:
                db.execute("ALTER TABLE person_tracks ADD COLUMN recognition_kind TEXT NOT NULL DEFAULT 'body'")
                db.execute('ALTER TABLE person_tracks ADD COLUMN recognized_at REAL')
                db.execute('UPDATE person_tracks SET suggested_id=NULL,similarity=NULL WHERE reviewed=0')

    @contextmanager
    def connect(self):
        db = getattr(self.local, 'db', None)
        if db is None:
            db = self.local.db = sqlite3.connect(self.path, timeout=15)
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('PRAGMA synchronous=NORMAL')  # safe with WAL; avoids an fsync per commit
        depth = getattr(self.local, 'depth', 0)
        self.local.depth = depth + 1
        try:
            if depth:
                yield db   # Nested use in the same thread: the outer block owns the transaction.
            else:
                with db:
                    yield db
        finally:
            self.local.depth = depth

    def execute(self, query, params=()):
        with self.connect() as db:
            return db.execute(query, params).lastrowid

    def rows(self, query, params=()):
        with self.connect() as db:
            return [dict(r) for r in db.execute(query, params).fetchall()]

    def start_event(self, now, count, kind='presence', camera_id='main', camera_name='', camera_settings=None):
        return self.execute('INSERT INTO events(started,last_seen,max_people,kind,camera_id,camera_name,camera_settings) VALUES(?,?,?,?,?,?,?)',
                            (now, now, count, kind, camera_id, camera_name, json.dumps(camera_settings or {})))

    def touch_event(self, event_id, now, count):
        self.execute('UPDATE events SET last_seen=?, max_people=MAX(max_people,?) WHERE id=?', (now, count, event_id))

    def add_photo(self, photo_id, event_id, now):
        self.execute('INSERT INTO event_photos(id,event_id,created) VALUES(?,?,?)', (photo_id, event_id, now))

    def end_event(self, event_id, now, reason):
        self.execute('UPDATE events SET ended=?, reason=? WHERE id=?', (now, reason, event_id))

    def aggregate_delivery(self, clip_id):
        """Summarize per-recipient deliveries onto the clip row shown in the history."""
        rows = self.rows('SELECT * FROM clip_deliveries WHERE clip_id=?', (clip_id,))
        if not rows:
            return
        active = [r for r in rows if r['delivery'] != 'cancelled']
        state = aggregate_state({r['delivery'] for r in active})
        errors = [r['error'] for r in active if r['error']]
        waiting = [r['retry_at'] for r in active if r['delivery'] in ('pending', 'retry')]
        single = active[0] if len(active) == 1 else None
        self.execute('UPDATE clips SET delivery=?,attempts=?,retry_at=?,error=?,sent_at=?,message_id=?,recipient=? WHERE id=?', (
            state, sum(r['attempts'] for r in rows), min(waiting, default=0), errors[0] if errors else None,
            max((r['sent_at'] or 0 for r in active), default=0) if state == 'sent' else None,
            single and single['message_id'], single and single['recipient'], clip_id))

    def recover(self):
        # The gateway deduplicates alert ids, so an interrupted text can simply be retried.
        self.execute("UPDATE alert_deliveries SET state='pending' WHERE state='sending'")
        self.execute("UPDATE events SET analysis_state='interrupted',analysis_error='Análise interrompida pelo reinício.' WHERE analysis_state='running'")
        self.execute("UPDATE events SET ended=last_seen,reason='interrupted' WHERE ended IS NULL")
        self.execute("UPDATE clips SET state='processing' WHERE state='recording'")
        interrupted=self.rows("SELECT DISTINCT clip_id FROM clip_deliveries WHERE delivery='sending'")
        self.execute("UPDATE clip_deliveries SET delivery='uncertain',error='Envio interrompido; confira o WhatsApp antes de reenviar.' WHERE delivery='sending'")
        for row in interrupted:self.aggregate_delivery(row['clip_id'])
        # An interrupted upload may already have reached WhatsApp. Require manual retry.
        self.execute("UPDATE clips SET delivery='uncertain',error='Envio interrompido; confira o WhatsApp antes de reenviar.' WHERE delivery='sending'")

    def history(self, limit=30, offset=0, identity='all', camera_id=None):
        # Records emptied by "clear history" stay only as the source of taught faces.
        conditions, params = ['hidden=0'], []
        if identity != 'all':
            conditions.append('identity=?'); params.append(identity)
        if camera_id:
            conditions.append('camera_id=?'); params.append(camera_id)
        where = 'WHERE ' + ' AND '.join(conditions) if conditions else ''
        with self.connect() as db:
            events = [dict(r) for r in db.execute(f'SELECT * FROM events {where} ORDER BY started DESC LIMIT ? OFFSET ?', (*params, limit, offset))]
            attach_details(db, events)
            total = db.execute(f'SELECT COUNT(*) FROM events {where}', params).fetchone()[0]
        return {'events': events, 'total': total}

    def event(self, event_id):
        """One event with its clips, deliveries and people, or None."""
        with self.connect() as db:
            events = [dict(r) for r in db.execute('SELECT * FROM events WHERE id=?', (event_id,))]
            attach_details(db, events)
        return events[0] if events else None

    def track_details(self, event_id):
        with self.connect() as db:
            return load_tracks(db, [event_id]).get(event_id, [])

    def stats(self, camera_id=None, now=None):
        """Last seven days up to `now` (default: the current time)."""
        scope = ' AND camera_id=?' if camera_id else ''
        clip_scope = ' AND event_id IN (SELECT id FROM events WHERE camera_id=?)' if camera_id else ''
        params = (camera_id,) if camera_id else ()
        today = (datetime.fromtimestamp(now, TZ) if now else datetime.now(TZ)).replace(hour=0, minute=0, second=0, microsecond=0)
        dates = [today - timedelta(days=i) for i in reversed(range(7))]
        starts = [day.timestamp() for day in dates]
        days = [{'date': day.date().isoformat(), 'total': 0, 'father': 0, 'unknown': 0} for day in dates]
        with self.connect() as db:
            # One pass over the week instead of one query per day.
            for started, identity in db.execute(f"SELECT started,identity FROM events WHERE kind='presence' AND started>=?{scope}", (starts[0], *params)):
                day = days[bisect_right(starts, started) - 1]
                day['total'] += 1
                if identity in ('father', 'unknown'):
                    day[identity] += 1
            one = lambda query, args=params: db.execute(query, args).fetchone()[0]
            return {
                'days': days, 'today': days[-1],
                'last_presence': one(f"SELECT MAX(last_seen) FROM events WHERE kind='presence'{scope}"),
                'pending': one(f"SELECT COUNT(*) FROM clips WHERE state='ready' AND delivery NOT IN ('sent','skipped'){clip_scope}"),
                'sent_today': one(f'SELECT COUNT(*) FROM clips WHERE sent_at>=?{clip_scope}', (starts[-1], *params)),
                'recorded_seconds_today': one(f'SELECT COALESCE(SUM(duration),0) FROM clips WHERE started>=?{clip_scope}', (starts[-1], *params)),
            }


def aggregate_state(states):
    """The most actionable state among a clip's active recipients."""
    if not states:
        return 'skipped'
    if states == {'sent'}:
        return 'sent'
    if 'sending' in states:
        return 'sending'
    if 'sent' in states:
        return 'partial'
    return next((state for state in ('pending', 'retry', 'uncertain') if state in states), 'failed')


def ids_param(ids):
    # A single JSON parameter avoids SQLite's bound-variable limit for long lists.
    return json.dumps(list(ids))


def attach_details(db, events):
    """Load clips, deliveries and people for many events in a few queries."""
    if not events:
        return
    clips = {}
    for row in db.execute('SELECT * FROM clips WHERE event_id IN (SELECT value FROM json_each(?)) ORDER BY started', (ids_param(e['id'] for e in events),)):
        clips.setdefault(row['event_id'], []).append({**dict(row), 'deliveries': []})
    by_id = {clip['id']: clip for items in clips.values() for clip in items}
    for row in db.execute('SELECT * FROM clip_deliveries WHERE clip_id IN (SELECT value FROM json_each(?)) ORDER BY recipient', (ids_param(by_id),)):
        by_id[row['clip_id']]['deliveries'].append(dict(row))
    names = {r['id']: r['name'] for r in db.execute('SELECT id,name FROM people')}
    photos = {}
    for row in db.execute('SELECT * FROM event_photos WHERE event_id IN (SELECT value FROM json_each(?)) ORDER BY created', (ids_param(e['id'] for e in events),)):
        photos.setdefault(row['event_id'], []).append(dict(row))
    # Manual recordings only list people after their offline analysis finished.
    analyzed = [e['id'] for e in events if e['kind'] != 'manual' or e['analysis_state'] == 'complete']
    tracks = load_tracks(db, analyzed)
    for event in events:
        event['clips'] = clips.get(event['id'], [])
        event['photos'] = photos.get(event['id'], [])
        event['people'] = tracks.get(event['id'], [])
        event['person_name'] = names.get(event.get('person_id'))
        event['probable_father'] = any(t['suggested_is_father'] and not t['reviewed'] for t in event['people'])


def load_tracks(db, event_ids):
    tracks = {}
    if not event_ids:
        return tracks
    rows = [dict(r) for r in db.execute('''SELECT t.*, p.name, p.is_father, s.name AS suggested_name,
        s.is_father AS suggested_is_father FROM person_tracks t
        LEFT JOIN people p ON p.id=t.person_id LEFT JOIN people s ON s.id=t.suggested_id
        WHERE event_id IN (SELECT value FROM json_each(?)) ORDER BY t.started,t.id''', (ids_param(event_ids),))]
    samples = {}
    for row in db.execute("""SELECT id,created,quality,person_id,track_id FROM person_samples
        WHERE track_id IN (SELECT value FROM json_each(?)) AND model LIKE 'sface-%' ORDER BY quality DESC,created DESC""",
            (ids_param(r['id'] for r in rows),)):
        sample = dict(row)
        samples.setdefault(sample.pop('track_id'), []).append(sample)
    for row in rows:
        row['diagnostic'] = json.loads(row['diagnostic'])
        row['samples'] = samples.get(row['id'], [])
        tracks.setdefault(row['event_id'], []).append(row)
    return tracks
