"""Recognize members asking for (or about starting) a training.

Tuned on 90 days of real alliance chat (December 2026). What counts is a
member who wants a training started, or asks how or where that is done.
Most other messages about trainings are members EXPLAINING it, so:

1. An explanation ("you can request…", "read the instructions") silences
   the whole message.
2. A *veto* phrase silences its sentence ("how long…", "is my training
   done"), except a literal "how do I send crew for training".
3. "training" (typos included), "class" or "course" needs a request, or a
   question about getting, starting or finding one, around it.
4. A course name alone ("SWAT") is usually a mission call, so it needs
   "start"/"open" or "can I get SWAT" with nothing after it.

When members use a sentence this misses (``!traininghelp scan`` lists
them), add it to ``tests/test_training_help.py`` and adjust here.
"""

from __future__ import annotations

import re

from ..mc.trainings_catalog import COURSE_ALIASES, DISCIPLINES, TRAINING_CODES

#: Longer messages are announcements or guides, not a question.
MAX_QUESTION_LENGTH = 400

#: How members shorten course names, on top of the catalog and its codes.
_SHORT_NAMES = (
    "k9", "haz mat", "sheriff", "sherrif", "warden", "game warden", "drone",
    "csi", "fbi", "bomb tech", "lifeguard", "life guard", "detective",
    "hotshot", "hot shot", "smoke jumper", "smokejumper", "riot", "wildland",
    "motorcycle", "sharp shooter", "sharpshooter", "swift water", "swiftwater",
    "mountain rescue", "mountain dog", "coastal air", "als", "arson",
    "tactical medic", "tac medic", "tactical rescue", "technical rescue",
    "traffic control", "police aviation", "heavy machinery", "hooklift",
    "usar", "tech rescue", "trench rescue",
    "truck license", "truck drivers", "airborne", "lead pilot", "supervisor",
)


def _clean(text: str) -> str:
    text = str(text or "").lower().replace("\u2019", "'")
    text = re.sub(r"```.*?```|`[^`]*`", " ", text, flags=re.DOTALL)
    text = re.sub(r"^>.*$", " ", text, flags=re.MULTILINE)  # Discord quotes
    text = re.sub(r"<[@#:a][^>]*>|https?://\S+", " ", text)  # mentions, links
    text = re.sub(r"(?<!\w)@\w+", " ", text)  # in-game mentions
    return re.sub(r"\bs\.w\.a\.t\.?", "swat", text)


def _words(text: str) -> str:
    text = text.replace("'", "")
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def _course_pattern() -> str:
    names = {_words(name.lower()) for name in _SHORT_NAMES}
    for courses in DISCIPLINES.values():
        names.update(_words(name.lower()) for name in courses)
    for aliases in COURSE_ALIASES.values():
        names.update(_words(alias.lower()) for alias in aliases)
    names.update(code.lower() for _, _, code in TRAINING_CODES)
    names |= {re.sub(r" (training|course|certificate)$", "", n) for n in names}
    ordered = sorted((n for n in names if n), key=len, reverse=True)
    return r"\b(?:" + "|".join(map(re.escape, ordered)) + r")\b"


_COURSE = re.compile(_course_pattern())
#: "training" and its usual typos (traning, trainning, trainig, traing).
_TRAINING = re.compile(r"\btr(?:ai|ia|a|i)n{1,2}(?:ing|in|ig|ign|ng|g)s?\b")
_CLASS = re.compile(r"\b(?:clas(?:s|ses|es)?|courses?)\b")
#: "of course", "first class", somebody's own or real-life class: not a
#: lesson to be started.
_NOT_A_CLASS = re.compile(
    r"\bof course\b|\b(?:first|second|world|my|to|in|at) class\b|"
    r"\bthe class (?:ends?|starts?|is)\b|"
    r"\bclass(?:es)?\b.*\bschool\b"
)

_START = (
    r"(?:start|open|run|host|launch|teach|begin|setup|set up|put on|put up|"
    r"kick off|fire up)"
)
_GET = (
    r"(?:get|request|ask for|apply for|sign up|enroll?|join|do|take|make|"
    r"create|find|schedule|book|order|add|have|use|access|put|send|sign|"
    r"sign ?up|assign|see)"
)
_MODAL = r"(?:can|could|cud|cld|would|will|may|might|should|shall)"
_SOMEONE = (
    r"(?:some ?one|some ?body|sum ?one|(?:some|sum|any) ?1|any ?one|any ?body|you|u|ya|we|i|they|"
    r"an? admin|admins?|staff|the bot|the alliance)"
)
_POLITE = re.compile(r"\b(?:please|pls|plz|plse|pleas)\b")

_HOW = re.compile(r"\b(?:how|where|who)\b")
_ACTION = re.compile(rf"\b(?:{_START}(?:ed|ing)?|{_GET})\b")
_ASK_SOMEONE = re.compile(
    rf"\b{_MODAL}\s+{_SOMEONE}\b(?:\s+\w+){{0,3}}?\s+(?:{_START}|{_GET})\b"
)
_ASK_START = re.compile(
    rf"\b{_MODAL}\s+{_SOMEONE}\b(?:\s+\w+){{0,3}}?\s+{_START}\b"
)
_HOW_START = re.compile(rf"\bhow\b(?:\s+\w+){{1,4}}?\s+{_START}\b")
_PLEASE_START = re.compile(
    rf"^(?:please|pls|plz)\s+{_START}\b|^{_START}\b.*\b(?:please|pls|plz)$"
)
#: "can I get SWAT", "how do I get hazmat please": nothing after the course.
_GET_COURSE = re.compile(
    rf"\b(?:{_MODAL}|how (?:do|to|can|would))\s+(?:(?:i|we)\s+)?"
    rf"(?:please\s+)?(?:get|request|have)\s+(?:an?\s+|some\s+|the\s+)?"
    rf"{_COURSE.pattern}"
    r"(?:\s+(?:please|pls|plz|thanks|thx|ty|started|opened|open|trained))*$"
)
_WANT = re.compile(
    r"\b(?:i|we)\s+(?:\w+\s+)?(?:need|want|require|wanna)\b|"
    r"\b(?:i|we)(?:d| would) (?:like|love)\b|"
    r"\bwould be (?:great|nice|awesome|appreciated|good|cool)\b|"
    r"\blooking (?:for|to)\b|\b(?:in need of|interested in|hoping (?:for|to))\b|"
    r"\bcould use\b|\bneeded$|"
    r"^(?:need|want|wanting|requesting|request|looking)\b"
)
_AVAILABLE = re.compile(
    r"\bwhere (?:are|is) the\b|\b(?:is|are) there\b|\b(?:any|what|which)\b.*\b(?:open|available|free)\b|"
    r"\b(?:do|does) (?:we|you|you guys|the alliance|anyone|someone) (?:have|offer|do)\b"
)
#: Asking about the procedure itself; only next to a training or class.
_PROCEDURE = re.compile(
    r"\bhow\b.*\bworks?\b|\b(?:what|whats)\b.*\b(?:procedure|process)\b|"
    rf"\bpossible to\b|\b(?:some ?one|some ?body|any ?one|any ?body|i|we) (?:am |are )?(?:able|allowed) to\b|"
    r"\bam i (?:able|allowed) to\b"
)
#: Asked in so many words; wins from a veto elsewhere in a run-on sentence.
_HOW_TO = re.compile(
    rf"\bhow (?:do|to|can|could|would|should) (?:(?:i|we|you|u|one) )?"
    rf"(?:\w+ ){{0,2}}?(?:{_START}|{_GET})\b(?:\s+\w+){{0,5}}?\s+"
    rf"(?:{_TRAINING.pattern}|{_CLASS.pattern})"
)
#: "How do I get USAR personnel": trained people of one course.
_GET_CREW = re.compile(
    rf"\bhow (?:do|can|to|could) (?:(?:i|we) )?get (?:\w+ ){{0,2}}?"
    rf"{_COURSE.pattern} (?:trained )?"
    r"(?:person+el+|crew|staff|people|officers?|members?)\b"
)
_NEED_TRAINED = re.compile(r"\b(?:i|we) need\b(?:\s+\w+){0,6}?\s+trained\b")
_HOW_TRAIN = re.compile(
    r"\bhow (?:do|can|could|would|should|to)\b(?:\s+\w+){0,3}?\s+"
    r"(?:train|get\s+(?:\w+\s+){0,3}?trained)\b|"
    r"\b(?:i|we|im) (?:\w+ )?(?:looking|need|want|like) to train\b|"
    r"\bway to (?:train|get\s+(?:\w+\s+){0,3}?trained)\b|"
    rf"\b{_MODAL}\s+(?:i|we)\s+(?:train|get\s+(?:\w+\s+){{0,3}}?trained)\b"
)
#: Next to "training": a question that is about getting to one.
_QUESTION = re.compile(
    rf"\b{_MODAL}\s+(?:{_SOMEONE}|there)\b|"
    r"\bis it (?:ok|okay|possible|allowed)\b|\bare trainings\b|\bnext\b|"
    r"\b(?:how|hows|where|wheres)\s+\w|"
    r"\bwho (?:can|could|do|does|is|opens|starts|runs)\b|"
    r"^(?:(?:hi|hey|hello|yo|ok|okay|so|and|also|guys|all|everyone)\s+)*"
    r"(?:any|any ?one|some ?one)\b"
)
#: "Swat training", "fire hazmat class" as the whole message.
_BARE = re.compile(
    r"^(?:(?:a|an|the|for|fire|police|ems|coastal|another|alliance|\d+x?|x\d+)\s+)*"
    rf"{_COURSE.pattern}\s+(?:{_TRAINING.pattern}|{_CLASS.pattern})$"
)

#: Somebody explaining or discussing trainings: the whole message is out.
_EXPLAINS = re.compile(
    r"(?<!how )(?<!where )(?<!if )(?<!do )(?<!can )(?<!could )(?<!would )"
    r"\b(?:you|u) (?:\w+ )?"
    r"(?:can|need|needs|should|could|have to|will|must|are|requested|request|"
    r"get|see|where|were|had)\b|"
    r"(?<!i )(?<!ive )\b(?:read|follow) the\b|"
    r"^(?:\w+ )?(?:when|if|once|for anyone|for the people) (?:you|u|that)\b|"
    r"\btell (?:them|him|her)\b|\b(?:its|it is) all explained\b|"
    r"\byou (?:guys )?(?:mean|think)\b"
)

#: About duration, cost, progress or somebody's own class: no answer.
_VETO = re.compile(
    r"\bhow (?:long|much|many|often)\b|\bwhy\b|\bwhat kind\b|"
    r"\bwithout (?:having |any )?trained\b|\bi can start\b|"
    r"\b(?:what|which) (?:\w+ )?(?:training|class|course)s?\b.*\b(?:need|require)|"
    r"\b(?:need|require)\w* (?:what|which)\b|"
    r"\bwhen (?:does|do|will|is|are|did) (?:my|our|your|this|the(?! next))\b|"
    r"\b(?:done|finish(?:ed|es)?|complete[ds]?|cancel(?:led|ed)?|"
    r"delete|remove|remind(?:er)?s?|check|look at|see|saw)\b|"
    r"\bjoin (?:my|our|this)\b|\bi (?:have |just |ve )*(?:started|opened)\b|"
    r"\b(?:any ?one|any ?body|who)(?: else)? (?:want|need|interested)|"
    r"\b(?:build|buy|construct|expand|upgrade)\b|"
    r"\b(?:dont|do not|didnt|no longer) (?:need|want)\b|"
    r"\b(?:was|were|has|have|is|are|did) (?:the|that|this|your|my|our) train|"
    r"(?<!do )(?<!can )(?<!could )\bi (?:have|had|got|did|passed) "
    r"(?:a |my |the )?(?:train|class)|"
    r"\b(?:are|is|am|was|were) (?:you|he|they|i|we|she) (?:still )?training\b|"
    r"\bno (?:\w+ )?(?:training|class)|"
    r"\b(?:is|are|still|currently) in training\b|"
    r"\btraining (?:center|centre|ground|fire|mission|exercise|accident)s?\b"
)
#: With only a course name ("SWAT"), these mean a live mission call.
_MISSION = re.compile(
    r"\b(?:missions?|events?|calls?|incidents?|units?|transports?|scene|"
    r"trucks?|vehicles?|cars?)\b"
)


#: "How do I get training done" is a request, not progress.
_GET_DONE = re.compile(r"\b(get\b(?:\s+\w+){0,3}?)\s+done\b")


def _sentence_asks(sentence: str, question: bool, mission_call: bool) -> bool:
    if _HOW_TO.search(sentence) or _GET_CREW.search(sentence):
        return True
    sentence = _GET_DONE.sub(r"\1", sentence)
    if not sentence or _VETO.search(sentence):
        return False
    if _HOW_TRAIN.search(sentence) or (
        _NEED_TRAINED.search(sentence)
        and not mission_call and not _MISSION.search(sentence)
    ):
        return True
    course = bool(_COURSE.search(sentence))
    lesson = bool(_CLASS.search(_NOT_A_CLASS.sub(" ", sentence)))
    training = bool(_TRAINING.search(sentence)) or (lesson and course)
    short_question = (
        question and len(sentence.split()) <= 5
        and not re.match(r"(?:what|which|when|did|do|does|is|are)\b", sentence)
    )
    if training and (
        short_question or _QUESTION.search(sentence) or _WANT.search(sentence)
        or _POLITE.search(sentence)
    ):
        return True
    if training or lesson:
        return bool(
            _ASK_SOMEONE.search(sentence)
            or _PLEASE_START.search(sentence)
            or _WANT.search(sentence)
            or _AVAILABLE.search(sentence)
            or _PROCEDURE.search(sentence)
            or re.search(rf"\bwill {_SOMEONE} {_START}\b", sentence)
            or (_HOW.search(sentence) and _ACTION.search(sentence))
        )
    if course and not mission_call and not _MISSION.search(sentence):
        return bool(
            _ASK_START.search(sentence)
            or _HOW_START.search(sentence)
            or _PLEASE_START.search(sentence)
            or _GET_COURSE.search(sentence)
        )
    return False


def asks_for_training(text: str, *, mission_call: bool = False) -> bool:
    """True when *text* asks for a training or how to get one. English only,
    like the alliance. *mission_call*: the message was shared from a mission,
    so a bare course name means units."""
    raw = str(text or "").strip()
    if not raw or len(raw) > MAX_QUESTION_LENGTH or raw[0] in "!/":
        return False
    cleaned = _clean(raw)
    if _EXPLAINS.search(_words(cleaned)):
        return False
    # "SWAT training" and nothing else; with a name it answers somebody.
    if "@" not in raw and _BARE.search(_words(cleaned)):
        return True
    for part in re.findall(r"[^.!?\n]+[.!?\n]*", cleaned):
        if _sentence_asks(_words(part), "?" in part, mission_call):
            return True
    return False


def mentions_training(text: str) -> bool:
    """Anything that names a training, class or course: the candidates an
    admin reviews with ``!traininghelp scan``."""
    words = _words(_clean(text))
    return bool(
        _TRAINING.search(words)
        or _CLASS.search(_NOT_A_CLASS.sub(" ", words))
        or re.search(r"\btrain(?:ed)?\b", words)
        or (_COURSE.search(words) and re.search(rf"\b(?:{_START}|get)\b", words))
    )
