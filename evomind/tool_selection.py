import re
from unicodedata import normalize


ROUTE_TOOL_LIMIT = 20
QUICK_CHAIN_TOOL_LIMIT = 18
FULL_CHAIN_TOOL_LIMIT = 32
WORD = re.compile(r"[^\W_]+")


def _normalized(text):
    return normalize("NFKC", text).casefold().replace("ё", "е")


def _terms(text):
    return set(word for word in WORD.findall(text) if len(word) >= 3)


def _prefixes(words):
    return {word[:4] for word in words if len(word) >= 4}


def _overlap(words, prefixes, options):
    return 3 * len(words & options) + len(prefixes & _prefixes(options))


def select_tool_cards(cards, question, limit, *, context="", preferred=(), narrow_named=False):
    fits = len(cards) <= limit
    if fits and not narrow_named:
        return cards
    question = _normalized(question)
    phrase_tokens = WORD.findall(question)
    phrase = f" {' '.join(phrase_tokens)} "
    stem_phrase = f" {' '.join(word[:4] for word in phrase_tokens)} "
    words = _terms(question)
    prefixes = _prefixes(words)
    normalized_context = _normalized(context)
    previous = _terms(normalized_context)
    previous_prefixes = _prefixes(previous)
    preferred = tuple(dict.fromkeys(preferred))
    priority = {reference: len(preferred) - index for index, reference in enumerate(preferred)}

    def score(card):
        tool_id = _normalized(card["tool_id"])
        name = _normalized(card["name"])
        name_words = _terms(name)
        description = _terms(_normalized(card["description"]))
        name_tokens = WORD.findall(name)
        name_phrase = " ".join(name_tokens)
        stem_name = " ".join(word[:4] for word in name_tokens)
        mentions_id = bool(tool_id and re.search(rf"(?<!\w){re.escape(tool_id)}(?!\w)",
                                                question + " " + normalized_context))
        mentions_name = ((len(name_phrase) >= 3 and f" {name_phrase} " in phrase)
                         or (len(name_tokens) >= 2 and f" {stem_name} " in stem_phrase))
        relevance = 4 * _overlap(words, prefixes, name_words) + _overlap(words, prefixes, description)
        history = _overlap(previous, previous_prefixes, name_words | description)
        return priority.get((card["tool_id"], card["version"]), 0), mentions_id, mentions_name, relevance, history

    ranked = sorted(((card, score(card)) for card in cards), key=lambda row: row[1], reverse=True)
    if narrow_named:
        named = [card for card, (_, mentions_id, mentions_name, _, _) in ranked if mentions_id or mentions_name]
        if named:
            return named[:limit]
    if fits:
        return cards
    return [card for card, _ in ranked[:limit]]
