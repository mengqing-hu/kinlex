"""Annotate example sentences word by word, for the meanings the website shows on hover.

spaCy splits each sentence, finds every word's dictionary form, and joins a separated verb prefix
to its verb ("hast ... vor" is vorhaben). A word whose vocabulary entry has a single meaning takes
that meaning; the language model is asked only for the rest, in batches of sentences: words whose
entry lists several meanings ("from, of") and words that are not in the vocabulary at all.

English is annotated first, while splitting the sentences. Another language reuses that split and
needs its word meanings and sentence translations first (the translate command).

The spaCy model and how reflexive verbs are listed come from the learning language's profile.
tokenize and request_glosses also annotate video captions, which are not example sentences.
"""

import json
import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING, NamedTuple

from config import Config, get_settings
from core.languages import LanguageProfile, language_profile
from core.lemma_variants import ACCENT_FREE, VARIANTS, strip_accents
from core.meaning_languages import language_name
from core.models import (
    ExampleToken,
    LexiconEntry,
    TokenGloss,
    TokenGlossReply,
    TokenToGloss,
    WordForm,
)
from core.pipeline import TaskResult, ValidationError, _generate_json, _run_many
from services import db, example_tokens
from services.clients import LLMProvider, create_llm, model_client
from utils.runtime import Cache, RunSummary, get_logger, read_prompt, setup_logging

if TYPE_CHECKING:
    from spacy.language import Language
    from spacy.tokens import Doc, Token

PROMPT = "token_glosses_v3"
# The same request that also asks for the dictionary form and kind of words without an entry.
FORMS_PROMPT = "token_glosses_v4"
SENTENCES_PER_CALL = 20
MAX_GLOSS_LENGTH = 60

_LEAD = re.compile(r"^(?:der|die|das|sich) (?=\S)")
# A meaning that lists alternatives ("from, of", "to drive; to travel") needs the sentence to pick.
# Chinese and Japanese meanings use full-width commas, semicolons and slashes and the
# enumeration comma (U+FF0C, U+FF1B, U+FF0F, U+3001).
_SEVERAL_MEANINGS = re.compile("[,;/\uff0c\uff1b\uff0f\u3001]")
# The vocabulary word classes each spaCy part of speech may belong to.
_CLASSES_BY_POS: dict[str, frozenset[str]] = {
    "NOUN": frozenset({"noun"}),
    "PROPN": frozenset({"noun"}),
    "VERB": frozenset({"verb"}),
    "AUX": frozenset({"verb"}),
    "ADJ": frozenset({"adjective"}),
    # Predicative adjectives are often tagged as adverbs ("Das ist schön").
    "ADV": frozenset({"adverb", "adjective", "particle"}),
    "ADP": frozenset({"preposition"}),
    "PRON": frozenset({"pronoun"}),
    # Quantifiers such as viel are adjectives in the vocabulary.
    "DET": frozenset({"article", "pronoun", "adjective"}),
    "CCONJ": frozenset({"conjunction"}),
    "SCONJ": frozenset({"conjunction"}),
    "NUM": frozenset({"numeral"}),
    "INTJ": frozenset({"interjection"}),
    "PART": frozenset({"particle", "adverb"}),
}


# spaCy's lemmatizer gets German modal verbs wrong ("muss" stays, "kannst" becomes "könnsten").
_MODAL_FORMS: dict[str, str] = {
    form: infinitive
    for infinitive, forms in {
        "können": "kann kannst könnt konnte konntest konnten "
        "konntet könnte könntest könnten könntet",
        "müssen": "muss musst müsst musste musstest mussten "
        "musstet müsste müsstest müssten müsstet",
        "dürfen": "darf darfst dürft durfte durftest durften "
        "durftet dürfte dürftest dürften dürftet",
        "sollen": "soll sollst sollt sollte solltest sollten solltet",
        "wollen": "will willst wollt wollte wolltest wollten wolltet",
        "mögen": "mag magst mögt mochte mochtest mochten mochtet",
        "möchten": "möchte möchtest möchtet",
    }.items()
    for form in forms.split()
}
_LEMMA_FIXES: dict[str, dict[str, str]] = {"de": _MODAL_FORMS}
# Object pronouns spaCy takes back to the subject pronoun (me as yo, se as él). The vocabulary lists
# them as words of their own, so they keep their spelling.
_OBJECT_PRONOUNS: dict[str, frozenset[str]] = {
    "es": frozenset({"me", "te", "se", "nos", "os", "lo", "la", "los", "las", "le", "les"}),
    "pt": frozenset({"me", "te", "se", "nos", "vos", "lhe", "lhes"}),
}
# A reflexive pronoun written onto the verb, matched without accents: an infinitive or gerund in
# Spanish (levantarme, poniéndose, ponérselo), any form after a hyphen in Portuguese (chama-se).
_ATTACHED_REFLEXIVE: dict[str, re.Pattern[str]] = {
    "es": re.compile(r"(?:r|ndo)(?:me|te|se|nos|os)(?:lo|la|los|las|le|les)?$"),
    "pt": re.compile(r"-(?:me|te|se|nos|vos)$"),
}
# The pronouns that make a verb reflexive: "se llama" is llamarse, "me chamo" is chamar-se.
_REFLEXIVE_PRONOUNS: dict[str, frozenset[str]] = {
    "es": frozenset({"me", "te", "se", "nos", "os"}),
    "pt": frozenset({"me", "te", "se", "nos", "vos"}),
}


def lexicon_key(word: str) -> str:
    """'das Guthaben' and 'sich freuen' are looked up as 'guthaben' and 'freuen'."""
    return _LEAD.sub("", word.strip()).lower()


class Lexicon:
    def __init__(self, entries: Iterable[LexiconEntry], profile: LanguageProfile) -> None:
        self.code = profile.code
        self.lemma_fixes = _LEMMA_FIXES.get(profile.code, {})
        self.object_pronouns = _OBJECT_PRONOUNS.get(profile.code, frozenset())
        self.reflexive_pronouns = _REFLEXIVE_PRONOUNS.get(profile.code, frozenset())
        # German capitalizes every noun, so a capital says nothing about a name there.
        self.capital_marks_name = profile.code != "de"
        self.reflexive_ending = profile.reflexive_ending
        self.variants = VARIANTS.get(profile.code)
        self.by_key: dict[str, list[LexiconEntry]] = defaultdict(list)
        self.by_id: dict[int, LexiconEntry] = {}
        for entry in entries:
            self.by_key[lexicon_key(entry.word)].append(entry)
            self.by_id[entry.id] = entry
        # Keys spelled without accents, for a word written without one; only a spelling that
        # stands for a single key is kept, so "si" never finds sí.
        self.accent_free: dict[str, str] | None = None
        if profile.code in ACCENT_FREE:
            spellings: dict[str, set[str]] = defaultdict(set)
            for key in self.by_key:
                spellings[strip_accents(key)].add(key)
            self.accent_free = {
                plain: next(iter(keys)) for plain, keys in spellings.items() if len(keys) == 1
            }

    def find(self, lemma: str, pos: str) -> list[LexiconEntry]:
        """Entries spelled like the lemma whose word class fits the part of speech.

        The class check keeps "seiner" (a determiner) away from the verb sein.
        """
        classes = _CLASSES_BY_POS.get(pos, frozenset())
        return [
            entry for entry in self.by_key.get(lemma.lower(), []) if entry.word_class in classes
        ]

    def lookup(self, lemma: str) -> list[LexiconEntry]:
        """Entries spelled like a dictionary form, whatever their class, also when the form is
        written without the entry's accents."""
        key = lexicon_key(lemma)
        if key not in self.by_key and self.accent_free is not None:
            key = self.accent_free.get(strip_accents(key), key)
        return list(self.by_key.get(key, []))

    def match(self, lemma: str, surface: str, pos: str) -> tuple[str, list[LexiconEntry], bool]:
        """The lemma to store, its entries, and whether the entry is certain enough to take its
        meaning without asking the model."""
        found = self._match(lemma, surface, pos)
        # A verb written together with its reflexive pronoun is the reflexive entry when the
        # vocabulary has one: levantarme is levantarse, chama-se is chamar-se.
        pattern = _ATTACHED_REFLEXIVE.get(self.code)
        if (
            pattern is not None
            and self.reflexive_ending
            and pos in {"VERB", "AUX"}
            and found[1]
            and pattern.search(strip_accents(surface.lower()))
        ):
            plain = _LEAD.sub("", found[1][0].word)
            reflexive = self.find(plain + self.reflexive_ending, pos)
            if reflexive:
                return reflexive[0].word, reflexive, found[2]
        return found

    def _match(self, lemma: str, surface: str, pos: str) -> tuple[str, list[LexiconEntry], bool]:
        lemma = self.lemma_fixes.get(surface.lower(), lemma)
        if pos == "PRON" and surface.lower() in self.object_pronouns:
            lemma = surface.lower()
        entries = self.find(lemma, pos)
        if entries:
            return lemma, entries, True
        # "me levanto" is the entry levantarse when the vocabulary has no plain levantar.
        if self.reflexive_ending and pos in {"VERB", "AUX"}:
            entries = self.find(lemma + self.reflexive_ending, pos)
            if entries:
                return entries[0].word, entries, True
        # spaCy's lemma is sometimes wrong where the word as written is an entry: Kuchen, not Kuche.
        entries = self.find(surface, pos)
        if entries:
            return _LEAD.sub("", entries[0].word), entries, True
        # spaCy and the vocabulary sometimes disagree on the class ("bitte", "klar"). A single
        # entry with that spelling is still the word, but the model picks its meaning. Never for
        # determiners, which share spellings with other words (seiner is not the verb sein).
        same_spelling = self.by_key.get(lemma.lower(), [])
        if pos != "DET" and len(same_spelling) == 1:
            return lemma, same_spelling, False
        # spaCy left the word inflected or half undone: malas as mala, where the entry is malo.
        guesses = list(dict.fromkeys(self.variants(lemma, surface, pos))) if self.variants else []
        for guess in guesses:
            entries = self.find(guess, pos)
            if entries:
                return _LEAD.sub("", entries[0].word), entries, True
        if pos != "DET":
            for guess in guesses:
                same_spelling = self.by_key.get(guess, [])
                if len(same_spelling) == 1:
                    return _LEAD.sub("", same_spelling[0].word), same_spelling, False
        # Written without its accent: video for vídeo.
        if self.accent_free is not None:
            for word in dict.fromkeys((lemma.lower(), surface.lower(), *guesses)):
                key = self.accent_free.get(strip_accents(word))
                if key is None:
                    continue
                entries = self.find(key, pos)
                if entries:
                    return _LEAD.sub("", entries[0].word), entries, True
                same_spelling = self.by_key[key]
                if pos != "DET" and len(same_spelling) == 1:
                    return _LEAD.sub("", same_spelling[0].word), same_spelling, False
        return lemma, [], False


class PlacedForm(NamedTuple):
    lemma: str
    word_id: int | None
    # Why the word has no entry and never will: a name, a sound, a foreign word or a number.
    filtered: str | None


def place_form(lexicon: Lexicon, form: WordForm) -> PlacedForm:
    """Where the dictionary form the model gave a word leads: its entry when the vocabulary has
    one, nothing for a word the vocabulary lacks, or the reason it is no vocabulary word."""
    if form.kind != "word":
        return PlacedForm(form.lemma, None, form.kind)
    entries = lexicon.lookup(form.lemma)
    if not entries:
        return PlacedForm(form.lemma, None, None)
    return PlacedForm(_LEAD.sub("", entries[0].word), entries[0].id, None)


def load_spacy(model: str) -> "Language":
    try:
        import spacy
    except ImportError as error:
        raise RuntimeError(
            'annotate needs spaCy and its language models: pip install -e ".[annotate]"'
        ) from error
    return spacy.load(model, disable=["ner"])


def parse(nlp: "Language", sentence: str) -> "Doc":
    """Parse a sentence as if its first word were lowercase, unless that word is a noun.

    A capitalized sentence-initial verb keeps its capital in the lemma or reads as a noun ("Hast
    du ..." as the noun Hast, "Kannst" as "Kannst"). Lowercasing one letter keeps every offset.
    """
    doc = nlp(sentence)
    first = next((token for token in doc if not token.is_punct), None)
    if first is None or not first.text[:1].isupper():
        return doc
    lowered = sentence[: first.idx] + sentence[first.idx].lower() + sentence[first.idx + 1 :]
    retry = nlp(lowered)
    # A noun or name stays as written unless the lowercase reading is a verb: Zug stays.
    if first.pos_ in {"NOUN", "PROPN"} and retry[first.i].pos_ not in {"VERB", "AUX"}:
        return doc
    return retry


# The person a reflexive pronoun stands for, to check it against its verb: "se lo di" is dar
# with the pronoun se for le, not darse, because di is first person.
_REFLEXIVE_PERSON = {
    "me": ("1", "Sing"),
    "te": ("2", "Sing"),
    "se": ("3", None),
    "nos": ("1", "Plur"),
    "os": ("2", "Plur"),
    "vos": ("2", "Plur"),
}


def _reflexive_verbs(
    doc: "Doc", lexicon: Lexicon
) -> dict[int, tuple[str, list[LexiconEntry], bool]]:
    """A verb and its reflexive pronoun, both taken as the reflexive entry when the vocabulary
    lists one and the pronoun stands for the verb's subject: "me levanto" is levantarse."""
    if not lexicon.reflexive_ending or not lexicon.reflexive_pronouns:
        return {}
    joined: dict[int, tuple[str, list[LexiconEntry], bool]] = {}
    for token in doc:
        pronoun = token.text.lower()
        verb = token.head
        if (
            token.pos_ != "PRON"
            or pronoun not in lexicon.reflexive_pronouns
            or verb.pos_ not in {"VERB", "AUX"}
            or verb.i == token.i
        ):
            continue
        person, number = _REFLEXIVE_PERSON[pronoun]
        # A participle or an infinitive takes its person from its auxiliary: "me he caído",
        # "me voy a levantar".
        finite = next(
            (word for word in (verb, *verb.children) if word.morph.get("Person", [])), verb
        )
        verb_person = finite.morph.get("Person", [])
        verb_number = finite.morph.get("Number", [])
        if verb_person and verb_person != [person]:
            continue
        if number and verb_number and verb_number != [number]:
            continue
        plain, _entries, _certain = lexicon.match(verb.lemma_, verb.text, verb.pos_)
        entries = lexicon.find(plain + lexicon.reflexive_ending, "VERB")
        if not entries:
            continue
        # An infinitive has no person to check the pronoun against, so the model picks.
        certain = bool(verb_person)
        joined[token.i] = joined[verb.i] = (entries[0].word, entries, certain)
    return joined


def _is_name(token: "Token", lexicon: Lexicon) -> bool:
    """A name written with a capital inside the sentence, in a language that writes its common
    nouns in lowercase."""
    return (
        lexicon.capital_marks_name
        and token.pos_ == "PROPN"
        and not token.is_sent_start
        and token.text[:1].isupper()
    )


def tokenize(nlp: "Language", lexicon: Lexicon, sentence: str) -> list[ExampleToken]:
    doc = parse(nlp, sentence)
    # A separated prefix and its verb both belong to the joined verb: "an" + "rufen" is anrufen.
    joined: dict[int, tuple[str, list[LexiconEntry], bool]] = {}
    for token in doc:
        if token.dep_ != "svp" or token.head.pos_ not in {"VERB", "AUX"}:
            continue
        lemma = token.lemma_.lower() + token.head.lemma_.lower()
        entries = lexicon.find(lemma, "VERB")
        if entries:
            joined[token.i] = joined[token.head.i] = (lemma, entries, True)
    joined.update(_reflexive_verbs(doc, lexicon))

    tokens: list[ExampleToken] = []
    for token in doc:
        if token.is_punct or token.is_space:
            continue
        if token.i in joined:
            lemma, entries, certain = joined[token.i]
        elif _is_name(token, lexicon):
            # Rosa in "se llama Rosa" is a name, not the flower; Brasil is still its own entry.
            entries = [entry for entry in lexicon.lookup(token.text) if entry.word[:1].isupper()]
            lemma, certain = token.text, bool(entries)
        else:
            lemma, entries, certain = lexicon.match(token.lemma_, token.text, token.pos_)
        entry = entries[0] if entries else None
        # Only a certain, unambiguous entry with one meaning settles it without the model.
        settled = (
            entry.gloss
            if entry is not None
            and certain
            and len(entries) == 1
            and entry.gloss
            and not _SEVERAL_MEANINGS.search(entry.gloss)
            else None
        )
        tokens.append(
            ExampleToken(
                position=len(tokens),
                start=token.idx,
                end=token.idx + len(token.text),
                # From the original sentence: the parse may have lowercased its first letter.
                surface=sentence[token.idx : token.idx + len(token.text)],
                lemma=lemma,
                word_id=entry.id if entry else None,
                lexicon_gloss=settled,
            )
        )
    return tokens


def _request(pending: Sequence[TokenToGloss], lexicon: Lexicon, *, forms: bool) -> str:
    sentences = []
    for example_id, rows in _by_example(pending).items():
        words = []
        for row in rows:
            word: dict[str, object] = {"i": row.position, "word": row.surface, "lemma": row.lemma}
            entry = lexicon.by_id.get(row.word_id) if row.word_id is not None else None
            if entry and entry.gloss:
                word["options"] = entry.gloss
            if forms and row.word_id is None:
                word["find_form"] = True
            words.append(word)
        sentences.append(
            {
                "id": example_id,
                "sentence": rows[0].sentence,
                "translation": rows[0].translation,
                "words": words,
            }
        )
    return json.dumps(sentences, ensure_ascii=False, indent=1)


def _by_example(rows: Iterable[TokenToGloss]) -> dict[int, list[TokenToGloss]]:
    grouped: dict[int, list[TokenToGloss]] = defaultdict(list)
    for row in rows:
        grouped[row.example_id].append(row)
    return grouped


def _validate_reply(
    reply: TokenGlossReply, pending: Sequence[TokenToGloss], *, forms: bool = False
) -> None:
    answered = {sentence.id: sentence for sentence in reply.sentences}
    for example_id, rows in _by_example(pending).items():
        sentence = answered.get(example_id)
        if sentence is None:
            raise ValidationError(f"no answer for example {example_id}")
        for row in rows:
            gloss = sentence.glosses.get(str(row.position), "").strip()
            if not gloss or len(gloss) > MAX_GLOSS_LENGTH or "\n" in gloss:
                raise ValidationError(f"bad meaning for {row.surface!r} in example {example_id}")
            if forms and row.word_id is None:
                form = sentence.forms.get(str(row.position))
                lemma = form.lemma.strip() if form else ""
                if not lemma or len(lemma) > MAX_GLOSS_LENGTH or "\n" in lemma:
                    raise ValidationError(f"no form for {row.surface!r} in example {example_id}")


def gloss_batches(rows: Sequence[TokenToGloss]) -> list[list[TokenToGloss]]:
    grouped = list(_by_example(rows).values())
    return [
        [row for sentence in grouped[start : start + SENTENCES_PER_CALL] for row in sentence]
        for start in range(0, len(grouped), SENTENCES_PER_CALL)
    ]


def _settled_gloss(row: TokenToGloss, lexicon: Lexicon) -> str | None:
    """The entry's meaning for a word already split, when the entry was certain to be the word
    and has a single meaning in this language."""
    entry = lexicon.by_id.get(row.word_id) if row.word_id is not None else None
    if entry is None or not row.entry_certain or not entry.gloss:
        return None
    return None if _SEVERAL_MEANINGS.search(entry.gloss) else entry.gloss


def request_glosses(
    llm: LLMProvider,
    batch: Sequence[TokenToGloss],
    lexicon: Lexicon,
    *,
    language: str,
    meaning_language: str,
    cache: Cache,
    config: Config,
    summary: RunSummary,
) -> tuple[dict[tuple[int, int], str], bool]:
    """Ask the model for the meanings of a batch of words, keyed by (sentence id, position)."""
    glosses, _forms, cached = request_glosses_and_forms(
        llm,
        batch,
        lexicon,
        language=language,
        meaning_language=meaning_language,
        cache=cache,
        config=config,
        summary=summary,
        forms=False,
    )
    return glosses, cached


def request_glosses_and_forms(
    llm: LLMProvider,
    batch: Sequence[TokenToGloss],
    lexicon: Lexicon,
    *,
    language: str,
    meaning_language: str,
    cache: Cache,
    config: Config,
    summary: RunSummary,
    forms: bool = True,
) -> tuple[dict[tuple[int, int], str], dict[tuple[int, int], WordForm], bool]:
    """The meanings of a batch of words and, with forms, the dictionary form and kind of each word
    without an entry, both keyed by (sentence id, position)."""
    source = language_name(language)
    reply, cached = _generate_json(
        llm=llm,
        cache=cache,
        word=f"sentences {batch[0].example_id}-{batch[-1].example_id}",
        model=config.providers.llm.model,
        prompt=read_prompt(FORMS_PROMPT if forms else PROMPT).substitute(
            source_language=source,
            language=language_name(meaning_language),
            sentences=_request(batch, lexicon, forms=forms),
        ),
        schema=TokenGlossReply,
        validate=lambda value: _validate_reply(value, batch, forms=forms),
        config=config,
        summary=summary,
        system=f"You are a careful {source} dictionary editor. Reply with JSON only.",
    )
    answered = {sentence.id: sentence for sentence in reply.sentences}
    glosses = {
        (row.example_id, row.position): answered[row.example_id].glosses[str(row.position)].strip()
        for row in batch
    }
    found = {
        (row.example_id, row.position): WordForm(lemma=form.lemma.strip(), kind=form.kind)
        for row in batch
        if forms
        and row.word_id is None
        and (form := answered[row.example_id].forms.get(str(row.position)))
    }
    return glosses, found, cached


def annotate_examples(
    config: Config,
    *,
    language: str,
    limit: int | None,
    force: bool,
    use_model: bool = True,
    meaning_language: str = "en",
) -> TaskResult:
    """Tokenize examples that have no tokens yet, then fill in the meanings still missing.

    Both steps are idempotent: a rerun tokenizes only new examples and asks the model only for
    words that still lack a meaning, so a failed batch is retried by running the command again.
    """
    language_name(meaning_language)
    setup_logging("annotate", language)
    summary = RunSummary("annotate", language)
    profile = language_profile(language)
    nlp = load_spacy(profile.spacy_model)
    with db.connect() as connection:
        lexicon = Lexicon(
            example_tokens.lexicon_entries(
                connection, language=language, meaning_language=meaning_language
            ),
            profile,
        )
        examples = example_tokens.examples_to_tokenize(
            connection, language=language, limit=limit, force=force
        )
        for example_id, sentence in examples:
            tokens = tokenize(nlp, lexicon, sentence)
            with connection.transaction():
                example_tokens.replace_tokens(connection, example_id, tokens)
                example_tokens.upsert_glosses(
                    connection,
                    [
                        TokenGloss(
                            example_id=example_id,
                            position=token.position,
                            meaning_language=meaning_language,
                            gloss=token.lexicon_gloss,
                            source="lexicon",
                        )
                        for token in tokens
                        if token.lexicon_gloss
                    ],
                )
        get_logger().info("tokenized %d examples", len(examples))
        missing = example_tokens.tokens_without_glosses(
            connection, language=language, meaning_language=meaning_language, limit=limit
        )
        # Words split in an earlier run take their entry's meaning in this language, as new ones
        # did above.
        settled = [
            TokenGloss(
                example_id=row.example_id,
                position=row.position,
                meaning_language=meaning_language,
                gloss=gloss,
                source="lexicon",
            )
            for row in missing
            if (gloss := _settled_gloss(row, lexicon))
        ]
        with connection.transaction():
            example_tokens.upsert_glosses(connection, settled)
        settled_keys = {(gloss.example_id, gloss.position) for gloss in settled}
        pending = [row for row in missing if (row.example_id, row.position) not in settled_keys]
        get_logger().info("took %d meanings from the vocabulary", len(settled))

    if not use_model or not pending:
        get_logger().info("%d words still need a meaning from the model", len(pending))
        summary.write()
        return TaskResult(processed=len(examples), failed=0)

    cache = Cache(language, "token_glosses")
    with model_client(get_settings()) as client:
        llm = create_llm(client, config)

        def gloss_batch(batch: list[TokenToGloss]) -> tuple[list[TokenGloss], bool]:
            answered, cached = request_glosses(
                llm,
                batch,
                lexicon,
                language=language,
                meaning_language=meaning_language,
                cache=cache,
                config=config,
                summary=summary,
            )
            glosses = [
                TokenGloss(
                    example_id=example_id,
                    position=position,
                    meaning_language=meaning_language,
                    gloss=gloss,
                    source="model",
                )
                for (example_id, position), gloss in answered.items()
            ]
            with db.connect() as connection, connection.transaction():
                example_tokens.upsert_glosses(connection, glosses)
            return glosses, cached

        batches = gloss_batches(pending)
        _results, failed = _run_many(
            batches,
            gloss_batch,
            lambda batch: f"examples {batch[0].example_id}-{batch[-1].example_id}",
            summary,
            config.llm_concurrency,
        )
    summary.write()
    return TaskResult(processed=len(examples) + len(batches) - failed, failed=failed)
