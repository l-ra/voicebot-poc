"""Opt-in transcript archive: no audio, no raw events, no storage before consent."""
import os
import re
import sqlite3
from pathlib import Path
from datetime import datetime, timezone, timedelta

ROLES={'session.input_transcript.delta':'user','session.output_transcript.delta':'assistant'}
def now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')

class Archive:
    def __init__(self,path,days=30):
        self.days=days
        if path!=':memory:':
            p=Path(path)
            p.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
            fd=os.open(p,os.O_CREAT|os.O_RDWR,0o600)
            os.close(fd)
            p.chmod(0o600)
        self.db=sqlite3.connect(path)
        self.db.row_factory=sqlite3.Row
        self.db.execute('PRAGMA foreign_keys=ON')
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('PRAGMA secure_delete=ON')
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS calls(
            id TEXT PRIMARY KEY, mode TEXT NOT NULL, phone TEXT, model TEXT NOT NULL,
            started_at TEXT NOT NULL, consent_at TEXT NOT NULL, consent_offset INTEGER NOT NULL,
            ended_at TEXT, status TEXT NOT NULL, warning TEXT
        );
        CREATE TABLE IF NOT EXISTS fragments(
            seq INTEGER PRIMARY KEY AUTOINCREMENT, call_id TEXT NOT NULL REFERENCES calls(id) ON DELETE CASCADE,
            event_id TEXT NOT NULL, speaker TEXT NOT NULL, start_ms INTEGER NOT NULL,
            end_ms INTEGER NOT NULL, received_at TEXT NOT NULL, text TEXT NOT NULL,
            UNIQUE(call_id,event_id)
        );
        CREATE INDEX IF NOT EXISTS fragments_by_call ON fragments(call_id,seq);
        CREATE INDEX IF NOT EXISTS calls_by_date ON calls(started_at DESC,id);
        """)
        with self.db:
            columns={r['name'] for r in self.db.execute('PRAGMA table_info(calls)')}
            if 'consent_source' not in columns:
                self.db.execute("ALTER TABLE calls ADD COLUMN consent_source TEXT NOT NULL DEFAULT 'in_call'")
            if 'consent_reference' not in columns:
                self.db.execute('ALTER TABLE calls ADD COLUMN consent_reference TEXT')
            self.db.execute("UPDATE calls SET status='interrupted',ended_at=?,warning='Restart backendu: přepis může být neúplný.' WHERE ended_at IS NULL",(now(),))
        self.prune()
    def close(self):
        self.db.close()
    def begin(self,sid,mode,phone,model,started_at,offset,status,*,consent_source='in_call',consent_reference=None,attested_at=None):
        if consent_source not in ('in_call','prior_operator_attestation'): raise ValueError('Invalid consent source')
        if consent_source=='prior_operator_attestation' and (not consent_reference or not attested_at or offset!=0):
            raise ValueError('Prior consent attestation and reference required')
        with self.db:
            self.db.execute('INSERT INTO calls(id,mode,phone,model,started_at,consent_at,consent_offset,status,consent_source,consent_reference) VALUES(?,?,?,?,?,?,?,?,?,?)',
                            (sid,mode,phone,model,started_at,attested_at or now(),offset,status,consent_source,consent_reference))
    def add(self,sid,event):
        role=ROLES.get(event.get('type'))
        key=event.get('event_id'); text=event.get('delta')
        start=event.get('start_ms'); end=event.get('end_ms')
        if not role or not isinstance(key,str) or not key or not isinstance(text,str) or type(start) is not int or type(end) is not int or not 0<=start<=end<=2**53-1:
            return False
        with self.db:
            # Late-delivered pre-consent fragments are deliberately excluded.
            self.db.execute("""INSERT INTO fragments(call_id,event_id,speaker,start_ms,end_ms,received_at,text)
                SELECT id,?,?,?,?,?,? FROM calls WHERE id=? AND consent_offset<=?
                ON CONFLICT(call_id,event_id) DO NOTHING""",(key,role,start,end,now(),text,sid,start))
        return True
    def status(self,sid,status,warning=None):
        with self.db:
            self.db.execute('UPDATE calls SET status=?,ended_at=CASE WHEN ? THEN COALESCE(ended_at,?) ELSE ended_at END,warning=COALESCE(?,warning) WHERE id=?',
                (status,status in ('closed','failed','interrupted'),now(),warning,sid))
    def list(self,phone='',offset=0):
        digits=re.sub(r'[^0-9]','',phone)
        if digits.startswith('00420'): digits=digits[2:]
        if phone.strip() and not digits: return {'calls':[],'has_more':False}
        rows=self.db.execute("""SELECT c.*, (SELECT count(*) FROM fragments f WHERE f.call_id=c.id) AS fragment_count
            FROM calls c WHERE (?='' OR instr(c.phone,?)>0) ORDER BY started_at DESC,id DESC LIMIT 51 OFFSET ?""",
            (digits,digits,offset)).fetchall()
        return {'calls':[dict(r) for r in rows[:50]],'has_more':len(rows)>50}
    def detail(self,sid,after=0):
        call=self.db.execute('SELECT * FROM calls WHERE id=?',(sid,)).fetchone()
        if call is None: return None
        rows=self.db.execute('SELECT seq,event_id,speaker,start_ms,end_ms,received_at,text FROM fragments WHERE call_id=? AND seq>? ORDER BY seq LIMIT 501',(sid,after)).fetchall()
        return {'call':dict(call),'fragments':[dict(r) for r in rows[:500]],'has_more':len(rows)>500}
    def delete(self,sid,withdraw=False):
        with self.db:
            return self.db.execute('DELETE FROM calls WHERE id=? AND (? OR ended_at IS NOT NULL)',(sid,withdraw)).rowcount==1
    def prune(self):
        cutoff=(datetime.now(timezone.utc)-timedelta(days=self.days)).isoformat(timespec='milliseconds')
        with self.db:
            self.db.execute('DELETE FROM calls WHERE ended_at IS NOT NULL AND ended_at<?',(cutoff,))
