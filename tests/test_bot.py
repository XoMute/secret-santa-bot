from contextlib import closing
from urllib.parse import parse_qs, urlparse

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import AnswerCallbackQuery, EditMessageText, GetChatMemberCount, GetMe, SendMessage
from aiogram.types import Chat, ForceReply, InlineKeyboardMarkup, Message, Update, User

from bot import check_open_games, router
from store import Store


GROUP = Chat(id=-100111, type=ChatType.SUPERGROUP, title="Компанія")
OTHER_GROUP = Chat(id=-222, type=ChatType.GROUP, title="Інша компанія")
BOT_USER = User(id=9999, is_bot=True, first_name="Santa", username="test_santa_bot")


def private(user):
    return Chat(id=user, type=ChatType.PRIVATE)


class Telegram(BaseSession):
    """Exercise the aiogram dispatcher while recording outgoing Bot API requests."""

    def __init__(self, dispatcher, store):
        super().__init__()
        self.dispatcher = dispatcher
        self.store = store
        self.bot = Bot("9999:TEST", session=self)
        self.update_id = 0
        self.requests = []
        self.messages = []
        self.chats = {}
        self.member_counts = {GROUP.id: 5, OTHER_GROUP.id: 5}
        self.failures = []
        result_type = GetMe.__returning__
        required_flags = {
            key: False
            for key, field in result_type.model_fields.items()
            if key != "is_bot" and field.is_required() and field.annotation is bool
        }
        self.bot_info = result_type(**BOT_USER.model_dump(exclude_none=True), **required_flags)

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        raise AssertionError("Unexpected download in test")
        yield  # Implement the async generator interface.

    async def make_request(self, bot, method, timeout=None):
        self.requests.append(method)
        for index, (matches, failure) in enumerate(self.failures):
            if matches(method):
                self.failures.pop(index)
                raise failure(method)
        if isinstance(method, GetMe):
            return self.bot_info
        if isinstance(method, GetChatMemberCount):
            return self.member_counts[method.chat_id]
        if isinstance(method, (AnswerCallbackQuery, EditMessageText)):
            return True
        assert isinstance(method, SendMessage), type(method)
        markup = method.reply_markup
        message = Message(
            message_id=1000 + len(self.messages),
            chat=self.chats[method.chat_id],
            date=1,
            from_user=BOT_USER,
            text=method.text,
            reply_markup=markup if isinstance(markup, InlineKeyboardMarkup) else None,
        )
        self.messages.append(message)
        return message

    async def feed(self, chat, **payload):
        self.chats[chat.id] = chat
        self.update_id += 1
        start = len(self.messages)
        await self.dispatcher.feed_update(
            self.bot, Update(update_id=self.update_id, **payload), store=self.store
        )
        return self.messages[start:]

    async def say(self, user, chat, text, *, reply=None, username=None, sender_chat=None):
        return await self.feed(
            chat,
            message=Message(
                message_id=self.update_id + 1,
                chat=chat,
                date=0,
                from_user=User(id=user, first_name=f"User {user}", is_bot=False, username=username),
                text=text,
                reply_to_message=reply,
                sender_chat=sender_chat,
            ),
        )

    async def click(self, user, message, action, game_id=None):
        return await self.feed(
            message.chat,
            callback_query={
                "id": str(self.update_id + 1),
                "from_user": User(id=user, first_name=f"User {user}", is_bot=False),
                "chat_instance": "test",
                "message": message,
                "data": action if game_id is None else f"{action}:{game_id}",
            },
        )

    async def create_game(self, user=10, chat=GROUP):
        (menu,) = await self.say(user, chat, "/santa@test_santa_bot")
        start = menu.reply_markup.inline_keyboard[0][0]
        assert start.text == "Запрягай оленів"
        (prompt,) = await self.click(user, menu, start.callback_data)
        (panel,) = await self.say(user, chat, "1000", reply=prompt)
        join_url = panel.reply_markup.inline_keyboard[0][0].url
        game_id = parse_qs(urlparse(join_url).query)["start"][0]
        return panel, game_id

    async def register(self, game_id, user, *, username=None):
        chat = private(user)
        (name_prompt,) = await self.say(user, chat, f"/start {game_id}", username=username)
        (wishes_prompt,) = await self.say(
            user, chat, f"Учасник {user}", reply=name_prompt, username=username
        )
        (profile,) = await self.say(
            user, chat, f"Книжка {user}", reply=wishes_prompt, username=username
        )
        return profile

    async def draw_with_three_members(self, panel, game_id):
        self.member_counts[panel.chat.id] = 4
        return await self.click(10, panel, "draw", game_id)

    def last_alert(self):
        return next(
            request for request in reversed(self.requests)
            if isinstance(request, AnswerCallbackQuery) and request.show_alert
        )


@pytest.fixture(scope="session")
def dispatcher():
    dispatcher = Dispatcher()
    dispatcher.include_router(router)
    return dispatcher


@pytest.fixture
def telegram(dispatcher, tmp_path):
    store = Store(tmp_path / "bot.sqlite3")
    with closing(store.db):
        yield Telegram(dispatcher, store)


@pytest.mark.parametrize("amount", ["0", "-1", "1.5", "1,5", "abc", "1 000", "1000000000000", None])
async def test_invalid_budget_is_rejected_in_group(telegram, amount):
    (prompt,) = await telegram.say(10, GROUP, "Запрягай оленів")
    (reply,) = await telegram.say(10, GROUP, amount, reply=prompt)
    assert "додатним цілим числом" in reply.text
    assert telegram.store.current_game(GROUP.id) is None
    await telegram.say(10, GROUP, "1000", reply=prompt)
    assert telegram.store.current_game(GROUP.id)["budget"] == 1000


async def test_group_command_scope_and_republishing(telegram):
    assert await telegram.say(10, private(10), "/santa 1000") == []
    assert await telegram.say(10, GROUP, "/santa@different_bot 1000") == []
    (help_message,) = await telegram.say(10, GROUP, "/santa")
    assert help_message.reply_markup.inline_keyboard[0][0].text == "Запрягай оленів"
    (old_command,) = await telegram.say(10, GROUP, "/santa 1000")
    assert old_command.reply_markup == help_message.reply_markup
    (anonymous_reply,) = await telegram.say(10, GROUP, "Запрягай оленів", sender_chat=GROUP)
    assert "від свого імені" in anonymous_reply.text
    assert telegram.store.current_game(GROUP.id) is None

    panel, game_id = await telegram.create_game()
    (duplicate,) = await telegram.click(11, help_message, "start_game")
    assert duplicate.reply_markup == panel.reply_markup
    (republished,) = await telegram.say(11, GROUP, "/santa")
    assert republished.message_id != panel.message_id
    assert republished.reply_markup == panel.reply_markup
    assert telegram.store.game(game_id)["message_id"] == republished.message_id


async def test_first_valid_budget_reply_from_any_member_wins(telegram):
    (first_menu,) = await telegram.say(10, GROUP, "/start")
    (second_menu,) = await telegram.say(11, GROUP, "/santa")
    (prompt,) = await telegram.click(10, first_menu, "start_game")
    assert prompt.text == "Який бюджет? Цілим числом, в гривнях"
    questions = [request for request in telegram.requests if isinstance(request, SendMessage)
                 and request.text == prompt.text]
    assert len(questions) == 1
    assert isinstance(questions[0].reply_markup, ForceReply)
    assert not questions[0].reply_markup.selective
    edits = [
        request for request in telegram.requests[:telegram.requests.index(questions[0])]
        if isinstance(request, EditMessageText)
    ]
    assert {edit.message_id for edit in edits} == {first_menu.message_id, second_menu.message_id}
    assert all(edit.text == "Олені полетіли 🦌" and edit.reply_markup is None for edit in edits)

    assert await telegram.click(11, second_menu, "start_game") == []
    assert "Який бюджет?" in telegram.last_alert().text
    (waiting,) = await telegram.say(11, GROUP, "/santa")
    assert waiting.reply_markup is None
    (already_started,) = await telegram.say(11, GROUP, "Запрягай оленів")
    assert already_started.text == waiting.text

    assert await telegram.say(11, OTHER_GROUP, "1000", reply=prompt) == []
    await telegram.say(10, GROUP, "0", reply=prompt)
    assert telegram.store.current_game(GROUP.id) is None
    await telegram.say(11, GROUP, "1450", reply=prompt)
    game = telegram.store.current_game(GROUP.id)
    assert (game["organizer_id"], game["budget"]) == (10, 1450)
    assert await telegram.say(10, GROUP, "2000", reply=prompt) == []
    assert telegram.store.current_game(GROUP.id)["budget"] == 1450


async def test_failed_budget_question_restores_the_start_button(telegram):
    (menu,) = await telegram.say(10, GROUP, "/start")
    telegram.failures.append((
        lambda request: isinstance(request, SendMessage) and request.text.startswith("Який бюджет?"),
        lambda request: TelegramBadRequest(request, "simulated send failure"),
    ))
    with pytest.raises(TelegramBadRequest, match="simulated send failure"):
        await telegram.click(10, menu, "start_game")
    restored = telegram.requests[-1]
    assert isinstance(restored, EditMessageText)
    assert restored.message_id == menu.message_id
    assert restored.text == menu.text
    assert restored.reply_markup == menu.reply_markup
    (prompt,) = await telegram.click(10, menu, "start_game")
    assert prompt.text == "Який бюджет? Цілим числом, в гривнях"


async def test_group_start_shows_button_before_asking_budget(telegram):
    (menu,) = await telegram.say(10, GROUP, "/start@test_santa_bot")
    (start,) = menu.reply_markup.inline_keyboard[0]
    assert start.text == "Запрягай оленів"
    assert "бюджет" not in menu.text
    assert telegram.store.current_game(GROUP.id) is None
    (prompt,) = await telegram.click(10, menu, start.callback_data)
    assert "Який бюджет?" in prompt.text
    assert telegram.store.current_game(GROUP.id) is None
    (panel,) = await telegram.say(10, GROUP, "1000", reply=prompt)
    assert panel.reply_markup.inline_keyboard[0][0].text == "Долучитися"
    (existing,) = await telegram.say(11, GROUP, "/start@test_santa_bot")
    assert existing.reply_markup == panel.reply_markup
    assert telegram.store.current_game(GROUP.id)["organizer_id"] == 10


@pytest.mark.parametrize(
    ("payload", "expected"),
    [("", "відкрий посилання"), ("invalid", "недійсне"), ("a" * 32, "не знайдено")],
)
async def test_start_without_valid_game(telegram, payload, expected):
    (reply,) = await telegram.say(1, private(1), f"/start {payload}".strip())
    assert expected in reply.text


async def test_join_link_works_in_private_without_membership_lookup(telegram):
    _, game_id = await telegram.create_game()
    assert await telegram.say(17, GROUP, f"/start {game_id}") == []
    (name_prompt,) = await telegram.say(17, private(17), f"/start {game_id}")
    assert name_prompt.text == (
        f"🎅 {GROUP.title}\nТи хто? Давай своє імʼя. Якщо Дмитро — то і прізвище не забудь."
    )
    assert isinstance(telegram.requests[-1].reply_markup, ForceReply)
    assert telegram.store.ready_users(game_id) == []
    (wishes_prompt,) = await telegram.say(17, private(17), "  Дмитро Коваль  ", reply=name_prompt)
    assert "Що хочеш від Санти? Давай тільки без вина, його вистачить." in wishes_prompt.text
    assert wishes_prompt.text.splitlines()[-2:] == [
        "Маєш посилання? Кидай одразу його.",
        "Бюджет подарунка — до 1000 грн.",
    ]
    assert telegram.store.participant(game_id, 17)["name"] == "Дмитро Коваль"
    assert telegram.store.ready_users(game_id) == []
    (resumed,) = await telegram.say(17, private(17), f"/start {game_id}")
    assert resumed.text == wishes_prompt.text


@pytest.mark.parametrize("invalid", ["    ", "Дмитро\nКоваль", "a" * 121, None])
async def test_invalid_name_preserves_registration_prompt(telegram, invalid):
    _, game_id = await telegram.create_game()
    chat = private(1)
    (prompt,) = await telegram.say(1, chat, f"/start {game_id}")
    (error,) = await telegram.say(1, chat, invalid, reply=prompt)
    assert "одним рядком" in error.text
    assert telegram.store.participant(game_id, 1)["name"] is None
    (next_prompt,) = await telegram.say(1, chat, "і" * 120, reply=prompt)
    assert "Що хочеш від Санти?" in next_prompt.text


@pytest.mark.parametrize("invalid", ["  ", "a" * 3001, None])
async def test_wishes_are_required_and_can_reach_length_limit(telegram, invalid):
    _, game_id = await telegram.create_game()
    chat = private(1)
    (prompt,) = await telegram.say(1, chat, f"/start {game_id}")
    (wishes_prompt,) = await telegram.say(1, chat, "Дмитро Коваль", reply=prompt)
    (error,) = await telegram.say(1, chat, invalid, reply=wishes_prompt)
    assert "3000 символів" in error.text
    assert telegram.store.ready_users(game_id) == []

    wishes = "Книжка\n" + "і" * (3000 - len("Книжка\n"))
    (profile,) = await telegram.say(1, chat, wishes, reply=wishes_prompt)
    assert profile.text == "На цьому дякую, бігом вертайся в чат!"
    assert telegram.store.participant(game_id, 1)["wishes"] == wishes
    assert telegram.store.ready_users(game_id) == [1]
    (reopened,) = await telegram.say(1, chat, f"/start {game_id}")
    assert "Побажання збережено" in reopened.text


async def test_edit_both_profile_fields_leave_and_rejoin(telegram):
    _, game_id = await telegram.create_game()
    profile = await telegram.register(game_id, 1, username="dmytro")
    (name_prompt,) = await telegram.click(1, profile, "name", game_id)
    (updated_profile,) = await telegram.say(1, private(1), "Дмитро Коваль", reply=name_prompt)
    (wishes_prompt,) = await telegram.click(1, updated_profile, "wishes", game_id)
    assert wishes_prompt.text.splitlines()[-2:] == [
        "Маєш посилання? Кидай одразу його.",
        "Бюджет подарунка — до 1000 грн.",
    ]
    wishes = "Настільна гра https://example.com/game"
    (updated_profile,) = await telegram.say(1, private(1), wishes, reply=wishes_prompt)
    updated = telegram.store.participant(game_id, 1)
    assert (updated["name"], updated["wishes"]) == ("Дмитро Коваль", wishes)
    assert telegram.store.ready_users(game_id) == [1]

    (left,) = await telegram.click(1, updated_profile, "leave", game_id)
    assert "Твою участь у грі скасовано" in left.text
    assert telegram.store.ready_users(game_id) == []
    (late,) = await telegram.say(1, private(1), "Запізніла відповідь", reply=wishes_prompt)
    assert "неактуальний" in late.text
    (prompt,) = await telegram.say(1, private(1), f"/start {game_id}")
    assert "Дмитро" in prompt.text


async def test_management_and_private_actions_require_correct_context(telegram):
    panel, game_id = await telegram.create_game()
    profile = await telegram.register(game_id, 1)
    other_panel, _ = await telegram.create_game(10, OTHER_GROUP)
    request_count = len(telegram.requests)

    await telegram.click(1, panel, "cancel", game_id)
    assert "організатору" in telegram.last_alert().text
    await telegram.click(10, other_panel, "cancel", game_id)
    assert "організатору" in telegram.last_alert().text
    await telegram.click(10, profile, "cancel", game_id)
    assert "в її групі" in telegram.last_alert().text
    await telegram.click(1, panel, "result", game_id)
    assert "приватному чаті" in telegram.last_alert().text
    await telegram.click(99, profile.model_copy(update={"chat": private(99)}), "wishes", game_id)
    assert "посилання на вступ" in telegram.last_alert().text
    assert not any(isinstance(request, GetChatMemberCount) for request in telegram.requests[request_count:])
    telegram.member_counts[GROUP.id] = 2
    await telegram.click(10, panel, "draw", game_id)
    assert "щонайменше троє" in telegram.last_alert().text
    assert telegram.store.game(game_id)["status"] == "open"


async def test_registration_panel_shows_ready_count_out_of_group_size(telegram):
    panel, game_id = await telegram.create_game()
    assert panel.text.splitlines()[-1] == "Готових учасників — 0 з 4"

    profile = await telegram.register(game_id, 1)
    updated = next(request for request in reversed(telegram.requests) if isinstance(request, EditMessageText))
    assert updated.message_id == panel.message_id
    assert updated.text.splitlines()[-1] == "Готових учасників — 1 з 4"

    await telegram.click(1, profile, "leave", game_id)
    updated = next(request for request in reversed(telegram.requests) if isinstance(request, EditMessageText))
    assert updated.text.splitlines()[-1] == "Готових учасників — 0 з 4"

    telegram.member_counts[GROUP.id] = 6
    await check_open_games(telegram.bot, telegram.store, refresh_pending=True)
    updated = next(request for request in reversed(telegram.requests) if isinstance(request, EditMessageText))
    assert updated.message_id == panel.message_id
    assert updated.text.splitlines()[-1] == "Готових учасників — 0 з 5"


@pytest.mark.parametrize("group_size", [3, 5])
async def test_draw_requires_ready_count_to_match_group_without_bot(telegram, group_size):
    panel, game_id = await telegram.create_game()
    for user in (1, 2, 3):
        await telegram.register(game_id, user)
    telegram.member_counts[GROUP.id] = group_size

    assert await telegram.click(10, panel, "draw", game_id) == []
    alert = telegram.last_alert()
    assert "Завершили реєстрацію — 3." in alert.text
    assert f"Учасників у групі без бота — {group_size - 1}." in alert.text
    assert telegram.store.game(game_id)["status"] == "open"
    assert all(telegram.store.recipient(game_id, user) is None for user in (1, 2, 3))

    telegram.member_counts[GROUP.id] = 4
    results = await telegram.click(10, panel, "draw", game_id)
    assert {message.chat.id for message in results} == {1, 2, 3}


async def test_member_count_error_leaves_game_open_for_retry(telegram):
    panel, game_id = await telegram.create_game()
    for user in (1, 2, 3):
        await telegram.register(game_id, user)
    telegram.member_counts[GROUP.id] = 4
    telegram.failures.append((
        lambda request: isinstance(request, GetChatMemberCount),
        lambda request: TelegramBadRequest(request, "member count unavailable"),
    ))
    assert await telegram.click(10, panel, "draw", game_id) == []
    assert "Не вдалося перевірити кількість" in telegram.last_alert().text
    assert telegram.store.game(game_id)["status"] == "open"
    assert len(await telegram.click(10, panel, "draw", game_id)) == 3


@pytest.mark.parametrize("participant_count", [3, 4])
async def test_last_completed_registration_automatically_draws_one_cycle(telegram, monkeypatch, participant_count):
    if participant_count == 4:
        # Reversing a list of four would create two reciprocal pairs if used as a recipient list.
        monkeypatch.setattr("store.random.SystemRandom.shuffle", lambda rng, users: users.reverse())

    panel, game_id = await telegram.create_game()
    telegram.member_counts[GROUP.id] = participant_count + 1
    for user in range(1, participant_count):
        await telegram.register(game_id, user)
    final_chat = private(participant_count)
    (name,) = await telegram.say(participant_count, final_chat, f"/start {game_id}")
    (wishes,) = await telegram.say(
        participant_count, final_chat, f"Учасник {participant_count}", reply=name
    )
    assert telegram.store.game(game_id)["status"] == "open"

    confirmation, *results = await telegram.say(
        participant_count, final_chat, f"Книжка {participant_count}", reply=wishes
    )
    assert confirmation.text == "На цьому дякую, бігом вертайся в чат!"
    assert telegram.store.game(game_id)["status"] == "drawn"
    participants = set(range(1, participant_count + 1))
    assert len(results) == participant_count
    assert {message.chat.id for message in results} == participants
    recipients = {}
    for message in results:
        assert message.chat.type == ChatType.PRIVATE
        giver = message.chat.id
        recipient = telegram.store.participant(game_id, giver)["recipient_id"]
        assert f"Подарунок від тебе отримає Учасник {recipient}." in message.text
        recipients[giver] = recipient

    visited = set()
    user = 1
    for _ in participants:
        assert user not in visited
        visited.add(user)
        user = recipients[user]
    assert user == 1
    assert visited == participants
    assert await telegram.click(10, panel, "draw", game_id) == []
    assert "недоступна" in telegram.last_alert().text


async def test_periodic_check_retries_automatic_draw_without_duplicate_messages(telegram):
    _, game_id = await telegram.create_game()
    for user in (1, 2, 3):
        await telegram.register(game_id, user)
    assert telegram.store.game(game_id)["status"] == "open"

    telegram.member_counts[GROUP.id] = 4
    telegram.failures.append((
        lambda request: isinstance(request, GetChatMemberCount),
        lambda request: TelegramBadRequest(request, "member count unavailable"),
    ))
    messages_before = len(telegram.messages)
    await check_open_games(telegram.bot, telegram.store)
    assert telegram.store.game(game_id)["status"] == "open"
    assert len(telegram.messages) == messages_before

    await check_open_games(telegram.bot, telegram.store)
    await check_open_games(telegram.bot, telegram.store)
    assert telegram.store.game(game_id)["status"] == "drawn"
    results = telegram.messages[messages_before:]
    assert len(results) == 3
    assert {message.chat.id for message in results} == {1, 2, 3}


async def test_draw_notifies_only_ready_players_and_preserves_result(telegram):
    panel, game_id = await telegram.create_game()
    for user, username in [(1, None), (2, "dmytro"), (3, None)]:
        await telegram.register(game_id, user, username=username)
    await telegram.say(4, private(4), f"/start {game_id}")
    (no_results,) = await telegram.say(1, private(1), "/recipient")
    assert "долучитися" in no_results.text

    messages = await telegram.draw_with_three_members(panel, game_id)
    assert {message.chat.id for message in messages} == {1, 2, 3}
    assert len(messages) == 3
    for message in messages:
        assert message.chat.type == ChatType.PRIVATE
        recipient = telegram.store.participant(game_id, message.chat.id)["recipient_id"]
        assert recipient != message.chat.id
        assert f"Учасник {recipient}" in message.text
        assert f"Побажання:\nКнижка {recipient}" in message.text
        assert ("(@dmytro)" in message.text) == (recipient == 2)
    assert not any("Книжка" in edit.text for edit in telegram.requests if isinstance(edit, EditMessageText))

    original = next(message for message in messages if message.chat.id == 1)
    (reopened,) = await telegram.click(1, original, "result", game_id)
    assert reopened.text == original.text
    assert await telegram.click(10, panel, "draw", game_id) == []
    assert "недоступна" in telegram.last_alert().text
    (no_access,) = await telegram.say(4, private(4), f"/start {game_id}")
    assert "немає результату" in no_access.text


async def test_identical_names_are_distinguished_by_telegram_user_id(telegram):
    panel, game_id = await telegram.create_game()
    for user in (1, 2, 3):
        chat = private(user)
        username = f"dmytro_{user}"
        (name,) = await telegram.say(user, chat, f"/start {game_id}", username=username)
        (wishes,) = await telegram.say(user, chat, "Дмитро", reply=name, username=username)
        await telegram.say(user, chat, f"Книжка {user}", reply=wishes, username=username)

    results = await telegram.draw_with_three_members(panel, game_id)
    assert len(results) == 3
    for message in results:
        recipient = telegram.store.participant(game_id, message.chat.id)["recipient_id"]
        assert recipient != message.chat.id
        assert f"Дмитро (@dmytro_{recipient})" in message.text
        assert f"Книжка {recipient}" in message.text


async def test_finished_game_reveals_the_giver_privately_through_old_button_and_link(telegram):
    panel, game_id = await telegram.create_game()
    for user in (1, 2, 3):
        await telegram.register(game_id, user, username=f"member_{user}")

    drawn = await telegram.draw_with_three_members(panel, game_id)
    original = next(message for message in drawn if message.chat.id == 1)
    santa = next(
        user for user in (2, 3)
        if telegram.store.participant(game_id, user)["recipient_id"] == 1
    )
    first_recipient = telegram.store.participant(game_id, 1)["recipient_id"]
    assert santa != first_recipient

    assert await telegram.click(10, panel, "finish", game_id) == []
    updated_panel = next(
        request for request in reversed(telegram.requests) if isinstance(request, EditMessageText)
    )
    assert "Гру завершено." in updated_panel.text
    assert "Учасник" not in updated_panel.text
    reveal = updated_panel.reply_markup.inline_keyboard[0][0]
    assert reveal.text == "Хто був моїм Сантою?"
    assert parse_qs(urlparse(reveal.url).query)["start"] == [game_id]

    (from_button,) = await telegram.click(1, original, "result", game_id)
    (from_link,) = await telegram.say(1, private(1), f"/start {game_id}")
    assert from_button.text == from_link.text
    assert f"Твій Санта — Учасник {santa} (@member_{santa})." in from_link.text
    assert "Книжка" not in from_link.text

    (outsider,) = await telegram.say(4, private(4), f"/start {game_id}")
    assert outsider.text == f"🎅 {GROUP.title}\nГру завершено."


async def test_pending_prompts_from_two_groups_are_independent(telegram):
    _, first = await telegram.create_game()
    _, second = await telegram.create_game(10, OTHER_GROUP)
    chat = private(1)
    (first_name,) = await telegram.say(1, chat, f"/start {first}")
    (second_name,) = await telegram.say(1, chat, f"/start {second}")
    (second_wishes,) = await telegram.say(1, chat, "Друге ім’я", reply=second_name)
    (first_wishes,) = await telegram.say(1, chat, "Перше ім’я", reply=first_name)
    await telegram.say(1, chat, "Перший подарунок", reply=first_wishes)
    await telegram.say(1, chat, "Другий подарунок", reply=second_wishes)
    first_profile = telegram.store.participant(first, 1)
    second_profile = telegram.store.participant(second, 1)
    assert (first_profile["name"], first_profile["wishes"]) == ("Перше ім’я", "Перший подарунок")
    assert (second_profile["name"], second_profile["wishes"]) == ("Друге ім’я", "Другий подарунок")


async def test_result_menu_isolated_by_group_for_same_participant(telegram):
    first_panel, first = await telegram.create_game()
    second_panel, second = await telegram.create_game(10, OTHER_GROUP)
    for game_id in (first, second):
        for user in (1, 2, 3):
            await telegram.register(game_id, user)
    await telegram.draw_with_three_members(first_panel, first)
    await telegram.draw_with_three_members(second_panel, second)
    (menu,) = await telegram.say(1, private(1), "/recipient")
    buttons = {button.text: button.callback_data for row in menu.reply_markup.inline_keyboard for button in row}
    assert buttons == {GROUP.title: f"result:{first}", OTHER_GROUP.title: f"result:{second}"}

    await telegram.click(10, first_panel, "finish", first)
    (finished,) = await telegram.click(1, menu, "result", first)
    assert "Твій Санта" in finished.text
    (remaining,) = await telegram.say(1, private(1), "/start")
    assert [row[0].callback_data for row in remaining.reply_markup.inline_keyboard] == [
        f"result:{second}", f"result:{first}"
    ]
    _, next_game = await telegram.create_game()
    assert next_game != first
    assert telegram.store.current_game(OTHER_GROUP.id)["id"] == second


async def test_cancel_closes_old_links_and_allows_new_game(telegram):
    panel, game_id = await telegram.create_game()
    await telegram.say(1, private(1), f"/start {game_id}")
    await telegram.click(10, panel, "cancel", game_id)
    assert any(
        isinstance(request, EditMessageText) and "Гру скасовано" in request.text
        for request in telegram.requests
    )
    (closed,) = await telegram.say(1, private(1), f"/start {game_id}")
    assert "реєстрацію" in closed.text.lower()
    _, next_game = await telegram.create_game()
    assert next_game != game_id
    await telegram.click(10, panel, "cancel", game_id)
    assert "недоступна" in telegram.last_alert().text
    assert telegram.store.current_game(GROUP.id)["id"] == next_game


@pytest.mark.parametrize("reason", ["blocked", "rate_limited"])
async def test_delivery_failure_does_not_lose_assignments(telegram, reason):
    panel, game_id = await telegram.create_game()
    for user in (1, 2, 3):
        await telegram.register(game_id, user)

    def is_first_recipient(method):
        return (
            isinstance(method, SendMessage)
            and method.chat_id == 1
            and "Подарунок від тебе отримає" in method.text
        )

    def failure(method):
        if reason == "blocked":
            return TelegramForbiddenError(method, "bot was blocked")
        return TelegramRetryAfter(method, "rate limited", retry_after=0)

    telegram.failures.append((is_first_recipient, failure))
    delivered = await telegram.draw_with_three_members(panel, game_id)
    assert {message.chat.id for message in delivered} == ({2, 3} if reason == "blocked" else {1, 2, 3})
    (recovered,) = await telegram.say(1, private(1), f"/start {game_id}")
    recipient = telegram.store.recipient(game_id, 1)
    assert recipient["name"] in recovered.text
    assert recipient["wishes"] in recovered.text
    assert telegram.store.game(game_id)["status"] == "drawn"


@pytest.mark.parametrize("operation", [AnswerCallbackQuery, EditMessageText])
async def test_draw_continues_when_group_update_fails(telegram, operation):
    panel, game_id = await telegram.create_game()
    for user in (1, 2, 3):
        await telegram.register(game_id, user)

    telegram.failures.append((
        lambda method: isinstance(method, operation),
        lambda method: TelegramBadRequest(method, "message no longer available"),
    ))
    messages = await telegram.draw_with_three_members(panel, game_id)
    assert {message.chat.id for message in messages} == {1, 2, 3}
    assert telegram.store.game(game_id)["status"] == "drawn"
