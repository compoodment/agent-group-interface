""
import re


_ASK = re.compile(
    r"\b(please|pls|plz|can you|could you|can u|i want|i'd like|i would like|we need|we should|should|make|do|"
    r"add|fix|find|check|build|audit|convo|research|remove|change|use|run|clean|improve|stop|keep)\b",
    re.IGNORECASE)



_NOT_IMPERATIVE = {
    "the", "a", "an", "i", "i'm", "im", "it", "its", "it's", "this", "that", "these", "those", "they", "there", "we",
    "you", "he", "she", "my", "our", "your", "is", "are", "was", "were", "why", "what", "how", "when", "where", "who",
    "which", "if", "but", "so", "because", "maybe", "perhaps", "just", "not", "no", "yes", "yeah", "ok", "okay",
    "huh", "lol", "idk", "yk", "or",
}
_LEAD = {"also", "and", "then", "please", "pls", "plz", "now", "oh"}
_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+|(?<=\?)")
_FILLER = re.compile(r"^\W*(idk|yk|you know|lol|lmao|anyway|uhm+|um+|ig)\W*$", re.IGNORECASE)

LONG = 400
CAP = 20


def candidates(text):
    ""
    if not isinstance(text, str) or len(text) < LONG:
        return []
    found = []
    for piece in _SPLIT.split(text):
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
