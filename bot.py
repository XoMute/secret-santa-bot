import asyncio
import logging
import os
import re
from contextlib import suppress

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
)
from aiogram.utils.deep_linking import create_start_link

from store import GameError, Store


log = logging.getLogger(__name__)
router = Router()
GROUPS = {ChatType.GROUP, ChatType.SUPERGROUP}
GAME_ID = r"[0-9a-f]{32}"
START_GAME = "Запрягай оленів"
START_PANEL_TEXT = "Готові до Секретного Санти?"
BUDGET_QUESTION = "Який бюджет? Цілим числом, в гривнях"
WAITING_FOR_BUDGET = "Олені вже полетіли. Відповідай на «Який бюджет?»."


def keyboard(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[list(row) for row in rows])


START_PANEL_MARKUP = keyboard([InlineKeyboardButton(text=START_GAME, callback_data="start_game")])


def button(label, action, game_id):
    return InlineKeyboardButton(text=label, callback_data=f"{action}:{game_id}")


async def panel(bot, store, game):
    status = game["status"]
    game_id = game["id"]
    header = f"🎅 Секретний Санта\nБюджет до {game['budget']} грн."
    if status == "open":
        try:
            expected = await bot.get_chat_member_count(game["chat_id"]) - 1
        except TelegramAPIError as error:
            log.warning("Could not check member count in chat %s: %s", game["chat_id"], error)
            expected = None
        ready = len(store.ready_users(game_id))
        progress = f"Готових учасників — {ready}"
        if expected is not None:
            progress += f" з {expected}"
        link = await create_start_link(bot, game_id)
        return (
            f"{header}\n{progress}",
            keyboard(
                [InlineKeyboardButton(text="Долучитися", url=link)],
                [button("Провести жеребкування", "draw", game_id)],
                [button("Скасувати гру", "cancel", game_id)],
            ),
        )
    if status == "drawn":
        link = await create_start_link(bot, game_id)
        return (
            f"{header}\nЖеребкування відбулося.",
            keyboard(
                [InlineKeyboardButton(text="Мій отримувач", url=link)],
                [button("Завершити гру", "finish", game_id)],
            ),
        )
    if status == "finished":
        link = await create_start_link(bot, game_id)
        return f"{header}\nГру завершено.", keyboard(
            [InlineKeyboardButton(text="Хто був моїм Сантою?", url=link)]
        )
    return f"{header}\nГру скасовано.", None


async def refresh_panel(bot, store, game_id):
    game = store.game(game_id)
    if game["message_id"] is None:
        return
    try:
        text, markup = await panel(bot, store, game)
        if store.game(game_id)["status"] != game["status"]:
            return
        await bot.edit_message_text(
            chat_id=game["chat_id"], message_id=game["message_id"], text=text, reply_markup=markup
        )
    except TelegramBadRequest as error:
        if "message is not modified" not in error.message.lower():
            log.warning("Could not update group panel for game %s: %s", game_id, error)
    except TelegramAPIError as error:
        log.warning("Could not update group panel for game %s: %s", game_id, error)


async def ask_field(bot, store, user_id, game_id, field):
    game = store.game(game_id)
    question = {
        "name": "Ти хто? Давай своє імʼя. Якщо Дмитро — то і прізвище не забудь.",
        "wishes": (
            "Що хочеш від Санти? Давай тільки без вина, його вистачить.\n"
            "Маєш посилання? Кидай одразу його.\n"
            f"Бюджет подарунка — до {game['budget']} грн."
        ),
    }[field]
    prompt = await bot.send_message(
        user_id, f"🎅 {game['title']}\n{question}", reply_markup=ForceReply()
    )
    store.set_prompt(user_id, prompt.message_id, game_id, field)


async def show_registration(bot, store, participant, *, wishes_saved=False):
    game_id = participant["game_id"]
    user_id = participant["user_id"]
    if participant["name"] is None:
        await ask_field(bot, store, user_id, game_id, "name")
    elif participant["wishes"] is None:
        await ask_field(bot, store, user_id, game_id, "wishes")
    else:
        game = store.game(game_id)
        text = (
            "На цьому дякую, бігом вертайся в чат!"
            if wishes_saved
            else f"Твою участь у грі «{game['title']}» підтверджено. Побажання збережено."
        )
        await bot.send_message(
            user_id,
            text,
            reply_markup=keyboard(
                [button("Змінити ім’я", "name", game_id)],
                [button("Змінити побажання", "wishes", game_id)],
                [button("Вийти з гри", "leave", game_id)],
            ),
        )


def display_name(participant):
    name = participant["name"]
    if participant["username"]:
        name += f" (@{participant['username']})"
    return name


async def send_result(bot, store, game_id, user_id):
    game = store.game(game_id)
    if game["status"] == "finished":
        santa = store.santa(game_id, user_id)
        text = f"🎅 {game['title']}\nГру завершено."
        if santa is not None:
            text += f"\nТвій Санта — {display_name(santa)}."
        await bot.send_message(user_id, text)
        return

    recipient = store.recipient(game_id, user_id)
    if recipient is None:
        raise GameError("Для Тебе немає результату в цій грі.")
    await bot.send_message(
        user_id,
        f"🎅 {game['title']}\nПодарунок від тебе отримає {display_name(recipient)}.\n"
        f"Бюджет до {game['budget']} грн.\n\nПобажання:\n{recipient['wishes']}",
        reply_markup=keyboard([button("Мій отримувач", "result", game_id)]),
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


async def publish_panel(message, bot, store, game):
    text, markup = await panel(bot, store, game)
    posted = await message.answer(text, reply_markup=markup)
    store.set_panel(game["id"], posted.message_id)


@router.message(F.chat.type.in_(GROUPS), Command("santa"))
@router.message(F.chat.type.in_(GROUPS), CommandStart())
async def group_command(message: Message, command: CommandObject, bot: Bot, store: Store):
    if command.command == "start" and command.args is not None:
        return
    game = store.current_game(message.chat.id)
    if game is not None:
        await publish_panel(message, bot, store, game)
    elif store.budget_prompt(message.chat.id) is not None:
        await message.answer(WAITING_FOR_BUDGET)
    else:
        start_panel = await message.answer(START_PANEL_TEXT, reply_markup=START_PANEL_MARKUP)
        store.remember_start_panel(message.chat.id, start_panel.message_id)


async def edit_start_panels(bot, chat_id, panel_ids, text, markup=None):
    for message_id in panel_ids:
        try:
            await bot.edit_message_text(
                chat_id=chat_id, message_id=message_id, text=text, reply_markup=markup
            )
        except TelegramAPIError as error:
            log.warning("Could not update start panel in chat %s: %s", chat_id, error)


async def ask_budget(message, user, bot, store, *, clicked=False):
    chat_id = message.chat.id
    game = store.current_game(chat_id)
    if game is not None:
        await publish_panel(message, bot, store, game)
        return
    if not store.reserve_budget_prompt(chat_id, user.id):
        raise GameError(WAITING_FOR_BUDGET)

    panel_ids = set(store.start_panel_ids(chat_id))
    if clicked:
        panel_ids.add(message.message_id)
    await edit_start_panels(bot, chat_id, panel_ids, "Олені полетіли 🦌")

    try:
        prompt = await message.answer(BUDGET_QUESTION, reply_markup=ForceReply())
    except TelegramAPIError:
        store.release_budget_prompt(chat_id)
        await edit_start_panels(bot, chat_id, panel_ids, START_PANEL_TEXT, START_PANEL_MARKUP)
        raise
    store.set_budget_prompt(chat_id, prompt.message_id)
    store.clear_start_panels(chat_id)


@router.message(F.chat.type.in_(GROUPS), F.text.regexp(r"(?i)^\s*запрягай\s+оленів[.!\s]*$"))
async def start_game_phrase(message: Message, bot: Bot, store: Store):
    if message.sender_chat or message.from_user is None:
        await message.reply("Щоб почати гру, напиши від свого імені.")
        return
    try:
        await ask_budget(message, message.from_user, bot, store)
    except GameError as error:
        await message.reply(str(error))


@router.callback_query(F.data == "start_game")
async def start_game_button(callback: CallbackQuery, bot: Bot, store: Store):
    if not isinstance(callback.message, Message) or callback.message.chat.type not in GROUPS:
        await callback.answer("Почни гру в групі.", show_alert=True)
        return
    try:
        await ask_budget(callback.message, callback.from_user, bot, store, clicked=True)
    except GameError as error:
        await callback.answer(str(error), show_alert=True)
    else:
        await callback.answer()


@router.message(F.chat.type.in_(GROUPS), F.reply_to_message)
async def budget_reply(message: Message, bot: Bot, store: Store):
    chat_id = message.chat.id
    prompt_id = message.reply_to_message.message_id
    prompt = store.budget_prompt(chat_id)
    if prompt is None or prompt["message_id"] != prompt_id:
        return
    budget = (message.text or "").strip()
    if not re.fullmatch(r"[0-9]{1,12}", budget) or int(budget) == 0:
        await message.reply("Відповідай на запит бюджету додатним цілим числом, наприклад 1000.")
        return
    game = store.submit_budget(chat_id, message.chat.title, prompt_id, int(budget))
    if game is not None:
        await publish_panel(message, bot, store, game)


@router.message(F.chat.type == ChatType.PRIVATE, CommandStart())
async def private_start(message: Message, command: CommandObject, bot: Bot, store: Store):
    user = message.from_user
    game_id = command.args
    try:
        if game_id is None:
            await list_results(message, store)
        elif not re.fullmatch(GAME_ID, game_id):
            raise GameError("Посилання на гру недійсне.")
        elif store.game(game_id)["status"] in {"drawn", "finished"}:
            await send_result(bot, store, game_id, user.id)
        else:
            participant = store.join(game_id, user.id, user.username)
            await show_registration(bot, store, participant)
    except GameError as error:
        await message.answer(str(error))


@router.message(F.chat.type == ChatType.PRIVATE, Command("recipient"))
async def list_results(message: Message, store: Store):
    games = store.result_games(message.from_user.id)
    if not games:
        await message.answer("Щоб долучитися до гри, відкрий посилання з її оголошення.")
        return
    rows = [
        [button(
            game["title"][:50] + (" · завершено" if game["status"] == "finished" else ""),
            "result",
            game["id"],
        )]
        for game in games
    ]
    await message.answer("Обери гру, щоб переглянути результат.", reply_markup=keyboard(*rows))


@router.message(F.chat.type == ChatType.PRIVATE, F.reply_to_message)
async def registration_reply(message: Message, bot: Bot, store: Store):
    user = message.from_user
    reply_id = message.reply_to_message.message_id
    prompt = store.prompt(user.id, reply_id)
    if prompt is None:
        if message.reply_to_message.from_user and message.reply_to_message.from_user.id == bot.id:
            await message.answer("Цей запит уже неактуальний. Відкрий гру ще раз.")
        return

    field = prompt["field"]
    limit = 120 if field == "name" else 3000
    value = (message.text or "").strip()
    if not value or len(value) > limit or (field == "name" and "\n" in value):
        hint = "Напиши ім’я одним рядком" if field == "name" else "Напиши побажання текстом"
        await message.answer(f"{hint} до {limit} символів у відповіді на запит бота.")
        return

    game_id = prompt["game_id"]
    was_ready = store.participant(game_id, user.id)["wishes"] is not None
    try:
        participant = store.save_reply(user.id, reply_id, value, user.username)
    except GameError as error:
        await message.answer(str(error))
        return
    newly_ready = not was_ready and participant["wishes"] is not None
    try:
        await show_registration(bot, store, participant, wishes_saved=field == "wishes")
    finally:
        if newly_ready and not await draw_if_ready(bot, store, store.game(game_id)):
            await refresh_panel(bot, store, game_id)


async def draw_game(bot, store, game_id, chat_id, organizer_id):
    store.management_target(game_id, chat_id, organizer_id, "draw")
    expected_count = await bot.get_chat_member_count(chat_id) - 1
    return store.manage(game_id, chat_id, organizer_id, "draw", expected_count=expected_count)


async def publish_game_update(bot, store, game_id, givers):
    await refresh_panel(bot, store, game_id)
    for user_id in givers:
        try:
            try:
                await send_result(bot, store, game_id, user_id)
            except TelegramRetryAfter as error:
                await asyncio.sleep(error.retry_after)
                await send_result(bot, store, game_id, user_id)
        except TelegramAPIError:
            log.warning("Could not deliver a private result for game %s", game_id)


async def draw_if_ready(bot, store, game):
    game_id = game["id"]
    if game["status"] != "open" or len(store.ready_users(game_id)) < store.minimum_participants:
        return False
    try:
        givers = await draw_game(bot, store, game_id, game["chat_id"], game["organizer_id"])
    except GameError:
        return False
    except TelegramAPIError as error:
        log.warning("Could not check member count in chat %s: %s", game["chat_id"], error)
        return False
    await publish_game_update(bot, store, game_id, givers)
    return True


@router.message(F.chat.type.in_(GROUPS), F.new_chat_members | F.left_chat_member)
async def group_members_changed(message: Message, bot: Bot, store: Store):
    game = store.current_game(message.chat.id)
    if game is not None and game["status"] == "open" and not await draw_if_ready(bot, store, game):
        await refresh_panel(bot, store, game["id"])


async def check_open_games(bot, store, *, refresh_pending=False):
    for game in store.open_games():
        if not await draw_if_ready(bot, store, game) and refresh_pending:
            await refresh_panel(bot, store, game["id"])


async def retry_automatic_draws(bot, store):
    await check_open_games(bot, store, refresh_pending=True)
    while True:
        await asyncio.sleep(60)
        await check_open_games(bot, store)


@router.callback_query(F.data.regexp(rf"^(draw|cancel|finish):{GAME_ID}$"))
async def manage_game(callback: CallbackQuery, bot: Bot, store: Store):
    action, game_id = callback.data.split(":")
    if callback.message is None or callback.message.chat.type not in GROUPS:
        await callback.answer("Керуй грою в її групі.", show_alert=True)
        return
    chat_id = callback.message.chat.id
    organizer_id = callback.from_user.id
    try:
        if action == "draw":
            givers = await draw_game(bot, store, game_id, chat_id, organizer_id)
        else:
            givers = store.manage(game_id, chat_id, organizer_id, action)
    except GameError as error:
        await callback.answer(str(error), show_alert=True)
        return
    except TelegramAPIError as error:
        log.warning("Could not check member count in chat %s: %s", chat_id, error)
        await callback.answer("Не вдалося перевірити кількість учасників у групі. Спробуй ще раз.", show_alert=True)
        return
    try:
        await callback.answer()
    except TelegramAPIError as error:
        log.warning("Could not acknowledge game action for %s: %s", game_id, error)
    await publish_game_update(bot, store, game_id, givers)


@router.callback_query(F.data.regexp(rf"^(name|wishes|leave|result):{GAME_ID}$"))
async def private_action(callback: CallbackQuery, bot: Bot, store: Store):
    action, game_id = callback.data.split(":")
    if callback.message is None or callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer("Відкрий гру в приватному чаті з ботом.", show_alert=True)
        return
    user_id = callback.from_user.id
    try:
        if action == "result":
            await send_result(bot, store, game_id, user_id)
        else:
            store.require_open(game_id)
            if store.participant(game_id, user_id) is None:
                raise GameError("Щоб продовжити, відкрий посилання на вступ до гри.")
            if action == "leave":
                store.leave(game_id, user_id)
                await bot.send_message(user_id, "Твою участь у грі скасовано.")
                await refresh_panel(bot, store, game_id)
            else:
                await ask_field(bot, store, user_id, game_id, action)
    except GameError as error:
        await callback.answer(str(error), show_alert=True)
        return
    await callback.answer()


async def main():
    token = os.environ.get("BOT_TOKEN")
    if not token:
        raise SystemExit("Встанови змінну середовища BOT_TOKEN.")
    logging.basicConfig(level=logging.INFO)
    store = Store(
        os.environ.get("BOT_DB_PATH", "santa.sqlite3"),
        test_mode=os.environ.get("BOT_TEST_MODE") == "1",
    )
    store.clear_unsent_budget_prompts()
    dispatcher = Dispatcher()
    dispatcher.include_router(router)
    try:
        async with Bot(token) as bot:
            retry_task = asyncio.create_task(retry_automatic_draws(bot, store))
            try:
                await dispatcher.start_polling(
                    bot, store=store, handle_as_tasks=False, close_bot_session=False
                )
            finally:
                retry_task.cancel()
                with suppress(asyncio.CancelledError):
                    await retry_task
    finally:
        store.db.close()


if __name__ == "__main__":
    asyncio.run(main())
