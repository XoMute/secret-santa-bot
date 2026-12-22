from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from sqlite3 import IntegrityError
from threading import Barrier

import pytest

from store import GameError, Store


GROUP = -100111
ORGANIZER = 10


@pytest.fixture
def db(tmp_path):
    store = Store(tmp_path / "santa.sqlite3")
    with closing(store.db):
        yield store


@pytest.fixture
def game(db):
    return db.create(GROUP, "Санта", ORGANIZER, 1000)["id"]


def register(db, game, user, *, ready=True):
    db.join(game, user, None)
    db.set_prompt(user, 1, game, "name")
    db.save_reply(user, 1, f"Учасник {user}", None)
    if ready:
        db.set_prompt(user, 2, game, "wishes")
        db.save_reply(user, 2, f"Побажання {user}", None)


def test_one_current_game_per_group_even_with_simultaneous_creation(db, tmp_path):
    path = tmp_path / "santa.sqlite3"
    ready = Barrier(2, timeout=5)

    def create(user):
        store = Store(path)
        with closing(store.db):
            ready.wait()
            try:
                return store.create(GROUP, "Гра", user, 1000)["id"]
            except GameError:
                return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        created = [game_id for game_id in pool.map(create, (1, 2)) if game_id]
    assert len(created) == 1
    assert db.current_game(GROUP)["id"] == created[0]
    assert db.create(-100222, "Інша група", 1, 1000)["id"] != created[0]


def test_rejoining_updates_username_without_clearing_registration(db, game):
    register(db, game, 1)
    assert db.join(game, 1, "new_username")["username"] == "new_username"
    assert db.join(game, 1, None)["username"] is None
    profile = db.participant(game, 1)
    assert profile["name"] == "Учасник 1"
    assert profile["wishes"] == "Побажання 1"
    assert db.ready_users(game) == [1]


def test_budget_prompt_survives_reopen_and_only_first_submission_creates_game(db, tmp_path):
    assert db.reserve_budget_prompt(GROUP, ORGANIZER)
    assert not db.reserve_budget_prompt(GROUP, 20)
    db.set_budget_prompt(GROUP, 100)

    reopened = Store(tmp_path / "santa.sqlite3")
    with closing(reopened.db):
        reopened.clear_unsent_budget_prompts()
        assert not reopened.reserve_budget_prompt(GROUP, 20)
        assert reopened.submit_budget(GROUP, "Санта", 101, 2000) is None
        game = reopened.submit_budget(GROUP, "Санта", 100, 1000)
        assert (game["organizer_id"], game["budget"]) == (ORGANIZER, 1000)
        assert reopened.submit_budget(GROUP, "Санта", 100, 2000) is None
        assert reopened.budget_prompt(GROUP) is None


def test_unsent_budget_prompt_can_be_retried(db):
    assert db.reserve_budget_prompt(GROUP, ORGANIZER)
    db.release_budget_prompt(GROUP)
    assert db.reserve_budget_prompt(GROUP, 20)
    db.clear_unsent_budget_prompts()
    assert db.reserve_budget_prompt(GROUP, ORGANIZER)


def test_prompt_is_private_replaced_and_consumed(db, game):
    db.join(game, 1, None)
    db.set_prompt(1, 5, game, "name")
    db.set_prompt(1, 6, game, "name")
    for user, message in [(1, 5), (2, 6)]:
        with pytest.raises(GameError, match="неактуальний"):
            db.save_reply(user, message, "Стороння відповідь", None)

    assert db.save_reply(1, 6, "Дмитро Коваль", None)["name"] == "Дмитро Коваль"
    with pytest.raises(GameError, match="неактуальний"):
        db.save_reply(1, 6, "Повторна відповідь", None)


def test_leaving_clears_profile_and_pending_prompts(db, game):
    register(db, game, 1)
    db.set_prompt(1, 3, game, "wishes")
    db.leave(game, 1)
    assert db.ready_users(game) == []
    assert db.participant(game, 1) is None
    assert db.prompt(1, 3) is None
    assert db.join(game, 1, None)["name"] is None


@pytest.mark.parametrize("ready_count", [0, 1, 2])
def test_draw_requires_three_complete_registrations(db, game, ready_count):
    for user in range(ready_count):
        register(db, game, user)
    register(db, game, 8, ready=False)
    db.join(game, 9, None)
    with pytest.raises(GameError, match="щонайменше троє"):
        db.manage(game, GROUP, ORGANIZER, "draw")
    assert db.game(game)["status"] == "open"
    assert all(db.participant(game, user)["recipient_id"] is None for user in range(ready_count))


def test_test_mode_requires_two_and_assigns_them_to_each_other(tmp_path):
    store = Store(tmp_path / "two-player-test.sqlite3", test_mode=True)
    with closing(store.db):
        game = store.create(GROUP, "Тестова гра", ORGANIZER, 1000)["id"]
        register(store, game, 1)
        register(store, game, 2, ready=False)
        with pytest.raises(GameError, match="щонайменше двоє"):
            store.manage(game, GROUP, ORGANIZER, "draw")

        register(store, game, 2)
        assert set(store.manage(game, GROUP, ORGANIZER, "draw")) == {1, 2}
        assert store.recipient(game, 1)["name"] == "Учасник 2"
        assert store.recipient(game, 2)["name"] == "Учасник 1"


@pytest.mark.parametrize("ready_count", [3, 4, 25])
def test_draw_creates_one_cycle_and_cannot_be_repeated(db, game, ready_count):
    ready = set(range(1, ready_count + 1))
    for user in ready:
        register(db, game, user)
    incomplete = ready_count + 1
    register(db, game, incomplete, ready=False)
    assert set(db.manage(game, GROUP, ORGANIZER, "draw")) == ready
    recipients = {user: db.participant(game, user)["recipient_id"] for user in ready}
    assert set(recipients.values()) == ready
    assert all(recipients[recipient] != user for user, recipient in recipients.items())
    first = min(ready)
    user = first
    visited = set()
    for _ in ready:
        assert user not in visited
        visited.add(user)
        user = recipients[user]
    assert user == first
    assert visited == ready
    assert db.recipient(game, incomplete) is None
    for user, recipient in recipients.items():
        assert db.recipient(game, user)["wishes"] == f"Побажання {recipient}"

    with pytest.raises(GameError, match="недоступна"):
        db.manage(game, GROUP, ORGANIZER, "draw")
    assert {user: db.participant(game, user)["recipient_id"] for user in ready} == recipients


def test_partial_draw_rolls_back_and_can_be_retried(db, game):
    for user in (1, 2, 3):
        register(db, game, user)
    db.set_prompt(1, 3, game, "wishes")
    db.db.executescript("""
        CREATE TRIGGER fail_after_first_assignment BEFORE UPDATE OF recipient_id ON participants
        WHEN EXISTS (SELECT 1 FROM participants WHERE recipient_id IS NOT NULL)
        BEGIN SELECT RAISE(ABORT, 'interrupted draw'); END;
    """)
    with pytest.raises(IntegrityError, match="interrupted draw"):
        db.manage(game, GROUP, ORGANIZER, "draw")
    assert all(db.participant(game, user)["recipient_id"] is None for user in (1, 2, 3))
    assert db.game(game)["status"] == "open"
    assert db.prompt(1, 3) is not None

    db.db.execute("DROP TRIGGER fail_after_first_assignment")
    assert set(db.manage(game, GROUP, ORGANIZER, "draw")) == {1, 2, 3}
    assert db.prompt(1, 3) is None


def test_two_simultaneous_draw_requests_commit_only_once(db, game, tmp_path):
    for user in (1, 2, 3):
        register(db, game, user)
    path = tmp_path / "santa.sqlite3"
    ready = Barrier(2, timeout=5)

    def draw():
        store = Store(path)
        with closing(store.db):
            ready.wait()
            try:
                return store.manage(game, GROUP, ORGANIZER, "draw")
            except GameError as error:
                assert "недоступна" in str(error)
                return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(draw)
        second = pool.submit(draw)
        results = [first.result(), second.result()]
    assert results.count(None) == 1
    assert set(next(result for result in results if result is not None)) == {1, 2, 3}
    assert db.game(game)["status"] == "drawn"


@pytest.mark.parametrize("action", ["draw", "cancel", "finish"])
@pytest.mark.parametrize(("chat", "user"), [(GROUP, 11), (-100222, ORGANIZER)])
def test_only_organizer_in_original_group_can_manage_game(db, game, action, chat, user):
    with pytest.raises(GameError, match="організатору"):
        db.manage(game, chat, user, action)
    assert db.game(game)["status"] == "open"


def test_lifecycle_blocks_invalid_transitions_and_reopens_slot(db, game):
    with pytest.raises(GameError, match="недоступна"):
        db.manage(game, GROUP, ORGANIZER, "finish")

    for user in (1, 2, 3):
        register(db, game, user)
    db.manage(game, GROUP, ORGANIZER, "draw")
    assert db.santa(game, 1) is None
    with pytest.raises(GameError, match="вже є гра"):
        db.create(GROUP, "Зайва гра", 2, 500)
    with pytest.raises(GameError, match="недоступна"):
        db.manage(game, GROUP, ORGANIZER, "cancel")
    with pytest.raises(GameError, match="закрито"):
        db.join(game, 4, None)
    with pytest.raises(GameError, match="закрито"):
        db.leave(game, 1)

    db.manage(game, GROUP, ORGANIZER, "finish")
    assert db.game(game)["status"] == "finished"
    assert db.recipient(game, 1) is None
    assert db.santa(game, 1) is not None
    assert db.santa(game, 4) is None
    assert [row["id"] for row in db.result_games(1)] == [game]

    new_game = db.create(GROUP, "Нова гра", 2, 500)["id"]
    db.join(new_game, 2, None)
    db.set_prompt(2, 3, new_game, "name")
    db.manage(new_game, GROUP, 2, "cancel")
    assert db.prompt(2, 3) is None
    assert db.current_game(GROUP) is None
    assert db.game(new_game)["status"] == "cancelled"


def test_pending_reply_and_draw_survive_database_reopen(db, game, tmp_path):
    for user in (1, 2):
        register(db, game, user)
    register(db, game, 3, ready=False)
    db.set_prompt(3, 3, game, "wishes")
    path = tmp_path / "santa.sqlite3"

    reopened = Store(path)
    with closing(reopened.db):
        reopened.save_reply(3, 3, "Побажання 3", None)
        reopened.manage(game, GROUP, ORGANIZER, "draw")
        recipients = [dict(reopened.recipient(game, user)) for user in (1, 2, 3)]

    reopened = Store(path)
    with closing(reopened.db):
        assert reopened.game(game)["status"] == "drawn"
        assert [dict(reopened.recipient(game, user)) for user in (1, 2, 3)] == recipients
