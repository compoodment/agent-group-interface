"""The separate asks in a long request, so a claim and its close can show each one (#18134, agi-drift 3.2).

On 6 Dec one ask in a long request was paraphrased away by the split post and only noticed later (#17923). This finds the sentences that ask for something, without judging them: the agent
still decides which are real, but each one is in front of it when it takes the request and again when it closes it.
"""
import re

from agi import addressing

# Words that start or carry an ask: imperatives and "i want" / "can you" forms.
_ASK = re.compile(
    r"\b(please|pls|plz|can you|could you|can u|i want|i'd like|i would like|we need|we should|should|make|do|"
    r"add|fix|find|check|build|audit|convo|research|remove|change|use|run|clean|improve|stop|keep)\b",
    re.IGNORECASE)
# A sentence that starts with one of these is a statement or a question, not an imperative; any other first word
# (after "also", "and", "then", "please") is taken as a verb, so an ask phrased with a verb the list above lacks
# ("hold a discussion about it") is still found.
_NOT_IMPERATIVE = {
    "the", "a", "an", "i", "i'm", "im", "it", "its", "it's", "this", "that", "these", "those", "they", "there", "we",
    "you", "he", "she", "my", "our", "your", "is", "are", "was", "were", "why", "what", "how", "when", "where", "who",
    "which", "if", "but", "so", "because", "maybe", "perhaps", "just", "not", "no", "yes", "yeah", "ok", "okay",
    "huh", "lol", "idk", "yk", "or",
}
_LEAD = {"also", "and", "then", "please", "pls", "plz", "now", "oh"}
_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+|(?<=\?)")
_FILLER = re.compile(r"^\W*(idk|yk|you know|lol|lmao|anyway|uhm+|um+|ig)\W*$", re.IGNORECASE)

LONG = 400        # characters: shorter requests are read whole anyway
CAP = 20          # at most this many candidates, so a chatty message can't flood the receipt


def candidates(text):
    """The sentences of `text` that look like asks, in order, trimmed; [] for a short message."""
    if not isinstance(text, str) or len(text) < LONG:
        return []
    found = []
    prose = "\n".join(addressing.prose_lines(text, keep_inline_code=True))
    for piece in _SPLIT.split(prose):
        sentence = " ".join(piece.split())
        if len(sentence) < 12 or _FILLER.match(sentence) or not (_ASK.search(sentence) or _imperative(sentence)):
            continue
        if sentence not in found:
            found.append(sentence)
        if len(found) == CAP:
            break
    return found


def _imperative(sentence):
    words = [word.strip(".,!?;:'\"()").lower() for word in sentence.split()]
    words = [word for word in words if word]
    while words and words[0] in _LEAD:
        words = words[1:]
    return bool(words) and words[0] not in _NOT_IMPERATIVE and not sentence.rstrip().endswith("?")
