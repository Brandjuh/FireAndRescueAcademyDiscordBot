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
4. The board's request form ("training request: [HAZ]") counts, in any
   order, with a code or a name.
5. A course name alone ("SWAT") is usually a mission call, so it needs
   "start"/"open" or "can I get SWAT" with nothing after it.

When members use a sentence this misses (``!traininghelp scan`` lists
them), add it to ``tests/test_training_help.py`` and adjust here.
"""

from __future__ import annotations

import difflib
import re

from ..mc.trainings_catalog import COURSE_ALIASES, DISCIPLINES, TRAINING_CODES

#: Longer messages are announcements or guides, not a question.
MAX_QUESTION_LENGTH = 400

#: How members write the courses, on top of the catalog names, their
#: aliases and board codes. Plurals, missing spaces and typos of longer
#: words are handled by :class:`CourseNames`.
COURSE_NICKNAMES: dict[str, tuple[str, ...]] = {
    # Fire
    "ALS Medical Training for Fire Apparatus": (
        "als", "als medical", "als medic", "advanced life support"),
    "ARFF-Training": (
        "arff", "airport firefighting", "airport firefighter", "airport fire",
        "airport rescue", "aircraft rescue", "aircraft firefighting"),
    "Airborne firefighting": (
        "airborne", "airborne firefighter", "aerial firefighting",
        "fire aviation"),
    "Critical Care": ("crit care", "critical care transport", "cct"),
    "EMS Mobile Command": (
        "ems command", "ems mobile command center", "ems mcv", "ems mcc"),
    "HazMat": ("haz mat", "hazardous material", "hazard material"),
    "Heavy Machinery Operating": (
        "heavy machinery", "heavy machine", "heavy machinery operator",
        "heavy machine operator", "heavy equipment",
        "heavy equipment operator", "heavy equipment operating"),
    "Hooklift Truck Driving": (
        "hooklift", "hook lift", "hooklift truck", "hook truck",
        "hooklift driver", "hooklift truck driver", "hooklift driving"),
    "Hotshot Crew Training": ("hotshot", "hot shot", "hot shot crew"),
    "Law Enforcement for Arson Investigation": (
        "arson", "arson investigation", "arson investigator",
        "fire investigation", "fire investigator"),
    "Lifeguard Supervisor": ("life guard supervisor",),
    "Lifeguard Training": ("lifeguard", "life guard", "lifeguarding"),
    "Mobile command": (
        "mobile command center", "mobile command vehicle", "mobile commander",
        "fire mobile command", "mcv", "mcc", "fire mcv"),
    "Ocean Navigation": ("ocean nav", "sea navigation", "boat navigation"),
    "Search and Rescue Training": (
        "search and rescue", "search rescue", "search n rescue", "usar",
        "urban search and rescue"),
    "Smoke Jumper Training": ("smoke jumper", "smoke jumping"),
    "Swift water rescue": ("swift water", "water rescue"),
    "Tactical Medic Training": (
        "tactical medic", "tac medic", "tactical medical", "swat medic",
        "tactical paramedic", "tems"),
    "Technical Rescue Training": (
        "technical rescue", "tech rescue", "trench rescue"),
    "Traffic Control Training": ("traffic control", "traffic controller"),
    "Truck Driver's License": (
        "truck driver", "truck driving", "truck license", "truck driver license",
        "truck drivers license", "truck driving license", "trucker license",
        "semi", "semi driver", "semi truck", "semi truck driver", "cdl", "tdl"),
    "Wildland Lead Pilot Training": (
        "lead pilot", "wildland pilot", "wildland lead pilot", "wildfire pilot"),
    "Wildland Mobile Command Center Training": (
        "wildland", "wildland mobile command", "wildland command",
        "wildland mobile command center", "wildland mcc", "wildland mcv"),
    # Police
    "Crime Scene Investigation Training": (
        "crime scene", "crime scene investigation", "crime scene investigator",
        "crime investigation", "forensic"),
    "Detective Training": ("detective", "police detective"),
    "Drone Operator": ("drone", "drone pilot", "police drone"),
    "Environmental Game Warden": (
        "warden", "game warden", "environmental warden", "environmental police"),
    "FBI Bomb Technician": (
        "bomb tech", "bomb technician", "fbi bomb", "fbi bomb tech",
        "bomb squad", "bomb disposal", "eod"),
    "FBI Mobile Center Commander": (
        "fbi", "fbi mobile", "fbi mobile center", "fbi mobile command",
        "fbi mobile command center", "fbi command", "fbi commander",
        "fbi mcc", "fbi mcv"),
    "K-9": ("k9", "k 9", "k9 unit", "k9 handler", "k9 officer", "canine",
            "police dog", "dog handler"),
    "Police Aviation": ("aviation", "police pilot", "police air"),
    "Police Motorcycle": (
        "motorcycle", "motor cycle", "police motor cycle", "motorbike",
        "police bike", "police moto"),
    "Police Operations Management": (
        "police operations", "operations management", "police ops",
        "police operation management", "ops management"),
    "Police Supervisor / Sheriff": (
        "supervisor", "police supervisor", "sheriff", "police sheriff"),
    "Riot Police Training": ("riot", "riot police", "riot control"),
    "SWAT": ("swat team",),
    "Sharpshooter Training": ("sharpshooter", "sharp shooter", "sniper"),
    "Tactical Rescue Training": ("tactical rescue", "tac rescue"),
    # EMS
    "Hazmat Medic Training": ("hazmat medic", "haz medic", "hazmat medical"),
    "Mountain Dog Training": (
        "mountain dog", "mountain rescue dog", "avalanche dog", "rescue dog",
        "search dog"),
    "Mountain Rescue Certificate": ("mountain rescue",),
    # Water rescue
    "Coastal Air Rescue Operations": (
        "coastal air rescue", "coastal air", "coastal rescue", "coast guard"),
    "TACLET": ("tac let",),
}

#: Every recognized course name is rewritten to this one before the
#: patterns below run, so they never trip over words INSIDE a name
#: ("Truck Driver's License" is not a call for a truck).
_ANY_COURSE = "swat"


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


_SUFFIX = re.compile(r" (?:training|course|certificate|certification)$")
#: Too general to be read as the course word a member mistyped.
_NOT_A_TYPO = frozenset({
    "training", "course", "center", "centre", "command", "control", "medical",
    "operating", "operation", "operations", "mobile", "police", "driver",
    "driving", "enforcement", "management", "investigation", "crime",
})


class CourseNames:
    """Finds course names in a message. *live* holds names and codes from
    the game's academies that the built-in catalog may not know yet."""

    def __init__(self, live=()) -> None:
        names = {n for courses in DISCIPLINES.values() for n in courses}
        names.update(a for aliases in COURSE_ALIASES.values() for a in aliases)
        names.update(n for nicks in COURSE_NICKNAMES.values() for n in nicks)
        names.update(code for _, _, code in TRAINING_CODES)
        names.update(str(n) for n in live)
        spelled = {_words(name.lower()) for name in names}
        spelled |= {_SUFFIX.sub("", name) for name in spelled}
        spelled = {n for n in spelled if len(n) >= 2 and not _GENERIC.match(n)}
        words = {w for name in spelled for w in name.split()}
        self._vocabulary = tuple(sorted(
            w for w in words if len(w) >= 6 and w not in _NOT_A_TYPO
        ))
        self._words = frozenset(words | {n.replace(" ", "") for n in spelled})
        ordered = sorted(spelled, key=len, reverse=True)
        # Spaces are optional: "smokejumper", "swiftwater", "k9".
        self._pattern = re.compile(
            r"\b(?:" + "|".join(n.replace(" ", " ?") for n in ordered) + r")s?\b"
        )
        self._fixed: dict[str, str] = {}

    def _fix(self, word: str) -> str:
        """A mistyped course word ("detectve") as the catalog spells it."""
        if len(word) < 6 or word in self._words or word in _NOT_A_TYPO:
            return word
        if word not in self._fixed:
            if len(self._fixed) > 5000:
                self._fixed.clear()
            close = difflib.get_close_matches(
                word, self._vocabulary, n=1, cutoff=0.85
            )
            self._fixed[word] = close[0] if close else word
        return self._fixed[word]

    def normalize(self, sentence: str) -> str:
        """*sentence* (already through ``_words``) with every course name
        replaced by one stand-in."""
        sentence = " ".join(self._fix(w) for w in sentence.split())
        sentence = self._pattern.sub(
            lambda m: _ANY_COURSE + (
                " training" if "training" in m.group(0) else ""
            ),
            sentence,
        )
        return sentence.replace("training training", "training")


#: Never a course name on its own, whatever a live list says.
_GENERIC = re.compile(
    r"(?:training|course|class|fire|police|ems|rescue|other|start|open|get)$"
)
DEFAULT_COURSES = CourseNames()

_COURSE = re.compile(rf"\b{_ANY_COURSE}\b")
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
#: The board's request form typed in the chat: "training request: [HAZ]",
#: "HAZ training request", "request: SWAT x2".
_LESSON = rf"(?:{_TRAINING.pattern}|{_CLASS.pattern})"
_REQUEST_LINE = re.compile(rf"{_LESSON}\W*\brequests?\b\W*[:=\-]\W*\w")
_REQUEST_FOR = re.compile(
    rf"{_LESSON} requests? (?:for )?(?:an? |the )?(?:\w+ )?{_COURSE.pattern}|"
    rf"{_COURSE.pattern} (?:{_LESSON} )?requests?$"
)
_REQUEST_COURSE = re.compile(r"^\W*requests?\W*[:=\-]")
#: A message of nothing but these words is a filled-in form.
_FORM_WORDS = re.compile(
    rf"(?:{_ANY_COURSE}|{_LESSON}|request(?:s|ing)?|for|and|an?|the|of|new|"
    r"please|pls|plz|thanks|thx|ty|hi|hello|hey|fire|police|ems|water|"
    r"coastal|rescue|station|academy|alliance|days?|\d+x?|x\d*)"
)


def _is_request_form(
    cleaned: str, courses: "CourseNames", *, addressed: bool, mission_call: bool
) -> bool:
    if _REQUEST_LINE.search(cleaned):
        return True
    words = courses.normalize(_words(cleaned))
    if re.fullmatch(rf"{_LESSON} requests?", words):
        return True
    if not _COURSE.search(words) or not all(
        _FORM_WORDS.fullmatch(w) for w in words.split()
    ):
        return False
    bracketed = any(
        _COURSE.match(courses.normalize(_words(part)))
        for part in re.findall(r"\[([^\]]+)\]", cleaned)
    )
    # With somebody's name in front, "SAR training" is an answer to them.
    return (
        bracketed
        or bool(re.search(rf"{_LESSON}", words) and (
            not addressed or "request" in words
        ))
        or (not mission_call and bool(_REQUEST_COURSE.search(cleaned)))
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
            _REQUEST_FOR.search(sentence)
            or _ASK_SOMEONE.search(sentence)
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


def asks_for_training(
    text: str, *, mission_call: bool = False,
    courses: CourseNames = DEFAULT_COURSES,
) -> bool:
    """True when *text* asks for a training or how to get one. English only,
    like the alliance. *mission_call*: the message was shared from a mission,
    so a bare course name means units. *courses*: the names to look for."""
    raw = str(text or "").strip()
    if not raw or len(raw) > MAX_QUESTION_LENGTH or raw[0] in "!/":
        return False
    cleaned = _clean(raw)
    if _EXPLAINS.search(_words(cleaned)):
        return False
    if _is_request_form(
        cleaned, courses, addressed="@" in raw, mission_call=mission_call
    ):
        return True
    for part in re.findall(r"[^.!?\n]+[.!?\n]*", cleaned):
        if _sentence_asks(
            courses.normalize(_words(part)), "?" in part, mission_call
        ):
            return True
    return False


def mentions_training(
    text: str, *, courses: CourseNames = DEFAULT_COURSES
) -> bool:
    """Anything that names a training, class or course: the candidates an
    admin reviews with ``!traininghelp scan``."""
    words = courses.normalize(_words(_clean(text)))
    return bool(
        _TRAINING.search(words)
        or _CLASS.search(_NOT_A_CLASS.sub(" ", words))
        or re.search(r"\btrain(?:ed)?\b", words)
        or (_COURSE.search(words) and re.search(rf"\b(?:{_START}|get)\b", words))
    )
