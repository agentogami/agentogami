"""An embedding provider with just enough meaning for a retrieval test: a text is a vector of its hashed words.

The shared knowledge wiring (`tests/hosts/test_knowledge_production_wiring.py:Wire`) answers every embedding with one constant vector,
so every chunk ties and the search ranks them by id: fine for a test that has one page, useless for a library of three documents,
where the advisor's question must find its row. Here a text becomes a 1,536-dimension vector with one count per word (hashed), cosine
distance then ranks the chunks that share the most words with the question, as a real embedding would for a question quoted from the text.
"""
import hashlib
import json
import math
import re

import httpx
from test_knowledge_production_wiring import DIMENSIONS, Wire


def vector_of(text: str) -> list[float]:
    counts = [0.0] * DIMENSIONS
    for word in re.findall(r'\w+', text.lower()):
        counts[int.from_bytes(hashlib.sha256(word.encode()).digest()[:4], 'big') % DIMENSIONS] += 1.0
    norm = math.sqrt(sum(value * value for value in counts)) or 1.0
    return [value / norm for value in counts]


class BagOfWordsWire(Wire):
    async def handle_async_request(self, request):
        if not request.url.path.endswith('/embeddings'):
            return await self.model.handle_async_request(request)
        inputs = json.loads(request.content)['input']
        inputs = [inputs] if isinstance(inputs, str) else inputs
        self.embedded.append(inputs)
        return httpx.Response(200, json={'object': 'list', 'model': 'embed-test', 'data': [
            {'object': 'embedding', 'index': n, 'embedding': vector_of(text)} for n, text in enumerate(inputs)],
            'usage': {'prompt_tokens': 7, 'total_tokens': 7}})
