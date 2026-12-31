"""Client for a local llama.cpp embedding server."""

from dataclasses import dataclass
import json
from math import hypot, isfinite
from urllib.request import Request, urlopen


def unit(values):
    norm = hypot(*values)
    if not norm or not isfinite(norm):
        raise ValueError("Invalid embedding")
    return [value / norm for value in values]


@dataclass(frozen=True)
class LocalEmbedding:
    url: str = "http://127.0.0.1:8081/v1/embeddings"

    def __call__(self, text):
        request = Request(
            self.url, data=json.dumps({"input": text, "encoding_format": "float"}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urlopen(request, timeout=20) as response:
            values = json.load(response)["data"][0]["embedding"]
        return unit(values)
