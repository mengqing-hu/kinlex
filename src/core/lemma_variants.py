"""Dictionary forms to try when spaCy's lemma is not a vocabulary entry.

spaCy often leaves an inflected word as it is or gets its dictionary form half right: Spanish
"malas" becomes "mala", "buena" becomes "buen", "dame" stays "dame". The vocabulary lists one form
per word (malo, bueno, dar), so the lexicon tries these guesses in order and keeps the first that
is an entry. A guess is only ever used when the vocabulary has it, so a wrong guess costs nothing.

Each language has its own rules; a language without any gets no guesses. Portuguese "fizemos"
becomes fazer, "do" becomes de, and "chama-se" becomes chamar-se.
"""

import re
import unicodedata
from collections.abc import Callable, Iterator

# Pronouns a Spanish infinitive, gerund or command can carry at its end: hacerlo, dímelo.
_ES_ENCLITICS = re.compile(r"(?:(?:me|te|se|nos|os|lo|la|los|las|le|les){1,2})$")
# Short forms before a noun: un buen día, el primer año.
_ES_APOCOPES = {
    "buen": "bueno",
    "mal": "malo",
    "gran": "grande",
    "primer": "primero",
    "tercer": "tercero",
    "algún": "alguno",
    "ningún": "ninguno",
    "cualquier": "cualquiera",
    "san": "santo",
}
# A preposition joined with the article el.
_ES_CONTRACTIONS = {"al": "a", "del": "de"}
# Commands that are not the infinitive's stem: di (decir), haz (hacer).
_ES_IRREGULAR_COMMANDS = {
    "di": "decir",
    "haz": "hacer",
    "pon": "poner",
    "ven": "venir",
    "ten": "tener",
    "sal": "salir",
    "ve": "ir",
    "sé": "ser",
}
# Forms spaCy's lemmatizer leaves as they are in some sentences.
_ES_VERB_FORMS = {
    form: infinitive
    for infinitive, forms in {
        "ir": "voy vas va vamos vais van vaya vayas vayamos vayáis vayan",
        "estar": "esté estés estemos estéis estén estoy estás está están",
        "ser": "sea seas seamos seáis sean eres",
        "haber": "haya hayas hayamos hayáis hayan",
        "dar": "dé des demos deis den",
    }.items()
    for form in forms.split()
}
_VERB_POS = frozenset({"VERB", "AUX"})


def strip_accents(word: str) -> str:
    """'vídeo' as 'video', keeping ñ, which is a letter of its own."""
    decomposed = unicodedata.normalize("NFD", word.replace("ñ", "\0").replace("Ñ", "\1"))
    plain = "".join(char for char in decomposed if unicodedata.category(char) != "Mn")
    return unicodedata.normalize("NFC", plain).replace("\0", "ñ").replace("\1", "Ñ")


def _spanish_singulars(word: str) -> Iterator[str]:
    if word.endswith("ces"):
        yield word[:-3] + "z"
    if word.endswith("es"):
        yield word[:-2]
    if word.endswith("s"):
        yield word[:-1]


def _spanish_masculines(word: str) -> Iterator[str]:
    if word.endswith("ora"):
        yield word[:-1]
    if word.endswith("a"):
        yield word[:-1] + "o"


def _spanish_infinitives(stem: str) -> Iterator[str]:
    """The infinitives a command or a verb with its pronouns removed may come from."""
    stem = strip_accents(stem)
    if stem in _ES_IRREGULAR_COMMANDS:
        yield _ES_IRREGULAR_COMMANDS[stem]
    if stem.endswith(("ar", "er", "ir")):
        yield stem
    if stem.endswith("ando"):
        yield stem[:-4] + "ar"
    if stem.endswith("iendo"):
        yield stem[:-5] + "er"
        yield stem[:-5] + "ir"
    if stem.endswith("a"):
        yield stem + "r"
    if stem.endswith("e"):
        yield stem + "r"
        yield stem[:-1] + "ir"
    # The first person of the present, which spaCy sometimes leaves: levanto.
    if stem.endswith("o") and len(stem) > 3:
        yield stem[:-1] + "ar"
        yield stem[:-1] + "er"
        yield stem[:-1] + "ir"
    # A one-syllable command such as da or ve with nothing after it.
    if len(stem) <= 3:
        yield stem + "r"


def spanish_variants(lemma: str, surface: str, pos: str) -> Iterator[str]:
    # A name is not inflected: Suiza is the country, not the adjective suizo.
    if pos == "PROPN":
        return
    lemma = lemma.lower()
    surface = surface.lower()
    words = dict.fromkeys((lemma, surface))
    # A verb only becomes another verb: "me duela" is doler, not the noun duelo.
    if pos in _VERB_POS:
        # spaCy writes a verb and its pronoun as two words: "hacer él" for hacerlo.
        if " " in lemma:
            yield lemma.split(" ", 1)[0]
        for word in words:
            if word in _ES_VERB_FORMS:
                yield _ES_VERB_FORMS[word]
        stem = _ES_ENCLITICS.sub("", surface)
        if stem and stem != surface:
            yield from _spanish_infinitives(stem)
        yield from _spanish_infinitives(surface)
        return
    for word in words:
        if word in _ES_VERB_FORMS:
            yield _ES_VERB_FORMS[word]
        if word in _ES_APOCOPES:
            yield _ES_APOCOPES[word]
        if word in _ES_CONTRACTIONS:
            yield _ES_CONTRACTIONS[word]
        # Short words such as "es" or "na" are not plurals or feminines of anything.
        if len(word) < 4:
            continue
        for singular in (word, *_spanish_singulars(word)):
            yield singular
            yield from _spanish_masculines(singular)


# Pronouns a Portuguese verb carries after a hyphen: chama-se, levantar-me, dá-lhe.
_PT_ENCLITIC = re.compile(r"-(?:me|te|se|nos|vos|lhe|lhes|o|a|os|as|lo|la|los|las|no|na|nas)$")
_PT_REFLEXIVE_CLITICS = frozenset({"me", "te", "se", "nos", "vos"})
# A preposition joined with an article or a demonstrative: do is de + o, num is em + um.
_PT_CONTRACTIONS = {
    **dict.fromkeys(("do", "da", "dos", "das", "dum", "duma", "duns", "dumas"), "de"),
    **dict.fromkeys(("no", "na", "nos", "nas", "num", "numa", "nuns", "numas"), "em"),
    **dict.fromkeys(("ao", "aos", "à", "às"), "a"),
    **dict.fromkeys(("pelo", "pela", "pelos", "pelas"), "por"),
}
# Forms spaCy's lemmatizer leaves as they are in some sentences.
_PT_VERB_FORMS = {
    form: infinitive
    for infinitive, forms in {
        "ir": "vou vais vai vamos vão fui foste foi fomos foram ia íamos iam",
        "ser": "sou és é somos são era eras éramos eram fui foi fomos foram seja sejam",
        "estar": "estou estás está estamos estão estive esteve estivemos estiveram esteja",
        "ter": "tenho tens tem temos têm tive teve tivemos tiveram tinha tinham tenha",
        "fazer": "faço faz fazemos fazem fiz fez fizemos fizeram faça faria",
        "dizer": "digo diz dizemos dizem disse dissemos disseram diga",
        "poder": "posso pode podemos podem pude pôde pudemos puderam possa",
        "querer": "quero quer queremos querem quis quisemos quiseram queira",
        "saber": "sei sabe sabemos sabem soube soubemos souberam saiba",
        "ver": "vejo vê vemos veem vi viu vimos viram veja",
        "dar": "dou dá damos dão dei deu demos deram dê",
        "vir": "venho vem vimos vêm vim veio vieram venha",
        "pôr": "ponho põe pomos põem pus pôs pusemos puseram ponha",
        "haver": "há houve haja havia",
        "trazer": "trago traz trouxe trouxemos trouxeram traga",
    }.items()
    for form in forms.split()
}


def _portuguese_infinitives(stem: str) -> Iterator[str]:
    """The infinitives a conjugated form may come from; the lexicon keeps only real entries."""
    if stem in _PT_VERB_FORMS:
        yield _PT_VERB_FORMS[stem]
    if stem.endswith(("ar", "er", "ir", "or")):
        yield stem
    # Past tense first person, where the stem's last consonant changes: fiquei, cheguei, comecei.
    for ending, infinitive in (("quei", "car"), ("guei", "gar"), ("cei", "çar")):
        if stem.endswith(ending):
            yield stem[: -len(ending)] + infinitive
    for ending, infinitives in (
        ("aram", ("ar",)),
        ("eram", ("er",)),
        ("iram", ("ir",)),
        ("amos", ("ar",)),
        ("emos", ("er",)),
        ("imos", ("ir",)),
        ("ando", ("ar",)),
        ("endo", ("er",)),
        ("indo", ("ir",)),
        ("ado", ("ar",)),
        ("ido", ("er", "ir")),
        ("ou", ("ar",)),
        ("eu", ("er",)),
        ("iu", ("ir",)),
        ("ei", ("ar",)),
        ("am", ("ar",)),
        ("em", ("er", "ir")),
        ("as", ("ar",)),
        ("es", ("er", "ir")),
        ("a", ("ar",)),
        ("e", ("er", "ir")),
        ("o", ("ar", "er", "ir")),
        ("i", ("er", "ir")),
    ):
        if stem.endswith(ending) and len(stem) > len(ending) + 1:
            for infinitive in infinitives:
                yield stem[: -len(ending)] + infinitive


def _portuguese_singulars(word: str) -> Iterator[str]:
    for ending in ("ões", "ães", "ãos"):
        if word.endswith(ending):
            yield word[:-3] + "ão"
    if word.endswith("is"):
        yield word[:-2] + "l"
    if word.endswith("ns"):
        yield word[:-2] + "m"
    if word.endswith("es"):
        yield word[:-2]
    if word.endswith("s"):
        yield word[:-1]


def portuguese_variants(lemma: str, surface: str, pos: str) -> Iterator[str]:
    # A name is not inflected.
    if pos == "PROPN":
        return
    lemma = lemma.lower()
    surface = surface.lower()
    # spaCy writes a contraction as its parts: "de o" for do, "em um" for num.
    if " " in lemma:
        yield lemma.split(" ", 1)[0]
    words = dict.fromkeys((lemma, surface))
    for word in words:
        if word in _PT_CONTRACTIONS:
            yield _PT_CONTRACTIONS[word]
    # spaCy keeps a verb and the pronoun after its hyphen as one word: chama-se, levantar-me.
    clitic = _PT_ENCLITIC.search(surface)
    if clitic:
        stem = surface[: clitic.start()]
        reflexive = clitic.group()[1:] in _PT_REFLEXIVE_CLITICS
        for infinitive in dict.fromkeys(_portuguese_infinitives(stem)):
            if reflexive:
                yield infinitive + "-se"
            yield infinitive
        return
    if pos in _VERB_POS:
        for word in words:
            yield from _portuguese_infinitives(word)
        return
    for word in words:
        if word in _PT_VERB_FORMS:
            yield _PT_VERB_FORMS[word]
        # Short words such as "os" or "da" are not plurals or feminines of anything.
        if len(word) < 4:
            continue
        for singular in (word, *_portuguese_singulars(word)):
            yield singular
            if singular.endswith("a"):
                yield singular[:-1] + "o"


VARIANTS: dict[str, Callable[[str, str, str], Iterator[str]]] = {
    "es": spanish_variants,
    "pt": portuguese_variants,
}
# Languages whose vocabulary may be looked up without accents when nothing else matches: the
# captions write "video" where the vocabulary has "vídeo".
ACCENT_FREE = frozenset({"es"})
