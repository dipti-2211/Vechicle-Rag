"""
Vehicle Intelligence Assistant — RAG Service

Orchestrates the full Retrieval-Augmented Generation pipeline:
1. Retrieve top-K relevant chunks from ChromaDB (VectorStore)
2. Build a grounded prompt from retrieved context
3. Call Gemini (model configured via GEMINI_LLM_MODEL in .env) for answer generation
4. Return the answer with source citations for the frontend

This service is called by the POST /api/chat/ask endpoint.
"""


import asyncio
import json
import logging
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple

from time import monotonic
from contextlib import aclosing
from app.services.gemini import client, classify, UpstreamError, start_generation
from google.genai import types
from app.config import get_settings
from app.models.schemas import SourceCitation
from app.prompts.templates import VEHICLE_ASSISTANT_SYSTEM_PROMPT, build_rag_prompt
from app.services.vector_store import get_vector_store

logger = logging.getLogger(__name__)


class RagService:
    """
    Orchestrates retrieval + generation for the Vehicle Intelligence Assistant.

    Lifecycle: Create once per request (lightweight — VectorStore is the
    expensive object and should be reused at the app level if needed).
    """

    def __init__(self) -> None:
        self.settings = get_settings()

    async def _retrieve(self, question, document_ids, user_id):
        start = monotonic()
        store = await asyncio.to_thread(get_vector_store)
        chunks = await store.search(question, self.settings.top_k_results, document_ids, user_id)
        logger.info('retrieval_complete', extra={'extra_data': {'duration_ms': round((monotonic()-start)*1000), 'chunks': len(chunks)}})
        return chunks

    # ── Main pipeline ─────────────────────────────────────────────────

    async def answer(
        self,
        question: str,
        conversation_history: Optional[List[Dict[str, str]]] = None,
        document_ids: Optional[List[str]] = None,
        user_id: Optional[str] = None,
    ) -> Tuple[str, List[SourceCitation]]:
        """
        Run the full RAG pipeline for a single question.

        Args:
            question: The user's natural language question.
            conversation_history: Optional prior messages for context
                                  [{role: "user"|"assistant", content: "..."}]
            document_ids: Optional list of document IDs to scope the search.
                          If None, searches across all documents for this user.
            user_id: The authenticated user's UUID — used to scope ChromaDB retrieval.

        Returns:
            (answer_text, source_citations) tuple.
        """
        chunks = await self._retrieve(question, document_ids, user_id)

        # ── Step 2: Build sources for citation ───────────────────────
        sources = self._build_citations(chunks)

        # ── Step 3: Build prompt ─────────────────────────────────────
        rag_prompt = build_rag_prompt(question, chunks)

        # ── Step 4: Call Gemini ──────────────────────────────────────
        answer_text = await self._call_gemini(rag_prompt, conversation_history)

        logger.info(
            "RAG pipeline complete. Answer length: %d chars, Sources: %d",
            len(answer_text),
            len(sources),
        )
        return answer_text, sources

    async def answer_stream(
        self,
        question: str,
        conversation_history: Optional[List[Dict[str, str]]] = None,
        document_ids: Optional[List[str]] = None,
        user_id: Optional[str] = None,
    ) -> AsyncGenerator[str, None]:
        """
        Streaming version of answer() — yields Server-Sent Event strings.

        Each yielded string is a complete SSE line:
          data: {"token": "..."}

        The final event carries the full metadata:
          data: {"done": true, "sources": [...], "full_answer": "..."}

        Args:
            question: The user's natural language question.
            conversation_history: Optional prior turns for multi-turn context.
            document_ids: Optional list of document IDs to scope the search.
            user_id: The authenticated user's UUID — used to scope ChromaDB retrieval.

        Yields:
            SSE-formatted strings (each ending with double newline).
        """
        # ── Step 1: Retrieve ──────────────────────────────────────────────────
        chunks = await self._retrieve(question, document_ids, user_id)
        sources = self._build_citations(chunks)

        # ── Step 2: Build prompt ──────────────────────────────────────
        rag_prompt = build_rag_prompt(question, chunks)

        # ── Step 3: Stream from Gemini ──────────────────────────────
        full_answer_parts: List[str] = []
        async for token in self._call_gemini_stream(rag_prompt, conversation_history):
            full_answer_parts.append(token)
            yield f"data: {json.dumps({'token': token})}\n\n"

        full_answer = "".join(full_answer_parts).strip()

        # ── Final event with metadata ─────────────────────────────────
        sources_data = [
            {
                "document_name": s.document_name,
                "page_number": s.page_number,
                "section": s.section,
                "relevance_score": s.relevance_score,
            }
            for s in sources
        ]
        yield f"data: {json.dumps({'done': True, 'sources': sources_data, 'full_answer': full_answer})}\n\n"
        logger.info("Streaming RAG complete. Length: %d, Sources: %d", len(full_answer), len(sources))

    # ── Private helpers ───────────────────────────────────────────────

    def _build_citations(self, chunks: List[Dict[str, Any]]) -> List[SourceCitation]:
        """
        Convert raw vector search results into SourceCitation objects.
        Deduplicates citations by document name.
        """
        seen_docs: set[str] = set()
        citations: List[SourceCitation] = []

        for chunk in chunks:
            meta = chunk.get("metadata", {})
            doc_name = meta.get("original_filename", meta.get("filename", "Unknown Document"))
            relevance_score = round(1.0 - chunk.get("distance", 0.5), 3)

            if doc_name not in seen_docs:
                seen_docs.add(doc_name)
                citations.append(
                    SourceCitation(
                        document_name=doc_name,
                        page_number=meta.get("page_number"),
                        section=meta.get("section"),
                        relevance_score=relevance_score,
                    )
                )

        return citations

    def _build_gemini_contents(
        self,
        prompt: str,
        conversation_history: Optional[List[Dict[str, str]]] = None,
    ) -> List[Any]:
        """Build the Gemini contents list, including prior conversation history."""
        contents: List[Any] = []
        if conversation_history:
            for turn in conversation_history[-10:]:
                role = "user" if turn["role"] == "user" else "model"
                contents.append(
                    types.Content(
                        role=role,
                        parts=[types.Part(text=turn["content"])],
                    )
                )
        contents.append(
            types.Content(
                role="user",
                parts=[types.Part(text=prompt)],
            )
        )
        return contents

    def _generation_args(self, prompt, history):
        return dict(model=self.settings.gemini_llm_model, contents=self._build_gemini_contents(prompt, history),
                    config=types.GenerateContentConfig(system_instruction=VEHICLE_ASSISTANT_SYSTEM_PROMPT,
                                                       temperature=0.2, max_output_tokens=2048))

    async def _call_gemini(self, prompt, history):
        start = monotonic()
        try:
            response = await asyncio.wait_for(start_generation(lambda: client().aio.models.generate_content(**self._generation_args(prompt, history))), 90)
            if not response.text:
                raise UpstreamError('Gemini returned an empty answer.', 502)
            return response.text.strip()
        except UpstreamError:
            raise
        except Exception as exc:
            raise classify(exc) from None
        finally:
            logger.info('generation_end', extra={'extra_data': {'duration_ms': round((monotonic()-start)*1000)}})

    async def _call_gemini_stream(self, prompt, history):
        start = monotonic()
        first = True
        try:
            async with asyncio.timeout(90):
                stream = await asyncio.wait_for(start_generation(lambda: client().aio.models.generate_content_stream(**self._generation_args(prompt, history))), 20)
                async with aclosing(stream):
                    while True:
                        try:
                            chunk = await asyncio.wait_for(anext(stream), 35)
                        except StopAsyncIteration:
                            break
                        except TimeoutError:
                            raise UpstreamError('Gemini stream inactivity timeout.', 504) from None
                        if chunk.text:
                            if first:
                                logger.info('first_token', extra={'extra_data': {'duration_ms': round((monotonic()-start)*1000)}})
                                first = False
                            yield chunk.text
                if first:
                    raise UpstreamError('Gemini returned an empty answer.', 502)
        except (asyncio.CancelledError, GeneratorExit):
            logger.info('stream_cancelled')
            raise
        except UpstreamError:
            raise
        except Exception as exc:
            raise classify(exc) from None
        finally:
            logger.info('stream_end', extra={'extra_data': {'duration_ms': round((monotonic()-start)*1000)}})
