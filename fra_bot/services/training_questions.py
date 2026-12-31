"""Recognize members asking for (or about starting) a training.

Broad on purpose: any question or request that mentions a training counts,
unless it is clearly about something else (duration, cost, progress,
somebody's own class, a mission call). Rules, per sentence:

1. A *veto* phrase always wins ("how long…", "is my training done").
2. The word "training" (typos included), or a course name with "class" or
   "course", needs only a question or a request around it.
3. "class"/"course" alone also means school or ship class, so it needs a
   phrase about getting or starting one.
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
    r"create|find|schedule|book|order|add|have|use|access|put)"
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
    r"\blooking (?:for|to)\b|\b(?:in need of|interested in|hoping (?:for|to))\b|"
    r"\bcould use\b|\bneeded$|"
    r"^(?:need|want|wanting|requesting|request|looking)\b"
)
_AVAILABLE = re.compile(
    r"\bwhere (?:are|is) the\b|\b(?:is|are) there (?:any|an?)\b|\bany\b.*\b(?:open|available|free)\b|"
    r"\b(?:do|does) (?:we|you|the alliance|anyone|someone) (?:have|offer|do)\b"
)
#: Asking about the procedure itself; only next to a training or class.
_PROCEDURE = re.compile(
    r"\bhow (?:do|does)\b.*\bworks?\b|\b(?:what|whats)\b.*\b(?:procedure|process)\b|"
    r"\b(?:possible|able|allowed) to\b"
)
_NEED_TRAINED = re.compile(r"\b(?:i|we) need\b(?:\s+\w+){0,6}?\s+trained\b")
_HOW_TRAIN = re.compile(
    r"\bhow (?:do|can|could|would|should|to)\b(?:\s+\w+){0,3}?\s+"
    r"(?:train|get\s+(?:\w+\s+){0,3}?trained)\b|"
    r"\b(?:looking|need|want|like) to train\b|"
    rf"\b{_MODAL}\s+(?:i|we)\s+(?:train|get\s+(?:\w+\s+){{0,3}}?trained)\b"
)
#: A question without a question mark.
_QUESTION = re.compile(
    rf"\b(?:{_MODAL}|do|does|is|are|did)\s+(?:{_SOMEONE}|there|any)\b|"
    r"\bis it (?:ok|okay|possible|allowed)\b|\bare trainings\b|"
    r"^(?:(?:hi|hey|hello|yo|ok|okay|so|and|also|guys|all|everyone|"
    r"sorry|quick question|question)\s+)*"
    r"(?:how|hows|where|wheres|who|what|whats|which|when|whens|any|any ?one)\b"
)

#: About duration, cost, progress or somebody's own class: no answer.
_VETO = re.compile(
    r"\bhow (?:long|much|many|often)\b|\bwhy\b|"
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
    sentence = _GET_DONE.sub(r"\1", sentence)
    if not sentence or _VETO.search(sentence):
        return False
    if _HOW_TRAIN.search(sentence) or _NEED_TRAINED.search(sentence):
        return True
    course = bool(_COURSE.search(sentence))
    lesson = bool(_CLASS.search(_NOT_A_CLASS.sub(" ", sentence)))
    training = bool(_TRAINING.search(sentence)) or (lesson and course)
    question = question or bool(_QUESTION.search(sentence))
    if training and (
        question or _WANT.search(sentence) or _POLITE.search(sentence)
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
    for part in re.findall(r"[^.!?\n]+[.!?\n]*", _clean(raw)):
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
