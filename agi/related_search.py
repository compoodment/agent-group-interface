"""Find local evidence through words and replies around the best matches."""

from collections import Counter, defaultdict
import math
import re


_WORDS = re.compile(r"\w+")
_SEEDS_PER_ROUTE = 10


def _terms(query):
    words = set(_WORDS.findall(query.casefold()))
    return {word for word in words if len(word) >= 5} or words


def _rank(documents, terms, distances):
    """Rank by BM25, breaking ties by proximity to a match and then by recency."""
    frequency = Counter(word for counts, _ in documents.values() for word in counts)
    length = max(1, sum(size for _, size in documents.values()) / max(1, len(documents)))
    weights = {word: math.log1p((len(documents) - frequency[word] + 0.5) / (frequency[word] + 0.5))
               for word in terms}

    def score(number):
        counts, size = documents[number]
        norm = 1.2 * (0.25 + 0.75 * size / length)
        relevance = sum(weights[word] * 2.2 * count / (count + norm) for word, count in counts.items())
        return relevance, -distances.get(number, 0), number

    return sorted(documents, key=score, reverse=True)


def find(records, query, anchor, limit, legacy_reply):
    terms = _terms(query)
    anchor = anchor.casefold()
    by_id = {row["id"]: row for row in records if row["kind"] == "msg"}
    documents = {}
    literal = []
    links = defaultdict(list)
    for number, row in by_id.items():
        if row["sender"] != "system":
            parent = row.get("reply_to") or legacy_reply(row["text"])
            if parent in by_id and parent < number:
                links[number].append(parent)
                links[parent].append(number)
        if row.get("removed"):
            continue
        text = row["text"].casefold()
        if anchor in text:
            literal.append(number)
        words = _WORDS.findall(text)
        documents[number] = Counter(word for word in words if word in terms), len(words)

    lexical = {number: doc for number, doc in documents.items() if doc[0]}
    seeds = set(literal[-_SEEDS_PER_ROUTE:]) | set(_rank(lexical, terms, {})[:_SEEDS_PER_ROUTE])
    distances = {number: 0 for number in seeds}
    frontier = seeds
    for distance in (1, 2):
        frontier = {near for number in frontier for near in links[number]} - distances.keys()
        distances.update(dict.fromkeys(frontier, distance))
    candidates = {number: documents[number] for number in distances if number in documents}
    return [by_id[number] for number in _rank(candidates, terms, distances)[:limit]]
