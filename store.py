import random
import sqlite3
from contextlib import contextmanager
from uuid import uuid4


class GameError(Exception):
    pass


class Store:
    def __init__(self, path, *, test_mode=False):
        self.minimum_participants = 2 if test_mode else 3
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS games (
                id TEXT PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                organizer_id INTEGER NOT NULL,
                budget INTEGER NOT NULL CHECK (budget > 0),
                status TEXT NOT NULL DEFAULT 'open',
                message_id INTEGER
            );
            CREATE UNIQUE INDEX IF NOT EXISTS one_current_game_per_chat
                ON games (chat_id) WHERE status IN ('open', 'drawn');
            CREATE TABLE IF NOT EXISTS budget_prompts (
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                PRIMARY KEY (chat_id, user_id)
            );
            CREATE TABLE IF NOT EXISTS start_panels (
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                PRIMARY KEY (chat_id, message_id)
            );
            CREATE TABLE IF NOT EXISTS participants (
                game_id TEXT NOT NULL REFERENCES games (id),
                user_id INTEGER NOT NULL,
                username TEXT,
                name TEXT,
                wishes TEXT,
                recipient_id INTEGER,
                PRIMARY KEY (game_id, user_id),
                UNIQUE (game_id, recipient_id),
                CHECK (recipient_id != user_id),
                FOREIGN KEY (game_id, recipient_id) REFERENCES participants (game_id, user_id)
            );
            CREATE TABLE IF NOT EXISTS prompts (
                user_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                game_id TEXT NOT NULL,
                field TEXT NOT NULL CHECK (field IN ('name', 'wishes')),
                PRIMARY KEY (user_id, message_id),
                UNIQUE (user_id, game_id, field),
                FOREIGN KEY (game_id, user_id)
                    REFERENCES participants (game_id, user_id) ON DELETE CASCADE
            );
        """)

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        with self.db:
            yield

    def game(self, game_id):
        game = self.db.execute("SELECT * FROM games WHERE id = ?", (game_id,)).fetchone()
        if game is None:
            raise GameError("Гру не знайдено.")
        return game

    def current_game(self, chat_id):
        return self.db.execute(
            "SELECT * FROM games WHERE chat_id = ? AND status IN ('open', 'drawn')",
            (chat_id,),
        ).fetchone()

    def open_games(self):
        return self.db.execute("SELECT * FROM games WHERE status = 'open'").fetchall()

    def create(self, chat_id, title, organizer_id, budget):
        with self.transaction():
            return self._create_game(chat_id, title, organizer_id, budget)

    def _create_game(self, chat_id, title, organizer_id, budget):
        if self.current_game(chat_id):
            raise GameError("У цій групі вже є гра. Команда /santa покаже її стан.")
        game_id = uuid4().hex
        self.db.execute(
            """INSERT INTO games (id, chat_id, title, organizer_id, budget)
               VALUES (?, ?, ?, ?, ?)""",
            (game_id, chat_id, title, organizer_id, budget),
        )
        self.db.execute("DELETE FROM budget_prompts WHERE chat_id = ?", (chat_id,))
        return self.game(game_id)

    def budget_prompt(self, chat_id):
        return self.db.execute(
            """SELECT user_id, message_id FROM budget_prompts
               WHERE chat_id = ? ORDER BY message_id DESC LIMIT 1""",
            (chat_id,),
        ).fetchone()

    def reserve_budget_prompt(self, chat_id, user_id):
        with self.transaction():
            if self.current_game(chat_id) or self.budget_prompt(chat_id) is not None:
                return False
            self.db.execute(
                "INSERT INTO budget_prompts (chat_id, user_id, message_id) VALUES (?, ?, 0)",
                (chat_id, user_id),
            )
            return True

    def set_budget_prompt(self, chat_id, message_id):
        self.db.execute(
            "UPDATE budget_prompts SET message_id = ? WHERE chat_id = ? AND message_id = 0",
            (message_id, chat_id),
        )

    def release_budget_prompt(self, chat_id):
        self.db.execute("DELETE FROM budget_prompts WHERE chat_id = ? AND message_id = 0", (chat_id,))

    def clear_unsent_budget_prompts(self):
        self.db.execute("DELETE FROM budget_prompts WHERE message_id = 0")

    def submit_budget(self, chat_id, title, message_id, budget):
        with self.transaction():
            prompt = self.budget_prompt(chat_id)
            if prompt is None or prompt["message_id"] != message_id:
                return None
            return self._create_game(chat_id, title, prompt["user_id"], budget)

    def remember_start_panel(self, chat_id, message_id):
        self.db.execute("INSERT INTO start_panels VALUES (?, ?)", (chat_id, message_id))

    def start_panel_ids(self, chat_id):
        return [
            row["message_id"]
            for row in self.db.execute(
                "SELECT message_id FROM start_panels WHERE chat_id = ?", (chat_id,)
            )
        ]

    def clear_start_panels(self, chat_id):
        self.db.execute("DELETE FROM start_panels WHERE chat_id = ?", (chat_id,))

    def set_panel(self, game_id, message_id):
        self.db.execute("UPDATE games SET message_id = ? WHERE id = ?", (message_id, game_id))

    def ready_users(self, game_id):
        return [
            row["user_id"]
            for row in self.db.execute(
                """SELECT user_id FROM participants
                   WHERE game_id = ? AND name IS NOT NULL AND wishes IS NOT NULL""",
                (game_id,),
            )
        ]

    def require_open(self, game_id):
        if self.game(game_id)["status"] != "open":
            raise GameError("Реєстрацію в цю гру закрито.")

    def participant(self, game_id, user_id):
        return self.db.execute(
            "SELECT * FROM participants WHERE game_id = ? AND user_id = ?",
            (game_id, user_id),
        ).fetchone()

    def join(self, game_id, user_id, username):
        with self.transaction():
            self.require_open(game_id)
            self.db.execute(
                """INSERT INTO participants (game_id, user_id, username) VALUES (?, ?, ?)
                   ON CONFLICT (game_id, user_id) DO UPDATE SET username = excluded.username""",
                (game_id, user_id, username),
            )
            return self.participant(game_id, user_id)

    def leave(self, game_id, user_id):
        with self.transaction():
            self.require_open(game_id)
            self.db.execute(
                "DELETE FROM participants WHERE game_id = ? AND user_id = ?", (game_id, user_id)
            )

    def set_prompt(self, user_id, message_id, game_id, field):
        self.db.execute(
            """INSERT OR REPLACE INTO prompts (user_id, message_id, game_id, field)
               VALUES (?, ?, ?, ?)""",
            (user_id, message_id, game_id, field),
        )

    def prompt(self, user_id, message_id):
        return self.db.execute(
            "SELECT * FROM prompts WHERE user_id = ? AND message_id = ?", (user_id, message_id)
        ).fetchone()

    def save_reply(self, user_id, message_id, value, username):
        with self.transaction():
            prompt = self.prompt(user_id, message_id)
            if prompt is None:
                raise GameError("Цей запит уже неактуальний. Відкрий гру ще раз.")
            game_id, field = prompt["game_id"], prompt["field"]
            self.require_open(game_id)
            statement = {
                "name": "UPDATE participants SET name = ?, username = ? WHERE game_id = ? AND user_id = ?",
                "wishes": "UPDATE participants SET wishes = ?, username = ? WHERE game_id = ? AND user_id = ?",
            }[field]
            self.db.execute(statement, (value, username, game_id, user_id))
            self.db.execute(
                "DELETE FROM prompts WHERE user_id = ? AND message_id = ?", (user_id, message_id)
            )
            return self.participant(game_id, user_id)

    def management_target(self, game_id, chat_id, user_id, action):
        game = self.game(game_id)
        if game["chat_id"] != chat_id or game["organizer_id"] != user_id:
            raise GameError("Ця дія доступна організатору гри в її групі.")

        required_status, next_status = {
            "draw": ("open", "drawn"),
            "cancel": ("open", "cancelled"),
            "finish": ("drawn", "finished"),
        }[action]
        if game["status"] != required_status:
            raise GameError("Ця дія вже недоступна.")
        return next_status

    def manage(self, game_id, chat_id, user_id, action, *, expected_count=None):
        with self.transaction():
            next_status = self.management_target(game_id, chat_id, user_id, action)
            givers = []
            if action == "draw":
                givers = self.ready_users(game_id)
                if expected_count is not None and len(givers) != expected_count:
                    raise GameError(
                        f"Завершили реєстрацію — {len(givers)}. "
                        f"Учасників у групі без бота — {expected_count}. "
                        "Жеребкування почнеться, коли ці числа збігатимуться."
                    )
                if len(givers) < self.minimum_participants:
                    minimum = "двоє" if self.minimum_participants == 2 else "троє"
                    raise GameError(f"Для жеребкування потрібні щонайменше {minimum} готових учасників.")
                recipients = givers.copy()
                rng = random.SystemRandom()
                while any(giver == recipient for giver, recipient in zip(givers, recipients)):
                    rng.shuffle(recipients)
                self.db.executemany(
                    "UPDATE participants SET recipient_id = ? WHERE game_id = ? AND user_id = ?",
                    [(recipient, game_id, giver) for giver, recipient in zip(givers, recipients)],
                )

            self.db.execute("UPDATE games SET status = ? WHERE id = ?", (next_status, game_id))
            self.db.execute("DELETE FROM prompts WHERE game_id = ?", (game_id,))
            return givers

    def recipient(self, game_id, giver_id):
        return self.db.execute(
            """SELECT recipient.name, recipient.username, recipient.wishes
               FROM participants AS giver JOIN participants AS recipient
               ON recipient.game_id = giver.game_id AND recipient.user_id = giver.recipient_id
               JOIN games ON games.id = giver.game_id
               WHERE giver.game_id = ? AND giver.user_id = ? AND games.status = 'drawn'""",
            (game_id, giver_id),
        ).fetchone()

    def santa(self, game_id, recipient_id):
        return self.db.execute(
            """SELECT participants.name, participants.username
               FROM participants JOIN games ON games.id = participants.game_id
               WHERE participants.game_id = ? AND participants.recipient_id = ?
               AND games.status = 'finished'""",
            (game_id, recipient_id),
        ).fetchone()

    def result_games(self, user_id):
        return self.db.execute(
            """SELECT games.* FROM games JOIN participants ON participants.game_id = games.id
               WHERE participants.user_id = ? AND participants.recipient_id IS NOT NULL
               AND games.status IN ('drawn', 'finished')
               ORDER BY games.status, games.rowid DESC""",
            (user_id,),
        ).fetchall()
