"""Checkpoint embeddings in durable chunk metadata before populating ephemeral Chroma."""
import asyncio
import base64
import json
import struct
import uuid

from app.config import get_settings
from app.models.database import get_database
from app.services.gemini import embed

# Single embedding writer limits peak RAM and duplicate migration on the free worker.
index_lock = asyncio.Lock()


async def persist_chunks(db, document_id, chunks, base_metadata):
    rows = await db.fetch_all('SELECT id, chunk_index, chunk_text FROM document_chunks WHERE document_id = ?', (document_id,))
    existing = {row['chunk_index']: row for row in rows}
    for index, text in enumerate(chunks):
        if index in existing:
            if existing[index]['chunk_text'] != text:
                raise ValueError('Existing chunks differ from the recovered original.')
            continue
        await db.execute('INSERT INTO document_chunks (id, document_id, chunk_index, chunk_text, metadata) VALUES (?, ?, ?, ?, ?)',
                         (str(uuid.uuid4()), document_id, index, text, json.dumps(base_metadata)))


async def index_document(store, db, doc, count):
    async with index_lock:
        rows = await db.fetch_all('SELECT * FROM document_chunks WHERE document_id = ? ORDER BY chunk_index', (doc['id'],))
        if not rows or [r['chunk_index'] for r in rows] != list(range(count)):
            raise RuntimeError('Persistent chunks are incomplete. Restore this document from its original.')
        dimensions = get_settings().gemini_embedding_dimensions
        for offset in range(0, len(rows), 16):
            batch = rows[offset:offset+16]
            vectors = [None] * len(batch)
            missing = []
            metas = []
            for i, row in enumerate(batch):
                meta = row['metadata'] or {}
                if isinstance(meta, str):
                    meta = json.loads(meta)
                metas.append(meta)
                if meta.get('embedding_signature') == store.signature:
                    vectors[i] = list(struct.unpack(f'<{dimensions}f', base64.b64decode(meta['vector_f32'])))
                else:
                    missing.append(i)
            if missing:
                fresh = await embed([f"title: {doc['original_filename']} | text: {batch[i]['chunk_text']}" for i in missing])
                for i, vector in zip(missing, fresh):
                    vectors[i] = vector
                    packed = base64.b64encode(struct.pack(f'<{dimensions}f', *vector)).decode()
                    metadata = {**metas[i], 'embedding_signature': store.signature, 'vector_f32': packed}
                    await db.execute('UPDATE document_chunks SET metadata = ? WHERE id = ?', (json.dumps(metadata), batch[i]['id']))
            await asyncio.to_thread(store.collection.upsert,
                ids=[f"{doc['id']}_{r['chunk_index']}" for r in batch],
                documents=[r['chunk_text'] for r in batch], embeddings=vectors,
                metadatas=[{'document_id': doc['id'], 'user_id': doc['user_id'], 'chunk_index': r['chunk_index'],
                            'original_filename': doc['original_filename'],
                            **{k: m[k] for k in ('page_number', 'section') if m.get(k) is not None}}
                           for r, m in zip(batch, metas)])


async def ensure_index(store, user_id, requested):
    if not user_id:
        raise ValueError('Document owner required.')
    db = get_database()
    docs = await db.fetch_all('SELECT id, user_id, original_filename, chunk_count FROM documents WHERE user_id = ? AND status = ?',
                              (user_id, 'ready'))
    allowed = []
    for doc in docs:
        if requested and doc['id'] not in requested:
            continue
        indexed = await asyncio.to_thread(store.collection.get,
            where={'$and': [{'document_id': doc['id']}, {'user_id': user_id}]}, include=[])
        if not indexed['ids'] or len(indexed['ids']) != doc['chunk_count']:
            await index_document(store, db, doc, doc['chunk_count'])
        allowed.append(doc['id'])
    return allowed
