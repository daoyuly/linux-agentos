"""Resource layer: the context the runtime can read.

Kernel resources come through the COM2 channel. Retrieval is a small
character-bigram index over skills and notes. There is no separate
vector database; the bigrams are the vectors.
"""


def _grams(text):
    compact = "".join(str(text).lower().split())
    if len(compact) < 2:
        return {compact} if compact else set()
    return {compact[i : i + 2] for i in range(len(compact) - 1)}


def retrieve(query, docs, limit=3):
    """Return the closest docs. Each doc has title and text."""
    query_grams = _grams(query)
    scored = []
    for doc in docs:
        doc_grams = _grams(doc.get("text", ""))
        if not query_grams or not doc_grams:
            score = 0.0
        else:
            score = len(query_grams & doc_grams) / float(len(query_grams | doc_grams))
        if score > 0:
            scored.append((score, doc))
    scored.sort(key=lambda item: (-item[0], item[1].get("title", "")))
    return [doc for _score, doc in scored[:limit]]


class KernelResources:
    """Process, memory, files, audit and events owned by the guest kernel."""

    def __init__(self, channel):
        self.channel = channel

    def processes(self):
        import json
        return json.dumps(self.channel.stat(), ensure_ascii=False)

    def memory(self):
        return "\n".join(self.channel.ended("MEM"))

    def list_files(self, path):
        return "\n".join(self.channel.ended("LS " + path))

    def read_file(self, path):
        return "\n".join(self.channel.ended("READ " + path))

    def audit(self):
        return "\n".join(self.channel.ended("AUDIT"))

    def events(self, since=0):
        return "\n".join(self.channel.ended("EVENTS %s" % int(since)))
