"""HW4 A3: at most agent.search_parallel searches run inside the shared retriever at once (a
threading.BoundedSemaphore around get_retriever().search in agent.search_tool.search_docs): the local Qdrant
and the one cross-encoder per process may not be thread-safe, and the tool executor has more threads."""
import threading
import time

import agent.search_tool as st
from agent.llm import agent_config


class CountingRetriever:
    def __init__(self, hold_s=0.15):
        self.hold_s, self.inside, self.max_inside, self.calls = hold_s, 0, 0, 0
        self.lock = threading.Lock()

    def search(self, query, mode, filters=None, k=5, timings=None):
        with self.lock:
            self.inside += 1
            self.calls += 1
            self.max_inside = max(self.max_inside, self.inside)
        time.sleep(self.hold_s)
        with self.lock:
            self.inside -= 1
        return [{"doc_id": "D", "chunk_id": "D#0", "ticker": "NVDA", "kind": "annual", "period": "2025-01-26",
                 "title": "t", "section": "s", "url": "https://example.com", "text": query}]


def test_search_parallel_capped(monkeypatch):
    assert agent_config()["search_parallel"] == 2
    fake = CountingRetriever()
    monkeypatch.setattr(st, "_retriever", fake)             # get_retriever() returns it, nothing is built
    errors, n = [], 5

    def one(i):
        try:
            st.search_docs(st.SearchArgs(query_en=f"nvidia revenue {i}"))
        except Exception as e:                              # noqa: BLE001 - reported below
            errors.append(e)
    threads = [threading.Thread(target=one, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert errors == [] and fake.calls == n
    assert fake.max_inside <= 2, f"{fake.max_inside} searches ran inside the retriever at once"
