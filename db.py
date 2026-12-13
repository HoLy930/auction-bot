"""Хранилище бота-аукциона на SQLite.

Все операции синхронные и короткие. Ставки проходят в одной транзакции
(BEGIN IMMEDIATE), поэтому две одновременные ставки не смешаются.
Время хранится как unix-время в секундах (UTC).
"""
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    first_name TEXT,
    strikes INTEGER NOT NULL DEFAULT 0,
    banned INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS lots(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    seller_id INTEGER NOT NULL,
    kind TEXT NOT NULL,              -- channel | bot
    ref TEXT NOT NULL,               -- @username канала или бота
    title TEXT NOT NULL,
    topic TEXT NOT NULL,
    audience TEXT NOT NULL,          -- подписчики / пользователи
    extra TEXT,                      -- охват, активные за 30 дней и т.п.
    description TEXT NOT NULL,
    start_price INTEGER NOT NULL,
    step INTEGER NOT NULL,
    duration_h INTEGER NOT NULL,
    photo_id TEXT,
    verify_code TEXT NOT NULL,
    verified INTEGER NOT NULL DEFAULT 0,
    mode TEXT NOT NULL DEFAULT 'auction',  -- auction | fixed (продажа по цене)
    currency TEXT NOT NULL DEFAULT '',     -- ₽ | TON | ⭐ | $ (пусто = валюта по умолчанию)
    status TEXT NOT NULL DEFAULT 'draft',
    -- draft | pending | active | sold | no_bids | rejected | cancelled
    channel_msg_id INTEGER,
    start_time INTEGER,
    end_time INTEGER,
    current_price INTEGER,
    current_bidder INTEGER,
    bids_count INTEGER NOT NULL DEFAULT 0,
    winner_id INTEGER,
    final_price INTEGER,
    followup_at INTEGER,
    followup_sent INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS bids(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lot_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    amount INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bids_lot ON bids(lot_id);
CREATE TABLE IF NOT EXISTS deals(
    lot_id INTEGER PRIMARY KEY,
    seller_result TEXT,              -- ok | miss
    buyer_result TEXT
);
CREATE TABLE IF NOT EXISTS ratings(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lot_id INTEGER NOT NULL,
    rater_id INTEGER NOT NULL,
    ratee_id INTEGER NOT NULL,
    ratee_role TEXT NOT NULL,        -- seller | buyer: в какой роли оценивают
    score INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    UNIQUE(lot_id, rater_id)
);
CREATE INDEX IF NOT EXISTS idx_ratings_ratee ON ratings(ratee_id, ratee_role);
"""

LOT_FIELDS = {
    "title", "topic", "audience", "extra", "description", "photo_id",
    "verified", "status", "channel_msg_id", "start_time", "end_time",
    "current_price", "followup_at", "followup_sent",
}


class DB:
    def __init__(self, path: str):
        self.conn = sqlite3.connect(path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(lots)")}
        # миграции для баз, созданных до появления новых полей
        if "mode" not in cols:
            self.conn.execute("ALTER TABLE lots ADD COLUMN mode TEXT NOT NULL DEFAULT 'auction'")
        if "currency" not in cols:
            self.conn.execute("ALTER TABLE lots ADD COLUMN currency TEXT NOT NULL DEFAULT ''")
        # lower() в SQLite не понимает кириллицу, поэтому свой вариант для поиска по названию
        self.conn.create_function("py_lower", 1, lambda v: v.lower() if isinstance(v, str) else v)

    # ---------- вспомогательное ----------
    def _one(self, sql, args=()):
        row = self.conn.execute(sql, args).fetchone()
        return dict(row) if row else None

    def _all(self, sql, args=()):
        return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    # ---------- пользователи ----------
    def upsert_user(self, user_id, username, first_name, now):
        self.conn.execute(
            "INSERT INTO users(user_id, username, first_name, created_at) VALUES(?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, "
            "first_name=excluded.first_name",
            (user_id, username, first_name, now),
        )

    def get_user(self, user_id):
        return self._one("SELECT * FROM users WHERE user_id=?", (user_id,))

    def set_ban(self, user_id, flag: bool):
        self.conn.execute("UPDATE users SET banned=? WHERE user_id=?", (1 if flag else 0, user_id))

    def add_strike(self, user_id) -> int:
        self.conn.execute("UPDATE users SET strikes=strikes+1 WHERE user_id=?", (user_id,))
        u = self.get_user(user_id)
        return u["strikes"] if u else 0

    # ---------- лоты ----------
    def create_lot(self, now, **f) -> int:
        cur = self.conn.execute(
            "INSERT INTO lots(seller_id, kind, ref, title, topic, audience, extra, description, "
            "start_price, step, duration_h, photo_id, verify_code, mode, currency, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (f["seller_id"], f["kind"], f["ref"], f["title"], f["topic"], f["audience"],
             f.get("extra"), f["description"], f["start_price"], f["step"], f["duration_h"],
             f.get("photo_id"), f["verify_code"], f.get("mode", "auction"),
             f.get("currency", ""), now),
        )
        return cur.lastrowid

    def get_lot(self, lot_id):
        return self._one("SELECT * FROM lots WHERE id=?", (lot_id,))

    def update_lot(self, lot_id, **fields):
        bad = set(fields) - LOT_FIELDS
        if bad:
            raise ValueError(f"Нельзя менять поля: {bad}")
        if not fields:
            return
        sets = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE lots SET {sets} WHERE id=?", (*fields.values(), lot_id))

    def delete_draft(self, lot_id):
        self.conn.execute("DELETE FROM lots WHERE id=? AND status='draft'", (lot_id,))

    def user_lots(self, user_id, limit=15):
        return self._all(
            "SELECT * FROM lots WHERE seller_id=? ORDER BY id DESC LIMIT ?", (user_id, limit))

    def count_open_lots(self, user_id) -> int:
        row = self._one(
            "SELECT COUNT(*) AS n FROM lots WHERE seller_id=? AND status IN ('pending','active')",
            (user_id,))
        return row["n"]

    def ref_in_use(self, ref) -> bool:
        row = self._one(
            "SELECT id FROM lots WHERE lower(ref)=lower(?) AND status IN ('pending','active')",
            (ref,))
        return row is not None

    def active_lots(self):
        return self._all("SELECT * FROM lots WHERE status='active' ORDER BY end_time")

    # ---------- ставки ----------
    def next_bid_amount(self, lot) -> int:
        return lot["start_price"] if lot["bids_count"] == 0 else lot["current_price"] + lot["step"]

    def place_bid(self, lot_id, user_id, now, snipe_seconds):
        """Минимальная допустимая ставка. Возвращает dict со статусом:
        ok | closed | own | leading."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            lot = self._one("SELECT * FROM lots WHERE id=?", (lot_id,))
            if (not lot or lot["status"] != "active" or lot["end_time"] <= now
                    or lot["mode"] != "auction"):
                self.conn.execute("ROLLBACK")
                return {"status": "closed"}
            if lot["seller_id"] == user_id:
                self.conn.execute("ROLLBACK")
                return {"status": "own"}
            if lot["current_bidder"] == user_id:
                self.conn.execute("ROLLBACK")
                return {"status": "leading"}
            amount = self.next_bid_amount(lot)
            prev = lot["current_bidder"]
            end_time, extended = lot["end_time"], False
            if end_time - now <= snipe_seconds:
                end_time, extended = now + snipe_seconds, True
            self.conn.execute(
                "INSERT INTO bids(lot_id, user_id, amount, created_at) VALUES(?,?,?,?)",
                (lot_id, user_id, amount, now))
            self.conn.execute(
                "UPDATE lots SET current_price=?, current_bidder=?, bids_count=bids_count+1, "
                "end_time=? WHERE id=?",
                (amount, user_id, end_time, lot_id))
            self.conn.execute("COMMIT")
            return {"status": "ok", "amount": amount, "extended": extended, "prev_bidder": prev}
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def count_bidders(self, lot_id) -> int:
        return self._one(
            "SELECT COUNT(DISTINCT user_id) AS n FROM bids WHERE lot_id=?", (lot_id,))["n"]

    # ---------- поиск и каталог ----------
    def search_lots(self, topic=None, kind=None, mode=None, limit=5, offset=0, q=None):
        where, args = ["status='active'"], []
        if q:
            like = "%" + q.lower().replace("%", "").replace("_", "").strip() + "%"
            where.append("(py_lower(title) LIKE ? OR py_lower(topic) LIKE ? OR py_lower(ref) LIKE ?)")
            args += [like, like, like]
        if topic:
            where.append("topic=?")
            args.append(topic)
        if kind:
            where.append("kind=?")
            args.append(kind)
        if mode:
            where.append("mode=?")
            args.append(mode)
        w = " AND ".join(where)
        total = self._one(f"SELECT COUNT(*) AS n FROM lots WHERE {w}", tuple(args))["n"]
        rows = self._all(f"SELECT * FROM lots WHERE {w} ORDER BY end_time LIMIT ? OFFSET ?",
                         (*args, limit, offset))
        return rows, total

    def topic_counts(self):
        rows = self._all("SELECT topic, COUNT(*) AS n FROM lots WHERE status='active' GROUP BY topic")
        return {r["topic"]: r["n"] for r in rows}

    # ---------- покупка по фиксированной цене ----------
    def buy_now(self, lot_id, user_id, now, contact_seconds):
        """Первый подтвердивший покупку становится покупателем. ok | closed | own."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            lot = self._one("SELECT * FROM lots WHERE id=?", (lot_id,))
            if (not lot or lot["status"] != "active" or lot["mode"] != "fixed"
                    or lot["end_time"] <= now):
                self.conn.execute("ROLLBACK")
                return {"status": "closed"}
            if lot["seller_id"] == user_id:
                self.conn.execute("ROLLBACK")
                return {"status": "own"}
            self.conn.execute(
                "UPDATE lots SET status='sold', winner_id=?, current_bidder=?, "
                "final_price=start_price, current_price=start_price, followup_at=? WHERE id=?",
                (user_id, user_id, now + contact_seconds, lot_id))
            self.conn.execute("INSERT OR IGNORE INTO deals(lot_id) VALUES(?)", (lot_id,))
            self.conn.execute("COMMIT")
            return {"status": "ok"}
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def users_since(self, ts) -> int:
        return self._one("SELECT COUNT(*) AS n FROM users WHERE created_at>=?", (ts,))["n"]

    # ---------- завершение торгов ----------
    def due_lots(self, now):
        return self._all(
            "SELECT * FROM lots WHERE status='active' AND end_time<=?", (now,))

    def close_lot(self, lot_id, now, contact_seconds):
        """Закрывает лот один раз. Возвращает обновлённый лот или None."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            lot = self._one("SELECT * FROM lots WHERE id=?", (lot_id,))
            if not lot or lot["status"] != "active" or lot["end_time"] > now:
                self.conn.execute("ROLLBACK")
                return None
            if lot["bids_count"] > 0:
                self.conn.execute(
                    "UPDATE lots SET status='sold', winner_id=current_bidder, "
                    "final_price=current_price, followup_at=? WHERE id=?",
                    (now + contact_seconds, lot_id))
                self.conn.execute("INSERT OR IGNORE INTO deals(lot_id) VALUES(?)", (lot_id,))
            else:
                self.conn.execute("UPDATE lots SET status='no_bids' WHERE id=?", (lot_id,))
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        return self.get_lot(lot_id)

    # ---------- итоги сделок ----------
    def followup_due(self, now):
        return self._all(
            "SELECT * FROM lots WHERE status='sold' AND followup_sent=0 AND followup_at<=?",
            (now,))

    def get_deal(self, lot_id):
        return self._one("SELECT * FROM deals WHERE lot_id=?", (lot_id,))

    def set_result(self, lot_id, role, value) -> bool:
        """role: seller | buyer. False, если эта сторона уже отвечала."""
        col = "seller_result" if role == "seller" else "buyer_result"
        self.conn.execute("INSERT OR IGNORE INTO deals(lot_id) VALUES(?)", (lot_id,))
        cur = self.conn.execute(
            f"UPDATE deals SET {col}=? WHERE lot_id=? AND {col} IS NULL", (value, lot_id))
        return cur.rowcount == 1

    # ---------- рейтинг ----------
    def add_rating(self, lot_id, rater_id, ratee_id, ratee_role, score, now) -> bool:
        """Одна оценка от каждой стороны за сделку. False, если уже оценивали."""
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO ratings(lot_id, rater_id, ratee_id, ratee_role, score, created_at) "
            "VALUES(?,?,?,?,?,?)", (lot_id, rater_id, ratee_id, ratee_role, score, now))
        return cur.rowcount == 1

    def user_stats(self, user_id) -> dict:
        """Успешной считается сделка, которую подтвердили обе стороны."""
        both_ok = "d.seller_result='ok' AND d.buyer_result='ok'"
        seller_deals = self._one(
            f"SELECT COUNT(*) AS n FROM lots l JOIN deals d ON d.lot_id=l.id "
            f"WHERE l.seller_id=? AND l.status='sold' AND {both_ok}", (user_id,))["n"]
        buyer_deals = self._one(
            f"SELECT COUNT(*) AS n FROM lots l JOIN deals d ON d.lot_id=l.id "
            f"WHERE l.winner_id=? AND l.status='sold' AND {both_ok}", (user_id,))["n"]
        out = {"seller_deals": seller_deals, "buyer_deals": buyer_deals}
        for role in ("seller", "buyer"):
            r = self._one("SELECT AVG(score) AS a, COUNT(*) AS n FROM ratings "
                          "WHERE ratee_id=? AND ratee_role=?", (user_id, role))
            out[f"{role}_avg"], out[f"{role}_n"] = r["a"], r["n"]
        u = self.get_user(user_id)
        out["strikes"] = u["strikes"] if u else 0
        return out

    def find_user(self, username):
        return self._one("SELECT * FROM users WHERE lower(username)=lower(?)", (username.lstrip("@"),))

    def active_lots_of(self, seller_id):
        return self._all("SELECT * FROM lots WHERE seller_id=? AND status='active'", (seller_id,))

    # ---------- статистика ----------
    def stats(self):
        return {
            "users": self._one("SELECT COUNT(*) AS n FROM users")["n"],
            "active": self._one("SELECT COUNT(*) AS n FROM lots WHERE status='active'")["n"],
            "pending": self._one("SELECT COUNT(*) AS n FROM lots WHERE status='pending'")["n"],
            "sold": self._one("SELECT COUNT(*) AS n FROM lots WHERE status='sold'")["n"],
            "no_bids": self._one("SELECT COUNT(*) AS n FROM lots WHERE status='no_bids'")["n"],
            "bids": self._one("SELECT COUNT(*) AS n FROM bids")["n"],
        }
