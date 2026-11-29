import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock
from aiohttp.test_utils import TestClient,TestServer
from transcripts import Archive
from server import Call,create_app
from quiz import Quiz

def delta(role='input',key='e1',start=101):
    return {'type':f'session.{role}_transcript.delta','event_id':key,'delta':'Sample text','start_ms':start,'end_ms':start+10}

class ArchiveTests(unittest.TestCase):
    def test_persistence_dedup_and_consent_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=str(Path(tmp)/'transcripts.sqlite3')
            a=Archive(path)
            a.begin('live_1','sip','+420602000000','model','2026-11-29T12:00:00+00:00',100,'connected')
            a.add('live_1',delta(start=99))
            a.add('live_1',delta())
            a.add('live_1',delta())
            a.add('live_1',delta('output','e2'))
            a.close()
            a=Archive(path)
            self.assertEqual(len(a.list('00420 602')['calls']),1)
            d=a.detail('live_1')
            self.assertEqual(d['call']['status'],'interrupted')
            self.assertEqual([x['speaker'] for x in d['fragments']],['user','assistant'])
            self.assertTrue(a.delete('live_1'))
            self.assertIsNone(a.detail('live_1'))
            a.close()
    def test_retention(self):
        a=Archive(':memory:',1)
        a.begin('old','webrtc',None,'model','2000-01-01',0,'connected')
        with a.db:a.db.execute("UPDATE calls SET ended_at='2000-01-02T00:00:00+00:00'")
        a.prune();self.assertIsNone(a.detail('old'));a.close()

class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_consent_capture_and_withdrawal(self):
        cfg=dict(openai_api_key='dummy',operator_token='x'*32,public_origin='https://example.org',model='gpt-live-1.1',voice='marin',max_call_seconds=300)
        auth={'Authorization':'Bearer '+'x'*32}
        app=create_app(cfg)
        async with TestClient(TestServer(app)) as client:
            c=Call('live_test','webrtc',app,Quiz(archive=True))
            c.confirmed=AsyncMock(return_value={'end_ms':100})
            await c.handle(delta(key='before',start=1))
            self.assertIsNone(app['archive'].detail(c.sid))
            c.delegations['d1']=(c.quiz.decision_name,100,True)
            await c.decide('d1',{'answers':[{'type':'choice','name':c.quiz.decision_name,'choice':'yes','confidence':.99}]})
            self.assertTrue(c.recorded)
            await c.handle(delta())
            await c.handle(delta('output','e2'))
            self.assertEqual((await client.get('/history')).status,401)
            self.assertEqual((await client.get('/history/live_test')).status,401)
            r=await client.get('/history/live_test',headers=auth)
            self.assertEqual(len((await r.json())['fragments']),2)
            c.delegations['d2']=(c.quiz.decision_name,200,True)
            await c.decide('d2',{'answers':[{'type':'choice','name':c.quiz.decision_name,'choice':'withdraw_archive','confidence':.99}]})
            self.assertFalse(c.recorded)
            self.assertIsNone(app['archive'].detail(c.sid))
