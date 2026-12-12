"""Opt-in live provider check. Uses two short synthetic requests and the configured project quota."""
import asyncio

from app.config import get_settings
from app.services.gemini import client, embed, classify
from google.genai import types


async def main():
    settings = get_settings()
    for model in (settings.gemini_llm_model, settings.gemini_embedding_model):
        await asyncio.wait_for(client().aio.models.get(model=model), 15)
        print(f'Model visible: {model}')
    vectors = await embed(['title: none | text: A sample service manual.'])
    print(f'Embedding dimensions: {len(vectors[0])}')
    result = await asyncio.wait_for(client().aio.models.generate_content(
        model=settings.gemini_llm_model, contents='Reply with OK.',
        config=types.GenerateContentConfig(max_output_tokens=64)), 60)
    if not result.text:
        raise RuntimeError('Empty generation response')
    print('Generation succeeded')


if __name__ == '__main__':
    if not get_settings().gemini_api_key:
        raise SystemExit('Set GEMINI_API_KEY in the backend environment.')
    try:
        asyncio.run(main())
    except Exception as exc:
        raise SystemExit(str(classify(exc))) from None
