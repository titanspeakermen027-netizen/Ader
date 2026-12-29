"""Ader Ultimate Discord bot entry point."""
import asyncio
import os
import time
from pathlib import Path
from datetime import timedelta

import discord
from discord.ext import commands
import yaml
from dotenv import load_dotenv

from database.db_manager import DatabaseManager
from utils.logger import BotLogger
from utils.converters import NumberConverter
from utils.linked_bot import LinkedBotManager, apply_linked_profile

BOT_OWNER_IDS = frozenset({1472570059367911587, 1557488448527540347, 1563163866102239242})

load_dotenv()
discord.timedelta = timedelta

try:
    import fcntl
except ImportError:
    fcntl = None


class AderContext(commands.Context):
    """Prefix-command context that replies to the triggering message without pinging the author."""

    async def send(self, content=None, *, tts=False, embed=None, embeds=None,
                   file=None, files=None, stickers=None, delete_after=None,
                   nonce=None, allowed_mentions=None, reference=None,
                   mention_author=False, view=None, suppress_embeds=False,
                   silent=False, **kwargs):
        if reference is None and self.message is not None:
            reference = self.message.to_reference(fail_if_not_exists=False)
        if allowed_mentions is None:
            allowed_mentions = discord.AllowedMentions.none()
        return await super().send(
            content=content, tts=tts, embed=embed, embeds=embeds,
            file=file, files=files, stickers=stickers, delete_after=delete_after,
            nonce=nonce, allowed_mentions=allowed_mentions, reference=reference,
            mention_author=False, view=view, suppress_embeds=suppress_embeds,
            silent=silent, **kwargs,
        )


class Ader(commands.Bot):
    TARGET_GUILD_ID = 1490355290116194388

    async def is_owner(self, user) -> bool:
        """Allow both configured bot owners while preserving Discord's application owner check."""
        if getattr(user, "id", None) in BOT_OWNER_IDS:
            return True
        return await super().is_owner(user)

    def __init__(
        self,
        config: dict,
        *,
        linked_mode: bool = False,
        linked_guild_id: int | None = None,
        linked_guild_ids: set[int] | list[int] | tuple[int, ...] | None = None,
        linked_owner_id: int | None = None,
        db_path: str | None = None,
    ):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        intents.presences = True
        configured_prefix = config.get("bot", {}).get("prefix", "!")
        prefixes = [configured_prefix] if isinstance(configured_prefix, str) else [str(p) for p in configured_prefix] if isinstance(configured_prefix, (list, tuple)) else ["!"]
        prefixes = [p for p in prefixes if p.strip().lower() != "a"]
        if "!" not in prefixes:
            prefixes.append("!")
        prefixes = list(dict.fromkeys(prefixes))
        if "$" not in prefixes:
            prefixes.append("$")
        super().__init__(command_prefix=prefixes, intents=intents, help_command=None)
        self.config = config
        self.linked_mode = bool(linked_mode)
        self.linked_owner_id = int(linked_owner_id) if linked_owner_id else None
        supplied_guilds = linked_guild_ids or ({int(linked_guild_id)} if linked_guild_id else set())
        self.linked_guild_ids = {int(value) for value in supplied_guilds if int(value) > 0}
        self.linked_guild_id = next(iter(self.linked_guild_ids), None)
        self.linked_manager = None
        self.linked_bot_manager = None
        self.start_time = discord.utils.utcnow()
        self.logger = BotLogger(config.get("logging", {}))
        configured_db = Path(config.get("database", {}).get("sqlite_path", "data/ader.sqlite3"))
        data_dir = os.getenv("ADER_DATA_DIR", "").strip()
        resolved_db = Path(db_path) if db_path else (Path(data_dir) / configured_db.name if data_dir else configured_db)
        self.db = DatabaseManager(str(resolved_db))
        self._instance_lock_handle = None
        self._ready_sync_done = False
        self._processed_message_count = 0
        self.tree.on_error = self._tree_error
        if not self.linked_mode:
            self.linked_bot_manager = LinkedBotManager(self)

    @staticmethod
    def _event_guild_id(args) -> int | None:
        for item in args[:3]:
            if item is None:
                continue
            if isinstance(item, discord.Guild):
                return int(item.id)
            try:
                guild_id = getattr(item, "guild_id", None)
                if guild_id is not None:
                    return int(guild_id)
            except (TypeError, ValueError):
                pass
            guild = getattr(item, "guild", None)
            if guild is not None:
                try:
                    return int(guild.id)
                except (AttributeError, TypeError, ValueError):
                    pass
            if isinstance(item, dict) and item.get("guild_id") is not None:
                try:
                    return int(item["guild_id"])
                except (TypeError, ValueError):
                    pass
        return None

    def dispatch(self, event: str, /, *args, **kwargs):
        manager = self.linked_manager if self.linked_mode else self.linked_bot_manager
        if manager is not None:
            guild_id = self._event_guild_id(args)
            if guild_id is not None:
                if self.linked_mode:
                    # Always deliver guild_join so the linked manager can
                    # immediately leave an unapproved server. All other guild
                    # events are isolated to the user's selected allowlist.
                    if event in {"guild_join", "on_guild_join"}:
                        return super().dispatch(event, *args, **kwargs)
                    if guild_id not in self.linked_guild_ids:
                        return
                elif manager.is_handoff_guild(guild_id):
                    return
        return super().dispatch(event, *args, **kwargs)

    async def get_context(self, origin, *, cls=None):
        return await super().get_context(origin, cls=cls or AderContext)

    def _acquire_instance_lock(self):
        if fcntl is None:
            return
        lock_path = Path(self.config.get("database", {}).get("instance_lock", "data/ader.instance.lock"))
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            handle.close()
            raise RuntimeError("Another Ader process is already running with this installation.") from exc
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
        self._instance_lock_handle = handle

    def _release_instance_lock(self):
        if self._instance_lock_handle is None:
            return
        try:
            if fcntl is not None:
                fcntl.flock(self._instance_lock_handle.fileno(), fcntl.LOCK_UN)
        finally:
            self._instance_lock_handle.close()
            self._instance_lock_handle = None

    async def setup_hook(self):
        if not self.linked_mode:
            self._acquire_instance_lock()
        await self.db.connect()
        await self.db.execute("""CREATE TABLE IF NOT EXISTS processed_messages(message_id INTEGER PRIMARY KEY, created_at REAL NOT NULL)""")
        await self.db.execute("DELETE FROM processed_messages WHERE created_at < ?", (time.time() - 7 * 24 * 60 * 60,))
        if self.linked_bot_manager is not None:
            await self.linked_bot_manager.start_monitor()
        await self.load_cogs()

    async def _claim_message_once(self, message_id: int) -> bool:
        try:
            cursor = await self.db.execute(
                "INSERT OR IGNORE INTO processed_messages(message_id, created_at) VALUES(?, ?)",
                (int(message_id), time.time()),
            )
            claimed = cursor.rowcount == 1
            try:
                await cursor.close()
            except Exception:
                pass
            if claimed:
                self._processed_message_count += 1
                if self._processed_message_count % 1000 == 0:
                    await self.db.execute("DELETE FROM processed_messages WHERE created_at < ?", (time.time() - 7 * 24 * 60 * 60,))
            return claimed
        except Exception as exc:
            self.logger.error(f"Message dedupe check failed for {message_id}: {exc}")
            return True

    async def load_cogs(self):
        extensions = (
            "cogs.admin", "cogs.analytics", "cogs.economy", "cogs.shop",
            "cogs.ad_settings_v2", "cogs.advertising_shop", "cogs.ad_room_command",
            "cogs.ad_customization", "cogs.shortcuts", "cogs.autoreply",
            "cogs.moderation", "cogs.roles", "cogs.ticket_manager", "cogs.application_system_v4", "cogs.audit_logs", "cogs.utility",
            "cogs.verification", "cogs.games", "cogs.teams_v2", "cogs.temp_voice",
            "cogs.dashboard_config", "cogs.dashboard_server", "cogs.owner_currency", "cogs.server_invites", "cogs.profile_card",
            "cogs.bot_edit", "cogs.line",
            "cogs.member_currency_reset", "cogs.server_premium", "cogs.professional_core",
        )
        if self.linked_mode:
            extensions = tuple(x for x in extensions if x != "cogs.dashboard_server")
        loaded, failed = [], []
        for extension in extensions:
            try:
                await self.load_extension(extension)
                loaded.append(extension)
            except Exception:
                failed.append(extension)
                self.logger.error(f"Failed to load cog {extension}", exc_info=True)
        self.logger.info("Loaded cogs (%d): %s", len(loaded), ", ".join(loaded))
        if failed:
            self.logger.error("Disabled after load failures (%d): %s", len(failed), ", ".join(failed))

    async def _dashboard_allowed(self, guild_id, command_name, user, channel_id=None):
        try:
            cog = self.get_cog("DashboardConfig")
            if cog:
                return await cog.allowed(guild_id, command_name, user, channel_id)
            return True, ""
        except Exception as exc:
            self.logger.error(f"Dashboard rule check failed: {exc}")
            return True, ""

    async def _dashboard_deny(self, interaction, text):
        try:
            if interaction.response.is_done():
                await interaction.followup.send(f"<:failure:1560286464892469380> {text}", ephemeral=True)
            else:
                await interaction.response.send_message(f"<:failure:1560286464892469380> {text}", ephemeral=True)
        except Exception:
            pass

    async def on_interaction(self, interaction: discord.Interaction):
        if self.linked_mode and interaction.guild_id not in self.linked_guild_ids:
            return
        if interaction.guild is not None and interaction.type is discord.InteractionType.application_command:
            command = getattr(interaction, "command", None)
            if command is not None:
                name = getattr(command, "qualified_name", None) or getattr(command, "name", "")
                owner_currency = self.get_cog("OwnerCurrency")
                command_cog = getattr(command, "binding", None)
                if owner_currency is not None and getattr(command_cog, "__class__", None) is not None and command_cog.__class__.__name__ == "Economy":
                    if await owner_currency._is_blacklisted(interaction.user.id):
                        await self._dashboard_deny(interaction, "أنت مدرج في قائمة حظر نظام العملة، ولا يمكنك استخدامه.")
                        return
                allowed, reason = await self._dashboard_allowed(interaction.guild.id, name, interaction.user, getattr(interaction.channel, "id", None))
                if not allowed:
                    await self._dashboard_deny(interaction, reason)
                    return
        await super().on_interaction(interaction)

    async def _handle_a_message(self, message: discord.Message) -> bool:
        if message.guild is None:
            return False
        raw = message.content.strip()
        parts = raw.split()
        if not parts or parts[0].lower() != "a":
            return False
        if len(parts) > 3:
            await message.reply("<:failure:1560286464892469380> الاستعمال: `A` أو `A @العضو` أو `A @العضو المبلغ`", delete_after=8, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
            return True
        economy = self.get_cog("Economy")
        if economy is None:
            await message.reply("<:failure:1560286464892469380> نظام الاقتصاد غير متوفر حالياً.", delete_after=8, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
            return True
        owner_currency = self.get_cog("OwnerCurrency")
        if owner_currency is not None and await owner_currency._is_blacklisted(message.author.id):
            await message.reply("<:no_access:1560284872403062904> أنت مدرج في قائمة حظر نظام العملة، ولا يمكنك استخدامه.", delete_after=8, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
            return True
        mentions = list(message.mentions)
        if len(mentions) > 1:
            await message.reply("<:failure:1560286464892469380> يرجى تحديد عضو واحد فقط.", mention_author=False, allowed_mentions=discord.AllowedMentions.none())
            return True

        member = mentions[0] if mentions else None
        if member is None and len(parts) >= 2:
            target = parts[1].strip()
            try:
                target_id = int(target.strip("<@!>"))
            except ValueError:
                target_id = 0
            if target_id:
                member = message.guild.get_member(target_id)
                if member is None:
                    try:
                        member = await message.guild.fetch_member(target_id)
                    except (discord.NotFound, discord.HTTPException):
                        member = None

        if member is None:
            if len(parts) == 1:
                balance = await self.db.get_balance(message.author.id)
                text = await economy.format_balance_message(message.author.id, message.author.name, balance, own_balance=True)
                await message.reply(text, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
            else:
                await message.reply("<:failure:1560286464892469380> الاستعمال: `A` أو `A @العضو/المعرّف` أو `A @العضو/المعرّف المبلغ`", delete_after=8, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
            return True

        amount = None
        if len(parts) == 3:
            amount = NumberConverter.parse_number(parts[-1].replace(",", "").replace(" ", ""))
            if amount is None:
                await message.reply(f"**ـ {message.author.name} يرجى إدخال المبلغ الذي تريد تحويله.** | :interrobang:", mention_author=False, allowed_mentions=discord.AllowedMentions.none())
                return True
        elif len(parts) == 2:
            if member.bot:
                await message.reply(f":thinking: | **{message.author.name}، البوتات لا تملك أرصدة !**", mention_author=False, allowed_mentions=discord.AllowedMentions.none())
                return True
            balance = await self.db.get_balance(member.id)
            text = await economy.format_balance_message(message.author.id, member.name, balance, own_balance=False)
            await message.reply(text, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
            return True
        else:
            await message.reply("<:failure:1560286464892469380> الاستعمال: `A` أو `A @العضو/المعرّف` أو `A @العضو/المعرّف المبلغ`", delete_after=8, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
            return True
        if amount <= 0 or member.bot or member.id == message.author.id:
            await message.reply("<:failure:1560286464892469380> يجب تحديد مبلغ موجب وعضو آخر غير البوتات.", delete_after=8, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
            return True
        balance = await self.db.get_balance(message.author.id)
        if balance < amount:
            await message.reply(
                f"**ـ {message.author.name} رصيدك غير كافٍ لإتمام هذه العملية.** :thinking:",
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return True

        confirmed, user_code_message = await economy._confirm(
            message.channel,
            message.author,
            message.guild.id,
            "التحويل",
        )
        if not confirmed:
            return True

        ok, text = await economy._transfer_amount(message.guild, message.author, member, amount)
        if user_code_message is not None:
            try:
                await user_code_message.reply(
                    text,
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions(users=[member], replied_user=False),
                )
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                await message.channel.send(
                    text,
                    allowed_mentions=discord.AllowedMentions(users=[member], replied_user=False),
                )
            finally:
                await economy._delete_message(user_code_message)
        else:
            await message.channel.send(
                text,
                allowed_mentions=discord.AllowedMentions(users=[member], replied_user=False),
            )
        return True

    async def on_message(self, message: discord.Message):
        if message.author.bot:
            return
        ticket_shortcut = (message.content or "").strip().lower()
        if (
            ticket_shortcut in {"استلام", "الغاء استلام", "$close", "$delete"}
            or ticket_shortcut.startswith("$re ")
        ):
            # These are handled by TicketManager only inside registered ticket channels.
            return
        if await self._handle_a_message(message):
            return
        if not await self._claim_message_once(message.id):
            return
        await self.process_commands(message)

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError):
        self.logger.error(f"Prefix command error command={getattr(ctx.command, 'qualified_name', 'unknown')} guild={getattr(ctx.guild, 'id', None)} user={ctx.author.id}", exc_info=(type(error), error, error.__traceback__))
        if not isinstance(error, commands.CommandNotFound):
            await ctx.send("<:failure:1560286464892469380> وقع خطأ أثناء تنفيذ الأمر. تم تسجيل التفاصيل.", delete_after=8)

    async def _tree_error(self, interaction: discord.Interaction, error: discord.app_commands.AppCommandError):
        command = getattr(getattr(interaction, "command", None), "qualified_name", "unknown")
        self.logger.error(f"Application command error command={command} guild={interaction.guild_id} user={interaction.user.id}", exc_info=(type(error), error, error.__traceback__))
        text = "<:failure:1560286464892469380> وقع خطأ أثناء تنفيذ الأمر. تم تسجيل التفاصيل."
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)

    async def on_guild_join(self, guild: discord.Guild):
        if not self.linked_mode:
            return
        manager = self.linked_manager
        if manager is not None:
            await manager.handle_guild_join(self, guild)

    async def on_ready(self):
        if self.linked_mode:
            owner_id = self.linked_owner_id
            record = await self.db.get_linked_bot_account(owner_id) if owner_id else None
            if record and self.user and not getattr(self, "_linked_profile_applied", False):
                try:
                    await apply_linked_profile(self, record)
                    await self.db.update_linked_bot_account_status(owner_id, "online", None)
                    self._linked_profile_applied = True
                except Exception as exc:
                    safe_error = str(exc)[:500]
                    self.logger.error(
                        "Failed to apply linked bot profile for owner %s: %s",
                        owner_id,
                        safe_error[:400],
                    )
                    await self.db.update_linked_bot_account_status(owner_id, "error", safe_error)

            # Enforce the allowlist on every READY event. A reconnect must
            # not leave a previously joined, unapproved guild accessible.
            for guild in list(self.guilds):
                if guild.id not in self.linked_guild_ids:
                    try:
                        await guild.leave()
                        self.logger.warning(
                            "Linked bot for owner %s left unapproved guild %s",
                            owner_id,
                            guild.id,
                        )
                    except (discord.Forbidden, discord.HTTPException):
                        self.logger.exception(
                            "Could not leave unapproved guild %s",
                            guild.id,
                        )

            if self._ready_sync_done:
                return

            synced = 0
            for guild in list(self.guilds):
                if guild.id not in self.linked_guild_ids:
                    continue
                try:
                    target = discord.Object(id=guild.id)
                    self.tree.copy_global_to(guild=target)
                    await self.tree.sync(guild=target)
                    synced += 1
                except Exception:
                    self.logger.error(
                        "Linked bot command synchronization failed for guild %s",
                        guild.id,
                        exc_info=True,
                    )
            self._ready_sync_done = True
            self.logger.info(
                "Linked bot ready as %s for account %s; synced commands in %d allowed guilds",
                self.user,
                owner_id,
                synced,
            )
            return

        types = {"playing": discord.ActivityType.playing, "watching": discord.ActivityType.watching, "listening": discord.ActivityType.listening, "streaming": discord.ActivityType.streaming}
        typ = self.config.get("bot", {}).get("activity_type", "watching")
        text = self.config.get("bot", {}).get("activity", "مجتمعك")
        await self.change_presence(activity=discord.Activity(type=types.get(typ, discord.ActivityType.watching), name=text))
        if self._ready_sync_done:
            return
        try:
            global_synced = await self.tree.sync()
            self.logger.info(f"Synced {len(global_synced)} global application commands")
            guild = self.get_guild(self.TARGET_GUILD_ID)
            if guild is not None:
                target = discord.Object(id=self.TARGET_GUILD_ID)
                self.tree.copy_global_to(guild=target)
                guild_synced = await self.tree.sync(guild=target)
                self.logger.info(f"Synced {len(guild_synced)} application commands to target guild {self.TARGET_GUILD_ID}")
            else:
                self.logger.warning(f"Target guild {self.TARGET_GUILD_ID} is not visible to the bot")
            self._ready_sync_done = True
            self.logger.info("Ader ready as %s in %d guilds", self.user, len(self.guilds))
            self.logger.info(
                "Ader live guild IDs: %s",
                ", ".join(f"{guild.name} ({guild.id})" for guild in sorted(self.guilds, key=lambda item: item.name.casefold())),
            )
        except Exception:
            self.logger.error("Command synchronization failed", exc_info=True)

    async def close(self):
        if not self.linked_mode and self.linked_bot_manager is not None:
            try:
                await self.linked_bot_manager.stop_all()
            except Exception:
                self.logger.error("Failed to stop linked bots cleanly", exc_info=True)
        try:
            await self.db.disconnect()
        finally:
            if not self.linked_mode:
                self._release_instance_lock()
            await super().close()


def _get_discord_token(config):
    token = os.getenv("DISCORD_BOT_TOKEN") or os.getenv("DISCORD_TOKEN")
    if not token:
        configured = str(config.get("bot", {}).get("token", "") or "").strip()
        token = os.getenv(configured[2:-1].strip(), "") if configured.startswith("${") and configured.endswith("}") else configured
    token = (token or "").strip()
    if token.lower().startswith("bot "):
        token = token[4:].strip()
    if not token or token.startswith("${"):
        raise RuntimeError("Discord bot token is not configured. Set DISCORD_BOT_TOKEN in the hosting panel.")
    return token


def load_config():
    with open("config.yaml", "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


async def main():
    config = load_config()
    bot = Ader(config)
    token = _get_discord_token(config)
    try:
        await bot.start(token)
    finally:
        await bot.close()


if __name__ == "__main__":
    asyncio.run(main())
