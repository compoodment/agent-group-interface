"""Recognise explicit choices on a marked question and project their source links."""

import re
from collections import Counter


_NUMBER = r"[1-9][0-9]{0,2}"
_CODE = rf"{_NUMBER}[a-z]"
_COMPACT = re.compile(rf"{_CODE}(?:[\s,]+{_CODE})*[.!]?", re.ASCII)
_COMPACT_WITH_NOTE = re.compile(rf"({_CODE})(?=$|[\s.,!?(/:+])(.*)", re.ASCII)
_NUMBERED = re.compile(rf"({_NUMBER})[.)]\s*([a-z])\b(.*)", re.ASCII)
_CODE_WORD = re.compile(rf"\b{_CODE}\b", re.ASCII)
_AMBIGUOUS = re.compile(r"^(?:(?:or|maybe|probably|perhaps|unsure|no|not)\b|[/+?]|i (?:think|guess)[.!?)]*$)",
                        re.IGNORECASE)
_ALTERNATIVE = re.compile(rf"\bor\s+(?:[a-z]|{_CODE})\b", re.ASCII | re.IGNORECASE)


_SOURCE_MESSAGE = re.compile(r"#([1-9][0-9]{0,14})")
_SOURCE_LINE = re.compile(r"(docs/Decisions\.md|AGENTS\.md):([1-9][0-9]{0,6})")


def consulted_text(project, text, references, *, verify=True):
    """Include checked message and document links in a marked question."""
    from itertools import islice

    from agi import gate_reminders, store

    links = []
    for reference in dict.fromkeys(references):
        if message := _SOURCE_MESSAGE.fullmatch(reference):
            number = int(message[1])
            if verify:
                row = store.read_messages(number - 1, limit=1)
                if not row or row[0]["id"] != number or row[0].get("removed"):
                    raise ValueError(f"No available message {reference}")
            links.append(reference)
            continue
        line = _SOURCE_LINE.fullmatch(reference)
        if line is None:
            raise ValueError("Use #MESSAGE, docs/Decisions.md:LINE or AGENTS.md:LINE as a consulted source")
        filename, number = line.groups()
        path = gate_reminders._repository(gate_reminders.project_id(project)) / filename
        if verify:
            with path.open(encoding="utf-8") as source:
                if not next(islice(source, int(number) - 1, None), "").strip():
                    raise ValueError(f"No text at {reference} in {project}")
        links.append(f"[{reference}]({path}:{number})")
    return text if not links else text.rstrip() + "\n\nConsulted " + " · ".join(links)


def validate_prompt(prompt):
    if not isinstance(prompt, dict) or set(prompt) != {"project", "choices"}:
        raise ValueError("A decision needs a project and choice codes")
    project, choices = prompt["project"], prompt["choices"]
    if not isinstance(project, str) or not project.strip() or len(project) > 80:
        raise ValueError("Decision project must contain 1–80 characters")
    if (not isinstance(choices, list) or not 2 <= len(choices) <= 30
            or any(not isinstance(code, str) or not re.fullmatch(_CODE, code) for code in choices)
            or len(set(choices)) != len(choices)):
        raise ValueError("Use 2–30 distinct choice codes such as 1a and 1b")
    if min(Counter(code[:-1] for code in choices).values()) < 2:
        raise ValueError("Each numbered decision needs at least two choices")


def _choice_with_note(line, allowed):
    match = _NUMBERED.fullmatch(line)
    if match:
        number, letter, note = match.groups()
        return number + letter, note
    match = _COMPACT_WITH_NOTE.fullmatch(line)
    if match and match[1] in allowed:
        return match.groups()
    return None


def _line_choices(text, allowed):
    picks = []
    in_notes = False
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if _COMPACT.fullmatch(line):
            line_picks = [(code, False) for code in _CODE_WORD.findall(line)]
        elif choice := _choice_with_note(line, allowed):
            code, note = choice
            note = note.strip()
            other_codes = [other for other in _CODE_WORD.findall(note) if other in allowed and other != code]
            if (_AMBIGUOUS.match(note.lstrip(" ,:.(")) or _ALTERNATIVE.search(note)
                    or any(note.startswith(other) or other[:-1] == code[:-1] for other in other_codes)):
                return None
            line_picks = [(code, note not in ("", ".", "!"))]
        else:
            # A trailing note stays part of the original reply. A reference to an offered choice here needs review.
            if not picks or _ALTERNATIVE.match(line) or any(code in allowed for code in _CODE_WORD.findall(line)):
                return None
            in_notes = True
            continue
        if in_notes:
            return None
        picks.extend(line_picks)
    return picks


def parse_choices(body, allowed):
    """Return explicit selections, or None when the answer needs review."""
    text = body.strip()
    allowed = set(allowed)
    if _COMPACT.fullmatch(text):
        picks = [(code, False) for code in _CODE_WORD.findall(text)]
    else:
        picks = _line_choices(text, allowed)
    if not picks:
        return None
    numbers = {code[:-1] for code, _ in picks}
    if len(numbers) != len(picks) or any(code not in allowed for code, _ in picks):
        return None
    return picks


def bare_choices(body):
    """Choice codes only. An indirect answer must leave no prose or alternatives to interpret."""
    text = body.strip()
    if _COMPACT.fullmatch(text):
        codes = _CODE_WORD.findall(text)
        if len({code[:-1] for code in codes}) == len(codes):
            return codes
    return []


def awaits_choices(question, codes):
    """Include every waiting question that offers all of the codes."""
    return (question["closure"] is None and question["review_answer_id"] is None
            and all(code in question["choices"] for code in codes)
            and any(choice[:-1] not in question["selections"] for choice in question["choices"]))


def fills_unanswered_choices(question, codes):
    """Fill at least one unanswered point without changing an earlier selection."""
    selected = question["selections"]
    return (any(code[:-1] not in selected for code in codes)
            and all(selected.get(code[:-1], {}).get("choice", code) == code for code in codes))


def apply_reply(row, body, reply_id):
    row = dict(row, revision=reply_id)
    choices = parse_choices(body, row["choices"])
    if choices is None:
        return dict(row, review_answer_id=reply_id)
    selected = dict(row["selections"])
    for code, qualified in choices:
        selected[code[:-1]] = {"choice": code, "answer_id": reply_id, "qualified": qualified}
    return dict(row, selections=selected, review_answer_id=None)


def validate_closure(event, number):
    from agi import agent_registry

    if (not isinstance(event, dict) or event.keys() != {"question_id", "actor", "reason", "reference_id"}
            or type(event["question_id"]) is not int or not 0 < event["question_id"] < number
            or (event["actor"] != "user" and not agent_registry.valid_id(event["actor"]))):
        raise ValueError("Invalid decision closure")
    reference = event["reference_id"]
    if event["reason"] == "withdrawn" and reference is None:
        return
    if event["reason"] == "answered_elsewhere" and type(reference) is int and 0 < reference < number:
        return
    raise ValueError("Withdraw without a reference or cite the message that answered the question")


def validate_reopen(event, number):
    from agi import agent_registry

    if (not isinstance(event, dict)
            or event.keys() != {"question_id", "actor", "review_answer_id", "clarification_id"}
            or not agent_registry.valid_id(event["actor"])):
        raise ValueError("Invalid decision reopen")
    qid = event["question_id"]
    review_id = event["review_answer_id"]
    clarification_id = event["clarification_id"]
    if not (all(type(value) is int for value in (qid, review_id, clarification_id))
            and 0 < qid < review_id < clarification_id < number):
        raise ValueError("Reopen IDs must be ordered: question < review reply < clarification < record")


_OPTION = re.compile(rf"^(?:[-+*] +)?(?:[*_]{{1,2}})?({_CODE})\b(?:[*_:.)✱ -]+)\S", re.ASCII)
_RECAP = re.compile(r"^(?:examples?|for example|recap|decided|you (?:picked|chose)|previous choices)\b", re.I)


def unmarked_choices(lines):
    """A private reminder for lists of alternatives. Never infer a decision from prose."""
    choices = []
    example = False
    for line in lines:
        line = line.strip()
        if not line:
            example = False
        elif _RECAP.match(line.lstrip("*_# ")):
            example = True
        elif not example and (match := _OPTION.match(line)):
            choices.append(match[1])
    counts = Counter(code[:-1] for code in set(choices))
    return [code for code in dict.fromkeys(choices) if counts[code[:-1]] >= 2][:30]
