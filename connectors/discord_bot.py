# connectors/discord_bot.py
"""
Discord connector - transport-only concerns.
Receives Discord events, normalizes to standard format, calls ChatWorkflow.
Supports text messages, voice channels, and DMs.
"""

import asyncio
import datetime
import os
import logging
import re
import tempfile
from dotenv import load_dotenv

try:
    import discord
    from discord.ext import commands
except ImportError:
    discord = None
    commands = None

from agent.chat_workflow import ChatWorkflow
from utils.session import set_busy_temporarily, clear_user_busy
from memory import UserManager
from memory.session_store import get_session_manager
from utils.db import is_master_user

load_dotenv()
logger = logging.getLogger(__name__)

# Shared ChatWorkflow instance (initialized in main.py)
_workflow = None
_discord_bot_instance = None  # DiscordBot instance (set in start_discord_bot)
user_session_map = {}


def set_workflow(workflow: ChatWorkflow):
    """Set the shared ChatWorkflow instance (called from main.py)."""
    global _workflow
    _workflow = workflow


_DISCORD_MAX_CHARS = 2000


def _split_discord_chunks(message: str, limit: int = _DISCORD_MAX_CHARS) -> list[str]:
    if not message:
        return [""]
    return [message[i : i + limit] for i in range(0, len(message), limit)]


async def send_message(external_user_id: str, message: str) -> bool:
    """
    Send a proactive DM to a Discord user by their Discord user ID.

    Dispatches onto the bot's own event loop when called from another loop
    (e.g. ProactiveMessagingService's background thread) so discord.py / aiohttp
    sessions are never touched cross-loop.
    """
    bot = _discord_bot_instance
    if bot is None:
        logger.warning("Discord bot not initialized; cannot send proactive message")
        return False

    async def _deliver() -> bool:
        user = await bot.fetch_user(int(external_user_id))
        for chunk in _split_discord_chunks(message):
            await user.send(chunk)
        return True

    try:
        bot_loop = getattr(bot, "loop", None)
        current_loop = asyncio.get_running_loop()
        if (
            isinstance(bot_loop, asyncio.AbstractEventLoop)
            and not bot_loop.is_closed()
            and bot_loop is not current_loop
            and bot_loop.is_running()
        ):
            future = asyncio.run_coroutine_threadsafe(_deliver(), bot_loop)
            return bool(await asyncio.wrap_future(future))
        return await _deliver()
    except Exception as exc:
        logger.error(
            "Failed to send Discord proactive message to %s: %s", external_user_id, exc
        )
        return False


def get_internal_id(
    discord_user_id: int, discord_username: str, platform: str = "discord"
) -> str:
    """
    Get internal user ID, respecting /identify command if used.

    Args:
        discord_user_id: Discord user ID
        discord_username: Discord username
        platform: Platform name (default: 'discord')

    Returns:
        Internal user ID (UUID string)
    """
    # Check if user has identified themselves
    if discord_user_id in user_session_map:
        return user_session_map[discord_user_id]

    # Fall back to standard lookup/creation
    return UserManager.get_or_create_user_internal_id(
        channel=platform,
        external_id=str(discord_user_id),
        secret_username=f"{platform}_{discord_user_id}",
        updated_by="discord_bot",
    )


# Only define DiscordBot class if discord.py is available
if commands is not None:

    class DiscordBot(commands.Bot):
        """Discord bot class with custom event handlers."""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.workflow = None

        async def on_ready(self):
            """Called when the bot is ready."""
            logger.info(
                f"🤖 Discord bot logged in as {self.user.name} (ID: {self.user.id})"
            )
            logger.info(f"📊 Connected to {len(self.guilds)} guilds")

        async def on_message(self, message):
            """Handle incoming messages."""
            # Ignore messages from the bot itself
            if message.author == self.user:
                return

            # Ignore messages from other bots (optional)
            if message.author.bot:
                return

            # Process registered commands first; unknown !-prefixed messages still
            # fall through to normal chat instead of being silently dropped.
            ctx = await self.get_context(message)
            if ctx.valid:
                await self.invoke(ctx)
            else:
                await self.handle_chat_message(message)

        async def handle_chat_message(self, message):
            """Process regular chat messages through ChatWorkflow."""
            if not self.workflow:
                await message.channel.send("❌ System not initialized.")
                return

            try:
                # Extract message details
                discord_user_id = message.author.id
                # Handle new Discord username system (discriminator is now '0' for new usernames)
                if message.author.discriminator == "0":
                    discord_username = message.author.name
                else:
                    discord_username = (
                        f"{message.author.name}#{message.author.discriminator}"
                    )
                message_id = message.id
                channel_id = message.channel.id

                # Get internal ID
                internal_id = get_internal_id(discord_user_id, discord_username)

                # Handle images, readable documents, and voice/audio attachments.
                user_message = message.content
                attachment_descriptors = []
                if message.attachments:
                    max_bytes = int(
                        os.getenv("DISCORD_MAX_ATTACHMENT_BYTES", str(20 * 1024 * 1024))
                    )
                    await message.channel.send(
                        "I’m checking the attachment now, mon ami."
                    )
                    for attachment in message.attachments[:5]:
                        declared_size = int(getattr(attachment, "size", 0) or 0)
                        if declared_size > max_bytes:
                            await message.channel.send(
                                "That attachment is too large. The current limit is 20 MB."
                            )
                            return
                        content_type = attachment.content_type or ""
                        kind = (
                            "image"
                            if content_type.startswith("image/")
                            else (
                                "audio" if content_type.startswith("audio/") else "file"
                            )
                        )
                        attachment_descriptors.append(
                            {
                                "id": str(attachment.id),
                                "kind": kind,
                                "filename": attachment.filename,
                                "content_type": content_type,
                                "file_size": declared_size,
                                "source": "discord",
                            }
                        )
                        raw_suffix = os.path.splitext(
                            os.path.basename(str(attachment.filename or ""))
                        )[1].lower()
                        suffix = (
                            raw_suffix
                            if re.fullmatch(r"\.[a-z0-9]{1,12}", raw_suffix)
                            else ".bin"
                        )
                        fd, media_path = tempfile.mkstemp(
                            prefix="curie_discord_", suffix=suffix
                        )
                        os.close(fd)
                        try:
                            await attachment.save(media_path)
                            if os.path.getsize(media_path) > max_bytes:
                                await message.channel.send(
                                    "That attachment is too large. The current limit is 20 MB."
                                )
                                return
                            from services.media_ingestion import (
                                prepare_attachment_message,
                            )

                            user_message = await prepare_attachment_message(
                                media_path,
                                attachment.filename,
                                user_message,
                                content_type=content_type,
                                persona=self.workflow.persona,
                            )
                        finally:
                            if os.path.exists(media_path):
                                os.remove(media_path)

                if not user_message:
                    return

                # Forward quoted Discord reply context when available.
                reply_to_text = ""
                reply_to_from_bot = False
                ref = getattr(message, "reference", None)
                resolved_ref = getattr(ref, "resolved", None) if ref else None
                if resolved_ref is not None:
                    reply_to_text = str(
                        getattr(resolved_ref, "content", "") or ""
                    ).strip()[:1000]
                    ref_author = getattr(resolved_ref, "author", None)
                    reply_to_from_bot = bool(getattr(ref_author, "bot", False))

                # Normalize to standard ChatWorkflow format
                normalized_input = {
                    "platform": "discord",
                    "external_user_id": str(discord_user_id),
                    "external_chat_id": str(channel_id),
                    "message_id": str(message_id),
                    "text": user_message,
                    "timestamp": datetime.datetime.now(datetime.timezone.utc),
                    "internal_id": internal_id,
                    "connector_account_id": str(getattr(self.user, "id", "default")),
                    "attachments": attachment_descriptors,
                    **(
                        {
                            "reply_to_text": reply_to_text,
                            "reply_to_from_bot": reply_to_from_bot,
                        }
                        if reply_to_text
                        else {}
                    ),
                }

                stream_editor = None
                discord_stream_enabled = os.getenv(
                    "CURIE_DISCORD_STREAMING", "false"
                ).strip().lower() in {"1", "true", "yes", "on"}
                if discord_stream_enabled:
                    try:
                        from llm.streaming import ThrottledStreamEditor
                        from services.voice_delivery import voice_replies_enabled

                        if not voice_replies_enabled(internal_id, "discord"):

                            async def _send_discord_preview(preview_text: str):
                                return await message.channel.send(preview_text[:1950])

                            async def _edit_discord_preview(handle, preview_text: str):
                                try:
                                    await handle.edit(content=preview_text[:1950])
                                    return True
                                except Exception:
                                    return False

                            stream_editor = ThrottledStreamEditor(
                                _send_discord_preview,
                                _edit_discord_preview,
                                edit_interval=0.75,
                                min_chars=20,
                                max_preview_chars=1900,
                            )
                            normalized_input["on_token"] = stream_editor.on_token
                    except Exception:
                        stream_editor = None

                # Process through workflow
                result = await self.workflow.process_message(normalized_input)

                # Send response (Discord has 2000 char limit)
                response_text = result.get("text", "[Error: No response]")

                if stream_editor is not None:
                    if len(response_text) <= 1900 and await stream_editor.finalize(
                        response_text
                    ):
                        return
                    await stream_editor.discard(lambda h: h.delete())

                try:
                    from services.voice_delivery import (
                        synthesize_reply,
                        voice_replies_enabled,
                    )

                    if voice_replies_enabled(internal_id, "discord"):
                        voice_path = await synthesize_reply(
                            response_text, self.workflow.persona, internal_id
                        )
                        if voice_path:
                            try:
                                await message.channel.send(
                                    file=discord.File(
                                        voice_path,
                                        filename=os.path.basename(voice_path),
                                    )
                                )
                                return
                            finally:
                                os.remove(voice_path)
                except Exception as exc:
                    logger.warning("Discord voice reply failed; sending text: %s", exc)

                # Split long messages
                if len(response_text) > 2000:
                    chunks = [
                        response_text[i : i + 2000]
                        for i in range(0, len(response_text), 2000)
                    ]
                    for chunk in chunks:
                        await message.channel.send(chunk)
                else:
                    await message.channel.send(response_text)

            except Exception as e:
                logger.error(f"Error handling Discord message: {e}")
                await message.channel.send(
                    "❌ Sorry, an error occurred processing your message."
                )

    def create_discord_bot(workflow: ChatWorkflow) -> "DiscordBot":
        """Create and configure Discord bot instance."""
        if discord is None or commands is None:
            raise RuntimeError(
                "discord.py is not installed. Install it with: pip install discord.py"
            )

        # Set up intents (required for Discord bots)
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        intents.guilds = True

        # Create bot with command prefix
        bot = DiscordBot(
            command_prefix="!",
            intents=intents,
            help_command=None,  # Disable default help command
        )
        bot.workflow = workflow

        # Register commands
        @bot.command(name="start")
        async def start_command(ctx):
            """Start command - greet the user."""
            greeting = workflow.persona.get("greeting", "Hello!")
            await ctx.send(greeting)

        @bot.command(name="busy")
        async def busy_command(ctx):
            """Mark user as busy."""
            internal_id = get_internal_id(ctx.author.id, str(ctx.author))
            set_busy_temporarily(ctx.author.id, internal_id=internal_id)
            await ctx.send(
                "D'accord! I'll let you focus for a while. I'll check in again later, mon ami."
            )

        @bot.command(name="resume")
        async def resume_command(ctx):
            """Resume chat after being busy."""
            internal_id = get_internal_id(ctx.author.id, str(ctx.author))
            clear_user_busy(ctx.author.id, internal_id=internal_id)
            await ctx.send("Bienvenue! I'm here and ready to chat again. 😊")

        @bot.command(name="identify")
        async def identify_command(ctx, secret_username: str = None):
            """Disabled for security: unauthenticated account linking is not permitted."""
            await ctx.send(
                "❌ Direct !identify account linking is disabled for security."
            )

        @bot.command(name="help")
        async def help_command(ctx):
            """Show available commands."""
            help_text = """
    **Available Commands:**
    • `!start` - Start conversation with the bot
    • `!busy` - Mark yourself as busy
    • `!resume` - Resume conversation after being busy
    • `!help` - Show this help message
    
    You can also just chat with me directly without commands!
            """
            await ctx.send(help_text)

        @bot.command(name="clear_memory")
        async def clear_memory_command(ctx):
            """Clear conversation memory (master users only)."""
            discord_user_id = ctx.author.id
            # Discord migrated to a new username system where users no longer
            # have a 4-digit discriminator suffix (#1234).  Users on the new
            # system report discriminator as "0", so we use just their name.
            # Users still on the legacy system are identified as "name#1234".
            if ctx.author.discriminator == "0":
                discord_username = ctx.author.name
            else:
                discord_username = f"{ctx.author.name}#{ctx.author.discriminator}"
            internal_id = get_internal_id(discord_user_id, discord_username)

            if not is_master_user(internal_id):
                await ctx.send("❌ You are not authorized to use this command.")
                return

            get_session_manager().reset_user_all_channels(internal_id)
            await ctx.send("🧹 Your conversational memory has been cleared.")

        return bot

    def start_discord_bot(workflow: ChatWorkflow):
        """Start Discord bot with shared ChatWorkflow."""
        global _workflow, _discord_bot_instance
        _workflow = workflow

        discord_token = os.getenv("DISCORD_BOT_TOKEN")
        if not discord_token:
            raise RuntimeError(
                "Discord bot token not found in .env file or environment variables."
            )

        logger.info("🟣 Starting Discord bot...")

        try:
            bot = create_discord_bot(workflow)
            _discord_bot_instance = bot
            bot.run(discord_token)
        except Exception as e:
            logger.error(f"Failed to start Discord bot: {e}")
            raise RuntimeError(f"Discord bot initialization failed: {e}") from e

else:
    # Provide stub functions when discord.py is not available
    def create_discord_bot(workflow):
        """Stub function when discord.py is not available."""
        raise RuntimeError(
            "discord.py is not installed. Install it with: pip install discord.py"
        )

    def start_discord_bot(workflow):
        """Stub function when discord.py is not available."""
        raise RuntimeError(
            "discord.py is not installed. Install it with: pip install discord.py"
        )
