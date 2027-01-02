"""Automatic answer to "how do I start a training?" (game chat + Discord)."""

import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fra_bot.cogs.chat_bridge import ChatBridgeCog
from fra_bot.cogs.training_help import TrainingHelpCog
from fra_bot.config import TrainingHelpConfig
from fra_bot.db.database import Database
from fra_bot.mc.errors import FetchError
from fra_bot.mc.parsers.chat import ChatMessage
from fra_bot.services.chat_sync import ChatSyncService
from fra_bot.services.training_help import TrainingHelpService
from fra_bot.mc.trainings_catalog import (
    COURSE_ALIASES,
    DISCIPLINES,
    TRAINING_CODES,
)
from fra_bot.services.training_questions import (
    COURSE_NICKNAMES,
    asks_for_training,
    mentions_training,
)
from fra_bot.services.trainings import TRAINING_COURSES_STATE_KEY

REQUEST_CHANNEL = 1421627971831070730

DATA = Path(__file__).parent / "chat_samples"


def _lines(name):
    return (DATA / name).read_text(encoding="utf-8").splitlines()


# Real alliance chat (90 days, December 2026), names removed.
@pytest.mark.parametrize("text", _lines("training_chat_asked.txt"))
def test_real_training_questions_are_recognized(text):
    assert asks_for_training(text)


@pytest.mark.parametrize("text", _lines("training_chat_other.txt"))
def test_real_explanations_and_other_talk_are_left_alone(text):
    assert not asks_for_training(text)


@pytest.mark.parametrize("text", [
    "How do I start a training?",
    "how to start training",
    "how do you request a class",
    "Where can I request trainings?",
    "Hi all. How do I get a SWAT training started?",
    "can someone start a SWAT class?",
    "Can someone please start swat",
    "could an admin open a hazmat course pls",
    "I need a hazmat training",
    "We'd like a critical care class please",
    "Looking for a K-9 training",
    "are there any trainings available?",
    "any classes open?",
    "how do i train my personnel",
    "how can I get my people trained for ARFF?",
    "Swat training please",
    "SWAT training?",
    "please start hazmat",
    "how do I open a swat?",
    "<@123> how do I join a training?",
    "who can start a training for me",
    "how does one sign up for a class",
    "How does training work here?",
    "Is it possible to get a hazmat training?",
    "Anyone able to start a training for me?",
    "i need swat trained people",
    "What's the procedure for getting a training started?",
    "When will someone start a swat training?",
    # Roel, 2026-12-31, and variations members type.
    "Can I get swat training",
    "can i get swat",
    "Can I get SWAT please",
    "@Brandjuh can i get swat training",
    "can i get a traning for swat",
    "can we get some trainings going",
    "Can we get sheriff class please",
    "i need a warden training",
    "Can you do aarf training for fire department please",
    "swat class pls",
    "any swat training",
    "anyone doing a hazmat class?",
    "when is the next swat class",
    "what trainings are available",
    "is there swat training",
    "do we have training here",
    "where do i find the trainings",
    "where are the classes?",
    "could i get my officers trained in swat",
    "can i train my guys here",
    "interested in hazmat training",
    "looking to get a k9 class",
    "hey guys, how do trainings work",
    "wheres the training",
    "should i request training here?",
    "i wanna do swat training",
    "how do i get hazmat",
    "can someone start csi",
    "Hi! New here. Swat training?",
    "can sum1 start swat training",
    "I'm looking to train some people in ARFF",
    "is it ok if i request a training",
    "swat training needed",
    "could use a swat class",
    "I need my guys to get swat trained",
    "how do I add personnel to the class",
    "im new how do i get training done",
    "Where do I go to start a class",
    "could someone tell me how to open a training",
    "how can you request a training",
    "How do I get people into the hazmat course",
    "Do you guys do trainings",
])
def test_training_requests_are_recognized(text):
    assert asks_for_training(text)


@pytest.mark.parametrize("text", [
    "",
    "my training is done",
    "How long does SWAT training take?",
    "how much does a training cost?",
    "when does the training start?",
    "what training do I need for the hazmat truck?",
    "can someone send SWAT to my mission?",
    "I need SWAT and hazmat at my mission",
    "can someone start a mission with SWAT?",
    "how do I start a mission?",
    "of course you can do that",
    "how do I build a fire academy?",
    "I just started a SWAT training, seats are free",
    "anyone want a hazmat training?",
    "can anyone join my training?",
    "thanks for the training!",
    "training is fun",
    "I need to go to class",
    "I have to go to class, can someone take over",
    "do we have a mission today, my class is over",
    "can someone take the critical care patients?",
    "the bot will start your training",
    "You can request a training in our board topic, the bot will start it",
    "Can I get SWAT at my mission",
    "need swat please",
    "can i get swat for this bank robbery",
    "why is my training not started?",
    "is my training done yet?",
    "has the training started?",
    "are you training today?",
    "I have training tomorrow, can someone take over",
    "can anyone help with the training center fire mission",
    "can you check the training board",
    "We have a class open for SWAT, 10 seats",
    "What class of ship is that?",
    "Half my staff is in training, can someone cover?",
    "no training needed",
    "i want more credits before the class ends",
    "any swat available?",
    "You can start a training via the board",
    "just go to the board and request your training there",
    "if you want a training use the request topic",
    "How is your training going?",
    "nobody opened my class",
    "we need trained people on scene",
    "can i get an fbi unit",
    "!fra classes how do I start a training",
    "https://example.com/how-to-start-a-training",
    "> how do I start a training?\nnice one",
    "How do I start a training? " + "Read this guide. " * 40,
])
def test_other_talk_is_left_alone(text):
    assert not asks_for_training(text)


def test_bare_course_name_shared_from_a_mission_is_a_unit_call():
    assert not asks_for_training("can i get swat", mission_call=True)
    assert asks_for_training("can i get swat training", mission_call=True)


CATALOG = {name for courses in DISCIPLINES.values() for name in courses}
SPELLINGS = sorted(
    CATALOG
    | {code for _, _, code in TRAINING_CODES}
    | {a for aliases in COURSE_ALIASES.values() for a in aliases}
    | {n for nicks in COURSE_NICKNAMES.values() for n in nicks}
)


def test_every_course_has_its_nicknames_listed():
    assert set(COURSE_NICKNAMES) == CATALOG


@pytest.mark.parametrize("template", [
    "can someone start {}",
    "Can someone please open a {} class?",
    "Can I get {}",
    "can i get {} training",
    "please open {}",
    "{} training",
    "{} class please",
    "how do i start {}",
    "how do i get {}",
    "i need a {} class",
    "where can i request {} training",
    "is there a {} course open",
    "anyone wanna host a {} class",
])
def test_every_course_is_recognized_in_every_spelling(template):
    missed = [
        name for name in SPELLINGS
        for text in (name, name.lower(), name.replace(" ", ""))
        if not asks_for_training(template.format(text))
    ]
    assert missed == []


@pytest.mark.parametrize("template", [
    "training request: [{}]",
    "Training request: {}",
    "training request {}",
    "[REQUEST] training [{}]",
    "[REQUEST] Training: {}",
    "class request - {}",
    "{} training request",
    "[{}] training request",
    "request: {}",
    "requesting training [{}]",
    "[{}]",
    "[{}] x2",
    "training request: [{}] for my new station, thanks",
    "@Brandjuh training request: [{}]",
])
def test_the_board_request_form_is_recognized_for_every_course(template):
    missed = [n for n in SPELLINGS if not asks_for_training(template.format(n))]
    assert missed == []


@pytest.mark.parametrize("text", [
    "Training request:\n[HAZ]\n[SWAT] x2",
    "training request: [HAZ], [SAR] and [CSI]",
    "[HAZ] HazMat (3 days)",
    "training request: [NEWCODE]",
    "Training request",
    "traning request [haz]",
    "trainings request: 2x swat",
])
def test_request_form_variations_are_recognized(text):
    assert asks_for_training(text)


@pytest.mark.parametrize("text", [
    "Menu > alliance > board > training request",
    "@Member SAR training",
    "requesting swat",
    "SWAT",
    "haz",
    "[Brandjuh] good morning",
    "[WF] Large Wildfire",
    "hospital request: Boston",
    "the training request board is down",
    "Training request: read the topic first",
    "HazMat and SWAT",
])
def test_lookalikes_of_the_request_form_are_left_alone(text):
    assert not asks_for_training(text)


def test_request_with_a_course_from_a_mission_is_a_unit_call():
    assert not asks_for_training("request: swat", mission_call=True)


@pytest.mark.parametrize("text", [
    "can someone start detectve",
    "can i get hazmatt",
    "can someone open sharpshoter pls",
    "can someone start lifegaurd",
    "please open motorcyle",
    "can someone start truck drivers licence",
    "can i get smokejumpers",
])
def test_mistyped_course_names_are_recognized(text):
    assert asks_for_training(text)


@pytest.mark.asyncio
async def test_course_the_game_adds_later_is_recognized():
    chat = FakeChat()
    service = _service(chat)
    assert not await service.asks("can someone start hovercraft handling")
    chat.state.data[TRAINING_COURSES_STATE_KEY] = json.dumps(
        {"courses": {"coastal": {"Hovercraft Handling Training": 4}}}
    )
    service._courses_at = None  # the hourly refresh is due
    assert await service.asks("can someone start hovercraft handling")
    assert await service.asks("can someone start swat")


class FakeState:
    def __init__(self):
        self.data = {}

    async def get(self, key):
        return self.data.get(key)


class FakeChat:
    def __init__(self, error=None):
        self.posts = []
        self.error = error
        self.state = FakeState()
        self.client = SimpleNamespace(
            url=lambda path: "https://www.missionchief.com" + path
        )

    async def post_message(self, text):
        if self.error:
            raise self.error
        self.posts.append(text)


def _service(chat=None, *, dry_run=False, **settings):
    settings = {"game_enabled": True, "discord_enabled": True, **settings}
    cfg = SimpleNamespace(automation=SimpleNamespace(
        dry_run=dry_run,
        training=SimpleNamespace(thread_id=5935),
        training_help=TrainingHelpConfig(**settings),
    ))
    return TrainingHelpService(cfg, chat or FakeChat())


def _question(user_id=1, name="Mtycofire", text="how do I start a training?",
              age_minutes=1):
    at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=age_minutes)
    return ChatMessage(user_id, name, user_id, text, at.isoformat())


@pytest.mark.asyncio
async def test_game_answer_is_public_and_gives_the_route_to_the_topic():
    service = _service()
    assert await service.answer_game([_question()]) == 1
    [text] = service.chat.posts
    assert text.startswith("@Mtycofire ")
    # Links do not open from the game chat: the route is spelled out.
    assert "Menu > Alliance > Board" in text
    assert "[REQUEST] Training" in text
    assert "http" not in text
    assert not asks_for_training(text)
    # Same person again within the cooldown: quiet.
    assert await service.answer_game([_question()]) == 0
    assert len(service.chat.posts) == 1


@pytest.mark.asyncio
async def test_several_askers_share_one_post():
    service = _service()
    asked = [_question(1, "A"), _question(2, "B"), _question(3, "C", "hi")]
    assert await service.answer_game(asked) == 2
    [text] = service.chat.posts
    assert text.startswith("@A @B ")


@pytest.mark.asyncio
async def test_game_stays_quiet_when_off_dry_run_or_stale():
    for service, message in (
        (_service(game_enabled=False), _question()),
        (_service(dry_run=True), _question()),
        (_service(), _question(age_minutes=120)),
    ):
        assert await service.answer_game([message]) == 0
        assert service.chat.posts == []


@pytest.mark.asyncio
async def test_failed_game_post_does_not_raise():
    service = _service(FakeChat(FetchError("/", 500, "nope")))
    assert await service.answer_game([_question()]) == 0


def test_same_person_is_answered_again_after_five_minutes(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(
        "fra_bot.services.training_help.time.monotonic", lambda: now[0]
    )
    service = _service()
    assert service.claim("discord:5")
    now[0] += 5 * 60 - 1
    assert not service.claim("discord:5")
    now[0] += 1
    assert service.claim("discord:5")


def test_stray_braces_in_a_custom_text_are_harmless():
    service = _service(game_message="{name} {oops} { {link}")
    assert service.game_text(["A"]) == (
        "@A {oops} { https://www.missionchief.com/alliance_threads/5935"
    )


class FakeMessage:
    def __init__(self, content, *, bot=False, webhook_id=None, guild=True,
                 author_id=5):
        self.content = content
        self.author = SimpleNamespace(id=author_id, bot=bot)
        self.webhook_id = webhook_id
        self.guild = object() if guild else None
        self.channel = "general"
        self.replies = []

    async def reply(self, text, **kwargs):
        self.replies.append(text)


@pytest.mark.asyncio
async def test_discord_reply_points_to_the_request_channel():
    cog = TrainingHelpCog(SimpleNamespace(training_help=_service()))
    first = FakeMessage("can someone start a SWAT class?")
    await cog.on_message(first)
    assert len(first.replies) == 1
    assert f"<#{REQUEST_CHANNEL}>" in first.replies[0]
    again = FakeMessage("how do I start a training?")
    await cog.on_message(again)
    assert again.replies == []
    other = FakeMessage("how do I start a training?", author_id=6)
    await cog.on_message(other)
    assert len(other.replies) == 1


@pytest.mark.asyncio
async def test_discord_ignores_bots_webhooks_dms_and_off():
    question = "how do I start a training?"
    cog = TrainingHelpCog(SimpleNamespace(training_help=_service()))
    off = TrainingHelpCog(
        SimpleNamespace(training_help=_service(discord_enabled=False))
    )
    for target, message in (
        (cog, FakeMessage(question, bot=True)),
        (cog, FakeMessage(question, webhook_id=1)),
        (cog, FakeMessage(question, guild=False)),
        (off, FakeMessage(question)),
    ):
        await target.on_message(message)
        assert message.replies == []


@pytest.mark.asyncio
async def test_bridge_answers_members_but_not_relayed_discord_messages(tmp_path):
    now = dt.datetime.now(dt.timezone.utc).isoformat()

    def node(chat_id, user_id, name, text):
        return (
            f'<div id="chat_message_{chat_id}" data-message-time="{now}">'
            f'<strong><a href="/profile/{user_id}">{name}</a></strong>'
            f'<div class="message-content"><p>{text}</p></div></div>'
        )

    question = "how do I start a training?"
    pages = {"/alliance_chats": (
        node(11, 1, "Member", question)
        + node(12, 2, "OurBot", f"[Brandjuh] {question}")
        # The owner typing in the game on the bot's account.
        + node(13, 2, "OurBot", "can i get swat training")
    )}

    async def fetch_page(path, **kwargs):
        return pages.get(path, "<html></html>")

    async def send(**kwargs):
        pass

    client = SimpleNamespace(
        fetch_page=fetch_page,
        url=lambda path: "https://www.missionchief.com" + path,
    )
    db = Database(tmp_path / "help.sqlite3")
    await db.connect()
    try:
        chat = ChatSyncService(client, db)
        posts = []

        async def post_message(text):
            posts.append(text)

        chat.post_message = post_message
        await chat.set_last_seen(10)
        await chat.learn_own_account("OurBot")
        channel = SimpleNamespace(id=900, send=send)
        cog = ChatBridgeCog.__new__(ChatBridgeCog)
        cog.chat = chat
        cog.bot = SimpleNamespace(
            cfg=SimpleNamespace(discord=SimpleNamespace(
                channels=SimpleNamespace(chat_bridge=900))),
            get_channel=lambda cid: channel,
            training_help=_service(chat),
        )
        await cog._sync_once()
        assert len(posts) == 1 and posts[0].startswith("@Member @OurBot ")
        await cog._sync_once()  # nothing new: no second answer
        assert len(posts) == 1
    finally:
        await db.close()


class ScanChannel:
    def __init__(self, channel_id, messages, *, readable=True):
        self.id = channel_id
        self.name = f"c{channel_id}"
        self._messages = messages
        self._rights = SimpleNamespace(
            view_channel=readable, read_message_history=readable
        )

    def permissions_for(self, member):
        return self._rights

    async def history(self, **kwargs):
        for message in self._messages:
            yield message


def _scanned(content="", *, bot=False, embed_text=None):
    embeds = []
    if embed_text:
        embeds = [SimpleNamespace(
            fields=[SimpleNamespace(name="Message", value=embed_text)])]
    return SimpleNamespace(
        author=SimpleNamespace(bot=bot), content=content, embeds=embeds)


@pytest.mark.asyncio
async def test_scan_sorts_real_messages_and_reads_the_mirrored_game_chat():
    cog = TrainingHelpCog(SimpleNamespace(
        training_help=_service(),
        cfg=SimpleNamespace(discord=SimpleNamespace(
            channels=SimpleNamespace(chat_bridge=900))),
    ))
    guild = SimpleNamespace(me=object(), threads=[], text_channels=[
        ScanChannel(900, [_scanned(bot=True, embed_text="can i get swat training")]),
        ScanChannel(1, [
            _scanned("how long does training take?"),
            _scanned("nice weather"),
            _scanned("!fra classes training"),
            _scanned(bot=True, embed_text="can i get a class"),
        ]),
        ScanChannel(2, [_scanned("secret training?")], readable=False),
    ])
    hit, missed, notes = {}, {}, []
    ctx = SimpleNamespace(guild=guild, author=object())
    await cog._scan(ctx, 30, hit, missed, notes)
    assert hit == {"can i get swat training": 1}
    assert missed == {"how long does training take?": 1}
    assert "1x  can i get swat training" in cog._report(30, hit, missed, notes)
    assert not mentions_training("nice weather")


@pytest.mark.asyncio
async def test_status_names_what_blocks_an_answer():
    service = _service(discord_enabled=False, dry_run=True)

    async def own_account():
        return None

    cfg = service.cfg
    cfg.automation.chat = SimpleNamespace(enabled=False)
    cfg.discord = SimpleNamespace(channels=SimpleNamespace(chat_bridge=0))
    cog = TrainingHelpCog(SimpleNamespace(
        training_help=service, cfg=cfg, get_channel=lambda cid: None,
        chat_sync=SimpleNamespace(own_account=own_account),
    ))
    service.claim("discord:5")
    text = "\n".join(
        await cog._status(SimpleNamespace(author=SimpleNamespace(id=5))))
    assert "!fra set training_help.discord_enabled on" in text
    assert "!fra set chat.enabled on" in text
    assert "nothing is posted in-game" in text
    assert "next one is possible in 5 min" in text
