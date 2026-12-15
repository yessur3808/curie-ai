# memory/users.py

import uuid
import os
from datetime import datetime, timezone
from .database import get_pg_conn, mongo_db

# Allowlist of valid channel/platform names.
# PostgreSQL interpolates channel names into column identifiers (``{channel}_id``),
# so Postgres queries strictly require ``_PG_ALLOWED_CHANNELS``.  SQLite stores
# ``(channel, external_id)`` as parameterized row values and supports every
# registered connector and modality channel.
_PG_ALLOWED_CHANNELS = frozenset(
    ["telegram", "slack", "whatsapp", "signal", "discord", "api"]
)
_ALLOWED_CHANNELS = _PG_ALLOWED_CHANNELS | frozenset(
    ["voice", "trained_voice", "line", "kakaotalk", "teams", "cli", "web"]
)

# Fully static PostgreSQL queries per allowlisted channel (zero SQL interpolation).
_PG_SELECT_EXT_ID = {
    "telegram": "SELECT telegram_id FROM users WHERE internal_id = %s",
    "slack": "SELECT slack_id FROM users WHERE internal_id = %s",
    "whatsapp": "SELECT whatsapp_id FROM users WHERE internal_id = %s",
    "signal": "SELECT signal_id FROM users WHERE internal_id = %s",
    "discord": "SELECT discord_id FROM users WHERE internal_id = %s",
    "api": "SELECT api_id FROM users WHERE internal_id = %s",
}
_PG_SELECT_INTERNAL_BY_EXT = {
    "telegram": "SELECT internal_id FROM users WHERE %s = ANY(telegram_id)",
    "slack": "SELECT internal_id FROM users WHERE %s = ANY(slack_id)",
    "whatsapp": "SELECT internal_id FROM users WHERE %s = ANY(whatsapp_id)",
    "signal": "SELECT internal_id FROM users WHERE %s = ANY(signal_id)",
    "discord": "SELECT internal_id FROM users WHERE %s = ANY(discord_id)",
    "api": "SELECT internal_id FROM users WHERE %s = ANY(api_id)",
}
_PG_INSERT_WITH_NAME = {
    "telegram": "INSERT INTO users (internal_id, telegram_id, secret_username, updated_by, is_master, roles, display_name) VALUES (%s, ARRAY[%s]::TEXT[], %s, %s, %s, %s, %s) RETURNING internal_id",
    "slack": "INSERT INTO users (internal_id, slack_id, secret_username, updated_by, is_master, roles, display_name) VALUES (%s, ARRAY[%s]::TEXT[], %s, %s, %s, %s, %s) RETURNING internal_id",
    "whatsapp": "INSERT INTO users (internal_id, whatsapp_id, secret_username, updated_by, is_master, roles, display_name) VALUES (%s, ARRAY[%s]::TEXT[], %s, %s, %s, %s, %s) RETURNING internal_id",
    "signal": "INSERT INTO users (internal_id, signal_id, secret_username, updated_by, is_master, roles, display_name) VALUES (%s, ARRAY[%s]::TEXT[], %s, %s, %s, %s, %s) RETURNING internal_id",
    "discord": "INSERT INTO users (internal_id, discord_id, secret_username, updated_by, is_master, roles, display_name) VALUES (%s, ARRAY[%s]::TEXT[], %s, %s, %s, %s, %s) RETURNING internal_id",
    "api": "INSERT INTO users (internal_id, api_id, secret_username, updated_by, is_master, roles, display_name) VALUES (%s, ARRAY[%s]::TEXT[], %s, %s, %s, %s, %s) RETURNING internal_id",
}
_PG_INSERT_NO_NAME = {
    "telegram": "INSERT INTO users (internal_id, telegram_id, secret_username, updated_by, is_master, roles) VALUES (%s, ARRAY[%s]::TEXT[], %s, %s, %s, %s) RETURNING internal_id",
    "slack": "INSERT INTO users (internal_id, slack_id, secret_username, updated_by, is_master, roles) VALUES (%s, ARRAY[%s]::TEXT[], %s, %s, %s, %s) RETURNING internal_id",
    "whatsapp": "INSERT INTO users (internal_id, whatsapp_id, secret_username, updated_by, is_master, roles) VALUES (%s, ARRAY[%s]::TEXT[], %s, %s, %s, %s) RETURNING internal_id",
    "signal": "INSERT INTO users (internal_id, signal_id, secret_username, updated_by, is_master, roles) VALUES (%s, ARRAY[%s]::TEXT[], %s, %s, %s, %s) RETURNING internal_id",
    "discord": "INSERT INTO users (internal_id, discord_id, secret_username, updated_by, is_master, roles) VALUES (%s, ARRAY[%s]::TEXT[], %s, %s, %s, %s) RETURNING internal_id",
    "api": "INSERT INTO users (internal_id, api_id, secret_username, updated_by, is_master, roles) VALUES (%s, ARRAY[%s]::TEXT[], %s, %s, %s, %s) RETURNING internal_id",
}
_PG_APPEND_EXT_ID = {
    "telegram": "UPDATE users SET telegram_id = CASE WHEN telegram_id IS NULL THEN ARRAY[%s]::TEXT[] WHEN %s = ANY(telegram_id) THEN telegram_id ELSE array_append(telegram_id, %s) END, updated_at = %s WHERE internal_id = %s",
    "slack": "UPDATE users SET slack_id = CASE WHEN slack_id IS NULL THEN ARRAY[%s]::TEXT[] WHEN %s = ANY(slack_id) THEN slack_id ELSE array_append(slack_id, %s) END, updated_at = %s WHERE internal_id = %s",
    "whatsapp": "UPDATE users SET whatsapp_id = CASE WHEN whatsapp_id IS NULL THEN ARRAY[%s]::TEXT[] WHEN %s = ANY(whatsapp_id) THEN whatsapp_id ELSE array_append(whatsapp_id, %s) END, updated_at = %s WHERE internal_id = %s",
    "signal": "UPDATE users SET signal_id = CASE WHEN signal_id IS NULL THEN ARRAY[%s]::TEXT[] WHEN %s = ANY(signal_id) THEN signal_id ELSE array_append(signal_id, %s) END, updated_at = %s WHERE internal_id = %s",
    "discord": "UPDATE users SET discord_id = CASE WHEN discord_id IS NULL THEN ARRAY[%s]::TEXT[] WHEN %s = ANY(discord_id) THEN discord_id ELSE array_append(discord_id, %s) END, updated_at = %s WHERE internal_id = %s",
    "api": "UPDATE users SET api_id = CASE WHEN api_id IS NULL THEN ARRAY[%s]::TEXT[] WHEN %s = ANY(api_id) THEN api_id ELSE array_append(api_id, %s) END, updated_at = %s WHERE internal_id = %s",
}


def _validate_channel(channel: str, *, postgres: bool = False) -> None:
    allowed = _PG_ALLOWED_CHANNELS if postgres else _ALLOWED_CHANNELS
    if channel not in allowed:
        raise ValueError(
            f"Unknown channel {channel!r}. Must be one of: {sorted(allowed)}"
        )


class UserManager:
    @staticmethod
    def get_external_id(internal_id, channel):
        """Resolve an internal identity to one stored channel recipient ID."""
        use_pg = bool(os.getenv("POSTGRES_HOST"))
        _validate_channel(channel, postgres=use_pg)
        if not use_pg:
            from .local_store import get_external_id

            return get_external_id(str(internal_id), channel)
        with get_pg_conn() as conn:
            cur = conn.cursor()
            field = f"{channel}_id"
            cur.execute(_PG_SELECT_EXT_ID[channel], (str(internal_id),))
            row = cur.fetchone()
            if not row or not row[field]:
                return None
            ids = row[field]
            return str(ids[0] if isinstance(ids, (list, tuple)) else ids)

    @staticmethod
    def get_internal_id_by_secret_username(secret_username):
        """Get the internal_id (UUID) for a user by their secret_username."""
        with get_pg_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT internal_id FROM users WHERE secret_username ILIKE %s",
                (secret_username,),
            )
            row = cur.fetchone()
            return str(row["internal_id"]) if row else None

    @staticmethod
    def get_or_create_user_internal_id(
        channel,
        external_id,
        secret_username=None,
        updated_by=None,
        is_master=False,
        roles=None,
        display_name=None,
    ):
        """
        Look up or create a user based on external channel ID.

        The platform ID columns are TEXT[], so a single user can have multiple
        IDs on the same platform.  Lookups use ``= ANY(field)`` and inserts
        wrap the value in ``ARRAY[...]::TEXT[]``.

        If creating, must supply secret_username and updated_by.
        An optional *display_name* (real name, nickname, or alias) can be stored
        on creation and is used by the AI assistant to address the user naturally.
        """
        use_pg = bool(os.getenv("POSTGRES_HOST"))
        _validate_channel(channel, postgres=use_pg)
        if not use_pg:
            from .local_store import get_or_create_user

            return get_or_create_user(channel, str(external_id))
        with get_pg_conn() as conn:
            cur = conn.cursor()
            # TEXT[] column — use ANY() for membership lookup
            cur.execute(_PG_SELECT_INTERNAL_BY_EXT[channel], (str(external_id),))
            row = cur.fetchone()
            if row:
                return str(row["internal_id"])
            # Create new user
            if not secret_username or not updated_by:
                raise ValueError(
                    "secret_username and updated_by are required to create a new user."
                )
            new_uuid = str(uuid.uuid4())
            if display_name:
                cur.execute(
                    _PG_INSERT_WITH_NAME[channel],
                    (
                        new_uuid,
                        str(external_id),
                        secret_username,
                        updated_by,
                        is_master,
                        roles if roles else [],
                        str(display_name),
                    ),
                )
            else:
                cur.execute(
                    _PG_INSERT_NO_NAME[channel],
                    (
                        new_uuid,
                        str(external_id),
                        secret_username,
                        updated_by,
                        is_master,
                        roles if roles else [],
                    ),
                )
            conn.commit()

            # Unsolicited messages require explicit per-user opt-in.
            default_profile = {
                "proactive_messaging_enabled": False,
                "proactive_interval_hours": 24,
                "proactive_predictions_enabled": True,
                "proactive_quiet_hours": {"start": 22, "end": 8},
                "proactive_daily_max": 1,
                "proactive_weekly_max": 7,
                "proactive_topic_cooldown_hours": 72,
            }
            mongo_db.user_profiles.update_one(
                {"_id": new_uuid},
                {
                    "$set": {"facts": default_profile},
                    "$currentDate": {"last_updated": True},
                },
                upsert=True,
            )

            return new_uuid

    @staticmethod
    def add_platform_id(internal_id: str, channel: str, external_id: str) -> None:
        """Append *external_id* to the TEXT[] id column for *channel*.

        Idempotent — if the ID is already present in the array the column is
        left unchanged.  If the column is currently NULL it is initialised to a
        single-element array.
        """
        use_pg = bool(os.getenv("POSTGRES_HOST"))
        _validate_channel(channel, postgres=use_pg)
        if not use_pg:
            from .local_store import link_user_channel

            link_user_channel(str(internal_id), channel, str(external_id))
            return
        with get_pg_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                _PG_APPEND_EXT_ID[channel],
                (
                    str(external_id),
                    str(external_id),
                    str(external_id),
                    datetime.now(timezone.utc),
                    str(internal_id),
                ),
            )
            conn.commit()

    @staticmethod
    def update_display_name(internal_id: str, display_name: str) -> None:
        """Set or update the display name (real name, nickname, or alias) for a user.

        The display name is stored in the ``display_name`` column and is used
        by the AI assistant to address the user naturally.
        """
        with get_pg_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE users SET display_name = %s, updated_at = %s WHERE internal_id = %s",
                (str(display_name), datetime.now(timezone.utc), str(internal_id)),
            )
            conn.commit()

    @staticmethod
    def add_email(internal_id: str, email: str) -> None:
        """Append *email* to the ``email TEXT[]`` column for this user.

        Idempotent — if the address is already present the column is left
        unchanged.  If the column is currently NULL it is initialised to a
        single-element array.
        """
        with get_pg_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                """UPDATE users
                   SET email = CASE
                       WHEN email IS NULL       THEN ARRAY[%s]::TEXT[]
                       WHEN %s = ANY(email)     THEN email
                       ELSE array_append(email, %s)
                   END,
                   updated_at = %s
                   WHERE internal_id = %s""",
                (
                    str(email),
                    str(email),
                    str(email),
                    datetime.now(timezone.utc),
                    str(internal_id),
                ),
            )
            conn.commit()

    @staticmethod
    def get_user_profile(internal_id):
        """Returns the 'facts' dict for this user, or an empty dict if not found."""
        if not os.getenv("MONGODB_URI"):
            from .local_store import get_profile

            return get_profile(str(internal_id))
        doc = mongo_db.user_profiles.find_one({"_id": str(internal_id)})
        return doc.get("facts", {}) if doc and "facts" in doc else {}

    @staticmethod
    def update_user_profile(internal_id, new_facts: dict):
        """
        Adds/updates facts for the user in MongoDB.
        Merges with any existing facts.
        """
        if not isinstance(new_facts, dict):
            raise ValueError("new_facts must be a dict")
        if not os.getenv("MONGODB_URI"):
            from .local_store import update_profile

            update_profile(str(internal_id), new_facts)
            return
        update = {}
        for k, v in new_facts.items():
            update[f"facts.{k}"] = v
        mongo_db.user_profiles.update_one(
            {"_id": str(internal_id)},
            {"$set": update, "$currentDate": {"last_updated": True}},
            upsert=True,
        )

    @staticmethod
    def delete_user_profile_facts(internal_id, keys) -> int:
        """Remove selected facts from the core profile for one owner."""
        safe_keys = {
            str(key)
            for key in keys
            if str(key) and "." not in str(key) and "$" not in str(key)
        }
        if not safe_keys:
            return 0
        if not os.getenv("MONGODB_URI"):
            from .local_store import delete_profile_facts

            return delete_profile_facts(str(internal_id), safe_keys)
        profile = UserManager.get_user_profile(str(internal_id))
        existing = [key for key in safe_keys if key in profile]
        if not existing:
            return 0
        mongo_db.user_profiles.update_one(
            {"_id": str(internal_id)},
            {
                "$unset": {f"facts.{key}": "" for key in existing},
                "$currentDate": {"last_updated": True},
            },
        )
        return len(existing)

    @staticmethod
    def get_contact_channels(internal_id: str) -> dict:
        """Return the contact channel preferences for a user.

        The returned dict always contains:

        ``platform_priority``
            Ordered list of platforms to try when reaching the user.
            Defaults to ``["telegram", "discord", "whatsapp", "api"]``.

        ``blocked_platforms``
            Platforms the user does not want to be contacted on.
            Defaults to ``[]``.

        ``account_priority``
            Per-platform ordered list of preferred account IDs.
            Defaults to ``{}``.

        These preferences are stored in MongoDB
        ``user_profiles.facts.contact_channels`` and can be changed at any
        time via :meth:`set_contact_channels`.
        """
        profile = UserManager.get_user_profile(internal_id)
        cc = profile.get("contact_channels", {})
        return {
            "platform_priority": cc.get(
                "platform_priority",
                ["telegram", "discord", "whatsapp", "slack", "signal", "api"],
            ),
            "blocked_platforms": list(cc.get("blocked_platforms", [])),
            "account_priority": dict(cc.get("account_priority", {})),
        }

    @staticmethod
    def set_contact_channels(
        internal_id: str,
        platform_priority: list = None,
        blocked_platforms: list = None,
        account_priority: dict = None,
    ) -> None:
        """Persist contact channel preferences for a user.

        Only the supplied parameters are updated; omitting a parameter leaves
        the existing value in place.

        Parameters
        ----------
        platform_priority:
            Ordered list of platforms to contact the user on, most preferred
            first.  Example: ``["telegram", "discord"]``.
        blocked_platforms:
            List of platforms the user does not want to be contacted on.
            Example: ``["api"]``.
        account_priority:
            Dict mapping platform name to an ordered list of preferred account
            IDs for that platform.  Example:
            ``{"telegram": ["12345"], "discord": ["67890"]}``.
        """
        updates: dict = {}
        if platform_priority is not None:
            updates["facts.contact_channels.platform_priority"] = list(
                platform_priority
            )
        if blocked_platforms is not None:
            updates["facts.contact_channels.blocked_platforms"] = list(
                blocked_platforms
            )
        if account_priority is not None:
            updates["facts.contact_channels.account_priority"] = dict(account_priority)
        if not updates:
            return
        if not os.getenv("MONGODB_URI"):
            from .local_store import get_profile, update_profile

            profile = get_profile(str(internal_id))
            cc = dict(profile.get("contact_channels") or {})
            if platform_priority is not None:
                cc["platform_priority"] = list(platform_priority)
            if blocked_platforms is not None:
                cc["blocked_platforms"] = list(blocked_platforms)
            if account_priority is not None:
                cc["account_priority"] = dict(account_priority)
            update_profile(str(internal_id), {"contact_channels": cc})
            return
        mongo_db.user_profiles.update_one(
            {"_id": str(internal_id)},
            {"$set": updates, "$currentDate": {"last_updated": True}},
            upsert=True,
        )

    @staticmethod
    def set_user_roles(internal_id, roles, updated_by):
        with get_pg_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE users SET roles = %s, updated_at = %s, updated_by = %s WHERE internal_id = %s",
                (roles, datetime.now(timezone.utc), updated_by, str(internal_id)),
            )
            conn.commit()

    @staticmethod
    def set_user_master(internal_id, is_master=True, updated_by=None):
        with get_pg_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE users SET is_master = %s, updated_at = %s, updated_by = %s WHERE internal_id = %s",
                (is_master, datetime.now(timezone.utc), updated_by, str(internal_id)),
            )
            conn.commit()

    @staticmethod
    def get_user_by_internal_id(internal_id):
        with get_pg_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT * FROM users WHERE internal_id = %s", (str(internal_id),)
            )
            return cur.fetchone()
