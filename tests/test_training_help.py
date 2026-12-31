"""Automatic answer to "how do I start a training?" (game chat + Discord)."""

import datetime as dt
from types import SimpleNamespace

import pytest

from fra_bot.cogs.chat_bridge import ChatBridgeCog
from fra_bot.cogs.training_help import TrainingHelpCog
from fra_bot.config import TrainingHelpConfig
from fra_bot.db.database import Database
from fra_bot.mc.errors import FetchError
from fra_bot.mc.parsers.chat import ChatMessage
from fra_bot.services.chat_sync import ChatSyncService
from fra_bot.services.training_help import TrainingHelpService, asks_for_training

REQUEST_CHANNEL = 1421627971831070730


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
    "!fra classes how do I start a training",
    "https://example.com/how-to-start-a-training",
    "> how do I start a training?\nnice one",
    "How do I start a training? " + "Read this guide. " * 40,
])
def test_other_talk_is_left_alone(text):
    assert not asks_for_training(text)


class FakeChat:
    def __init__(self, error=None):
        self.posts = []
        self.error = error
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
async def test_game_answer_is_public_and_links_the_board_topic():
    service = _service()
    assert await service.answer_game([_question()]) == 1
    [text] = service.chat.posts
    assert text.startswith("@Mtycofire ")
    assert "https://www.missionchief.com/alliance_threads/5935" in text
    # Same person again within the hour: quiet.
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
        assert len(posts) == 1 and posts[0].startswith("@Member ")
        await cog._sync_once()  # nothing new: no second answer
        assert len(posts) == 1
    finally:
        await db.close()
