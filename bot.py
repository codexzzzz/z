import os
import random
import asyncpg
from typing import Optional, Dict, Any

pool: Optional[asyncpg.Pool] = None


def get_db_url() -> str:
    url = os.getenv("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError("Переменная окружения DATABASE_URL не задана!")
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql://", 1)
    return url


async def init_db() -> None:
    global pool
    pool = await asyncpg.create_pool(dsn=get_db_url(), min_size=1, max_size=10)
    async with pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS bot_users (
                user_id BIGINT PRIMARY KEY,
                is_authenticated BOOLEAN NOT NULL DEFAULT FALSE,
                auto_delete_seconds INTEGER NOT NULL DEFAULT 0,
                delete_user_messages BOOLEAN NOT NULL DEFAULT FALSE,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS stored_photos (
                id SERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                file_name TEXT NOT NULL,
                caption TEXT,
                file_size INTEGER NOT NULL,
                is_document BOOLEAN NOT NULL DEFAULT FALSE,
                image_data BYTEA NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_stored_photos_user_id
            ON stored_photos(user_id, id DESC);
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS photo_shares (
                code VARCHAR(5) PRIMARY KEY,
                photo_id INTEGER NOT NULL REFERENCES stored_photos(id) ON DELETE CASCADE,
                owner_id BIGINT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_photo_shares_photo_id
            ON photo_shares(photo_id);
        """)


async def close_db() -> None:
    if pool:
        await pool.close()


async def get_user(user_id: int) -> Dict[str, Any]:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT user_id, is_authenticated, auto_delete_seconds, delete_user_messages "
            "FROM bot_users WHERE user_id = $1",
            user_id,
        )
        if not row:
            row = await conn.fetchrow(
                "INSERT INTO bot_users (user_id) VALUES ($1) "
                "RETURNING user_id, is_authenticated, auto_delete_seconds, delete_user_messages",
                user_id,
            )
        return dict(row)


async def set_user_authenticated(user_id: int, status: bool) -> None:
    await get_user(user_id)
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE bot_users SET is_authenticated = $1, updated_at = NOW() WHERE user_id = $2",
            status,
            user_id,
        )


async def set_auto_delete_seconds(user_id: int, seconds: int) -> None:
    await get_user(user_id)
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE bot_users SET auto_delete_seconds = $1, updated_at = NOW() WHERE user_id = $2",
            max(0, seconds),
            user_id,
        )


async def toggle_delete_user_messages(user_id: int) -> bool:
    user = await get_user(user_id)
    new_val = not user["delete_user_messages"]
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE bot_users SET delete_user_messages = $1, updated_at = NOW() WHERE user_id = $2",
            new_val,
            user_id,
        )
    return new_val


async def save_photo(
    user_id: int,
    file_name: str,
    caption: Optional[str],
    file_size: int,
    is_document: bool,
    image_data: bytes,
) -> int:
    async with pool.acquire() as conn:
        photo_id = await conn.fetchval(
            """
            INSERT INTO stored_photos (user_id, file_name, caption, file_size, is_document, image_data)
            VALUES ($1, $2, $3, $4, $5, $6)
            RETURNING id
            """,
            user_id,
            file_name,
            caption,
            file_size,
            is_document,
            image_data,
        )
        return photo_id


async def count_photos(user_id: int) -> int:
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT COUNT(*) FROM stored_photos WHERE user_id = $1", user_id
        )


async def get_photos_stats(user_id: int) -> Dict[str, Any]:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT COUNT(*) AS total_count, COALESCE(SUM(file_size), 0) AS total_bytes "
            "FROM stored_photos WHERE user_id = $1",
            user_id,
        )
        shares_count = await conn.fetchval(
            "SELECT COUNT(*) FROM photo_shares WHERE owner_id = $1",
            user_id,
        )
        data = dict(row)
        data["shares_count"] = shares_count
        return data


async def get_photo_by_offset(user_id: int, offset: int) -> Optional[Dict[str, Any]]:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT id, user_id, file_name, caption, file_size, is_document, image_data, created_at
            FROM stored_photos
            WHERE user_id = $1
            ORDER BY id DESC
            LIMIT 1 OFFSET $2
            """,
            user_id,
            offset,
        )
        return dict(row) if row else None


async def get_photo_by_id(photo_id: int, user_id: int) -> Optional[Dict[str, Any]]:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT id, user_id, file_name, caption, file_size, is_document, image_data, created_at
            FROM stored_photos
            WHERE id = $1 AND user_id = $2
            """,
            photo_id,
            user_id,
        )
        return dict(row) if row else None


async def delete_photo(photo_id: int, user_id: int) -> bool:
    async with pool.acquire() as conn:
        res = await conn.execute(
            "DELETE FROM stored_photos WHERE id = $1 AND user_id = $2",
            photo_id,
            user_id,
        )
        return res == "DELETE 1"


async def delete_all_photos(user_id: int) -> int:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "DELETE FROM stored_photos WHERE user_id = $1 RETURNING id", user_id
        )
        return len(rows)


# --- ШЕРИНГ ОДНОГО ФОТО ПО 5-ЗНАЧНОМУ КОДУ ---

async def get_share_code_for_photo(photo_id: int, owner_id: int) -> Optional[str]:
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT code FROM photo_shares WHERE photo_id = $1 AND owner_id = $2 LIMIT 1",
            photo_id,
            owner_id,
        )


async def create_or_regenerate_share_code(photo_id: int, owner_id: int) -> Optional[str]:
    async with pool.acquire() as conn:
        exists = await conn.fetchval(
            "SELECT 1 FROM stored_photos WHERE id = $1 AND user_id = $2",
            photo_id,
            owner_id,
        )
        if not exists:
            return None

        await conn.execute(
            "DELETE FROM photo_shares WHERE photo_id = $1 AND owner_id = $2",
            photo_id,
            owner_id,
        )

        for _ in range(30):
            code = f"{random.randint(0, 99999):05d}"
            try:
                await conn.execute(
                    """
                    INSERT INTO photo_shares (code, photo_id, owner_id)
                    VALUES ($1, $2, $3)
                    """,
                    code,
                    photo_id,
                    owner_id,
                )
                return code
            except asyncpg.UniqueViolationError:
                continue

        raise RuntimeError("Не удалось сгенерировать уникальный 5-значный код.")


async def revoke_share_code(photo_id: int, owner_id: int) -> bool:
    async with pool.acquire() as conn:
        res = await conn.execute(
            "DELETE FROM photo_shares WHERE photo_id = $1 AND owner_id = $2",
            photo_id,
            owner_id,
        )
        return not res.endswith("0")


async def get_shared_photo_by_code(code: str) -> Optional[Dict[str, Any]]:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT p.id, p.file_name, p.caption, p.file_size, p.is_document, p.image_data, p.created_at
            FROM photo_shares s
            JOIN stored_photos p ON p.id = s.photo_id
            WHERE s.code = $1
            """,
            code,
        )
        return dict(row) if row else None
