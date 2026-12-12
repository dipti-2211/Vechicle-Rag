"""Inventory or checkpoint ready, owned documents one at a time without altering ownership."""
import argparse
import asyncio
from app.config import get_settings
from app.models.supabase_database import SupabaseDatabase
from app.services.chunk_store import index_document
from app.services.supabase_client import get_supabase_client
from app.services.vector_store import get_vector_store


async def run(apply):
    db = SupabaseDatabase(get_supabase_client())
    docs = await db.fetch_all('SELECT id, user_id, original_filename, chunk_count FROM documents WHERE status = ?', ('ready',))
    print(f'Ready documents: {len(docs)}. Applying migration: {apply}')
    store = await asyncio.to_thread(get_vector_store) if apply else None
    issues = 0
    for doc in docs:
        rows = await db.fetch_all('SELECT chunk_index FROM document_chunks WHERE document_id = ? ORDER BY chunk_index', (doc['id'],))
        if not doc['user_id'] or not rows or [r['chunk_index'] for r in rows] != list(range(doc['chunk_count'])):
            print(f"Review {doc['id']}: missing owner or incomplete persistent chunks.")
            issues += 1
        elif apply:
            await index_document(store, db, doc, len(rows))
    if issues:
        raise SystemExit(f'{issues} document(s) require review.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    if not get_settings().supabase_configured:
        raise SystemExit('Supabase backend configuration is required.')
    asyncio.run(run(args.apply))
