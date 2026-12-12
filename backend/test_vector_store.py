"""Offline integration regression through FastAPI, the pinned SDK, SQLite and Chroma."""
import asyncio
import json
import os
import tempfile
import time
import unittest
import uuid
from unittest.mock import patch

import httpx
import jwt
from google import genai
from google.genai import types

from app.config import get_settings
from app.main import create_app
from app.services import gemini, vector_store


class ReliabilityTest(unittest.IsolatedAsyncioTestCase):
    async def test_chat_and_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            env = dict(APP_ENV='development', ALLOW_LOCAL_SQLITE='true', DEBUG='false',
                       DATABASE_PATH=directory+'/test.sqlite', UPLOAD_DIR=directory+'/uploads',
                       CHROMA_PERSIST_DIR=directory+'/first', GEMINI_API_KEY='test',
                       SUPABASE_SERVICE_ROLE_KEY='', SUPABASE_URL='https://auth.invalid',
                       SUPABASE_JWT_SECRET='synthetic-local-test-key-only-12345678')
            with patch.dict(os.environ, env):
                get_settings.cache_clear()
                vector_store._instance.cache_clear()
                await self.exercise(directory)
                get_settings.cache_clear()
                vector_store._instance.cache_clear()

    async def exercise(self, directory):
        counts = {'document': 0, 'generation': 0}
        def provider(request):
            body = json.loads(request.content)
            if 'batchEmbedContents' in request.url.path:
                vectors = []
                for item in body['requests']:
                    self.assertEqual(item['outputDimensionality'], 3072)
                    text = item['content']['parts'][0]['text']
                    counts['document'] += text.startswith('title:')
                    vectors.append({'values': [1., 0.] + [0.]*3070})
                return httpx.Response(200, json={'embeddings': vectors})
            self.assertIn('gemini-3.1-flash-lite', request.url.path)
            counts['generation'] += 1
            reply = {'candidates': [{'content': {'role': 'model', 'parts': [{'text': 'See manual.'}]}}]}
            if 'streamGenerateContent' in request.url.path:
                return httpx.Response(200, text='data: '+json.dumps(reply)+'\n\n',
                                      headers={'content-type': 'text/event-stream'})
            return httpx.Response(200, json=reply)

        sdk = genai.Client(api_key='test', http_options=types.HttpOptions(
            async_client_args={'transport': httpx.MockTransport(provider)}))
        settings = get_settings()
        def token():
            return {'Authorization': 'Bearer '+jwt.encode(
                dict(sub=str(uuid.uuid4()), exp=int(time.time())+300, aud='authenticated',
                     iss=settings.supabase_url+'/auth/v1', is_anonymous=True),
                settings.supabase_jwt_secret, algorithm='HS256')}
        owner, other = token(), token()
        app = create_app()
        with patch.object(gemini, 'client', return_value=sdk), patch('app.services.rag_service.client', return_value=sdk):
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                self.assertEqual((await api.get('/ping')).json()['status'], 'alive')
                self.assertEqual((await api.get('/health')).json()['status'], 'healthy')
                self.assertEqual((await api.get('/api/chat/conversations/x/export')).status_code, 401)
                doc = await api.post('/api/documents', headers=owner,
                                     files={'file': ('service.txt', b'Change the filter at service.', 'text/plain')})
                self.assertEqual(doc.status_code, 201, doc.text)
                doc_id = doc.json()['id']
                self.assertEqual((await api.get('/api/documents/'+doc_id, headers=owner)).json()['status'], 'ready')
                self.assertEqual((await api.get('/api/documents/'+doc_id, headers=other)).status_code, 404)
                payload = dict(question='When is service?', request_id=str(uuid.uuid4()))
                responses = await asyncio.gather(*[api.post('/api/chat/ask', headers=owner, json=payload) for _ in range(2)])
                self.assertEqual(sorted(r.status_code for r in responses), [200, 409], [r.text for r in responses])
                answer = next(r.json() for r in responses if r.status_code == 200)
                self.assertEqual(answer['sources'][0]['document_name'], 'service.txt')
                cid = answer['conversation_id']
                url = '/api/chat/conversations/'+cid
                self.assertEqual((await api.get(url+'/export', headers=other)).status_code, 404)
                self.assertEqual((await api.patch('/api/chat/messages/'+answer['message_id']+'/rating',
                                                  headers=other, json={'rating':1})).status_code, 404)
                self.assertEqual(len((await api.get(url+'/messages', headers=owner)).json()['messages']), 2)
            before = counts['document']
            self.assertGreater(before, 0)
            settings.chroma_persist_dir = directory+'/second'
            vector_store._instance.cache_clear()
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                stream = await api.post('/api/chat/stream', headers=owner, json={'question':'When?', 'conversation_id':cid})
                events = [json.loads(s[6:]) for s in stream.text.splitlines() if s.startswith('data: ')]
                self.assertTrue(events[-1].get('saved'), events)
                self.assertEqual(events[-2]['sources'][0]['document_name'], 'service.txt')
                self.assertEqual(counts['document'], before)
                self.assertEqual(len((await api.get(url+'/messages', headers=owner)).json()['messages']), 4)
                foreign = await api.post('/api/chat/ask', headers=other, json={'question':'When?', 'document_ids':[doc_id]})
                self.assertEqual(foreign.json()['sources'], [])
                with patch.object(settings, 'gemini_api_key', ''):
                    self.assertEqual((await api.get('/health')).status_code, 503)

    async def test_retry_and_stream_cancellation(self):
        from unittest.mock import AsyncMock
        from types import SimpleNamespace
        from app.services.rag_service import RagService
        failure = RuntimeError('Rate limited')
        failure.code = 429
        op = AsyncMock(side_effect=[failure, 'ok'])
        with patch('app.services.gemini.asyncio.sleep', new_callable=AsyncMock) as backoff:
            self.assertEqual(await gemini.start_generation(op), 'ok')
            backoff.assert_awaited_once()
        closed = asyncio.Event()
        async def tokens():
            try:
                yield SimpleNamespace(text='first')
                await asyncio.Event().wait()
            finally:
                closed.set()
        models = SimpleNamespace(generate_content_stream=AsyncMock(return_value=tokens()))
        fake = SimpleNamespace(aio=SimpleNamespace(models=models))
        with patch('app.services.rag_service.client', return_value=fake):
            stream = RagService()._call_gemini_stream('test', [])
            self.assertEqual(await anext(stream), 'first')
            pending = asyncio.create_task(anext(stream))
            await asyncio.sleep(0)
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending
            self.assertTrue(closed.is_set())

    async def test_production_connection_states(self):
        from contextlib import asynccontextmanager
        ready = asyncio.Event()
        @asynccontextmanager
        async def delayed(app):
            await ready.wait()
            yield
        with patch.dict(os.environ, dict(APP_ENV='production', SUPABASE_URL='https://auth.invalid',
                                         SUPABASE_SERVICE_ROLE_KEY='fixture', GEMINI_API_KEY='fixture')):
            get_settings.cache_clear()
            app = create_app()
            with patch('app.main.ready_backend', delayed):
                async with app.router.lifespan_context(app), httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    self.assertEqual((await api.get('/ping')).status_code, 200)
                    self.assertEqual((await api.get('/health')).status_code, 503)
                    self.assertEqual((await api.get('/api/documents')).status_code, 503)
                    ready.set()
                    await asyncio.sleep(0)
                    self.assertEqual((await api.get('/api/documents')).status_code, 401)
            get_settings.cache_clear()

    async def test_legacy_migration_resumes_after_interruption(self):
        from app.models.database import Database
        from app.services.chunk_store import persist_chunks, index_document
        from unittest.mock import AsyncMock, MagicMock
        doc = {'id': 'legacy', 'user_id': 'owner', 'original_filename': 'manual.txt'}
        with tempfile.TemporaryDirectory() as directory:
            db = Database(directory+'/test.db')
            await db.connect()
            try:
                await db.execute(
                    "INSERT INTO documents (id, user_id, filename, original_filename, file_type, file_size) VALUES (?, ?, ?, ?, ?, ?)",
                    ('legacy', 'owner', 'legacy.txt', 'manual.txt', 'txt', 100))
                await persist_chunks(db, 'legacy', ['part '+str(i) for i in range(17)], {'section': 'maintenance'})
                store = MagicMock()
                store.signature = 'gemini-embedding-2-3072-qa1'
                vector = [0.]*3072
                with patch('app.services.chunk_store.embed', AsyncMock(side_effect=[[vector]*16, RuntimeError('interrupted')])):
                    with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                        await index_document(store, db, doc, 17)
                with patch('app.services.chunk_store.embed', AsyncMock(return_value=[vector])) as resumed:
                    await index_document(store, db, doc, 17)
                    self.assertEqual(len(resumed.await_args.args[0]), 1)
                rows = await db.fetch_all("SELECT metadata FROM document_chunks")
                self.assertTrue(all(json.loads(r['metadata'])['section']=='maintenance' for r in rows))
                self.assertEqual(len(rows), 17)
            finally:
                await db.disconnect()

    async def test_production_requires_supabase(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, dict(
            APP_ENV='production', ALLOW_LOCAL_SQLITE='true', UPLOAD_DIR=directory,
            SUPABASE_URL='', SUPABASE_SERVICE_ROLE_KEY='')):
            get_settings.cache_clear()
            app = create_app()
            with self.assertRaisesRegex(RuntimeError, 'Supabase is required'):
                async with app.router.lifespan_context(app):
                    pass
            get_settings.cache_clear()

if __name__ == '__main__':
    unittest.main()
