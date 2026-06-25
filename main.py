from __future__ import annotations

import asyncio
import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Final

import asyncpg
import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv


# =========================================================
# DOSYA YOLLARI
# =========================================================

BASE_DIR: Final[Path] = Path(__file__).resolve().parent
COMMANDS_DIR: Final[Path] = BASE_DIR / "commands"
LOGS_DIR: Final[Path] = BASE_DIR / "logs"
ENV_FILE: Final[Path] = BASE_DIR / ".env"

LOGS_DIR.mkdir(parents=True, exist_ok=True)

# Yerel bilgisayarda .env varsa yükler.
# Railway'de .env bulunmaması hata oluşturmaz.
load_dotenv(ENV_FILE, override=False)


# =========================================================
# ORTAM DEĞİŞKENİ YARDIMCILARI
# =========================================================

def get_env_bool(name: str, default: bool = False) -> bool:
    raw_value = os.getenv(name)

    if raw_value is None:
        return default

    return raw_value.strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
        "evet",
        "aktif",
    }


def get_env_int(
    name: str,
    default: int,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    raw_value = os.getenv(name)

    if raw_value is None or not raw_value.strip():
        return default

    try:
        value = int(raw_value.strip())
    except ValueError as exc:
        raise RuntimeError(
            f"{name} tam sayı olmalıdır. Girilen değer: {raw_value!r}"
        ) from exc

    if minimum is not None and value < minimum:
        raise RuntimeError(
            f"{name} en az {minimum} olmalıdır. Girilen değer: {value}"
        )

    if maximum is not None and value > maximum:
        raise RuntimeError(
            f"{name} en fazla {maximum} olmalıdır. Girilen değer: {value}"
        )

    return value


def get_optional_env_int(name: str) -> int | None:
    raw_value = os.getenv(name)

    if raw_value is None or not raw_value.strip():
        return None

    try:
        return int(raw_value.strip())
    except ValueError as exc:
        raise RuntimeError(
            f"{name} geçerli bir Discord ID'si olmalıdır."
        ) from exc


def get_env_id_set(name: str) -> set[int]:
    raw_value = os.getenv(name, "").strip()

    if not raw_value:
        return set()

    result: set[int] = set()

    for item in raw_value.split(","):
        cleaned_item = item.strip()

        if not cleaned_item:
            continue

        if not cleaned_item.isdigit():
            raise RuntimeError(
                f"{name} içerisinde geçersiz ID var: {cleaned_item!r}"
            )

        result.add(int(cleaned_item))

    return result


# =========================================================
# YAPILANDIRMA
# =========================================================

TOKEN: Final[str | None] = os.getenv("DISCORD_TOKEN")
DATABASE_URL: Final[str | None] = os.getenv("DATABASE_URL")
PREFIX: Final[str] = os.getenv("PREFIX", "!")

BOT_OWNER_ID: Final[int | None] = get_optional_env_int(
    "BOT_OWNER_ID"
)

DEV_GUILD_ID: Final[int | None] = get_optional_env_int(
    "DEV_GUILD_ID"
)

BOOTSTRAP_GUILD_IDS: Final[set[int]] = get_env_id_set(
    "BOOTSTRAP_GUILD_IDS"
)

DEBUG_MODE: Final[bool] = get_env_bool(
    "DEBUG_MODE",
    False,
)

MEMBERS_INTENT: Final[bool] = get_env_bool(
    "MEMBERS_INTENT",
    True,
)

MESSAGE_CONTENT_INTENT: Final[bool] = get_env_bool(
    "MESSAGE_CONTENT_INTENT",
    True,
)

STRICT_EXTENSION_LOADING: Final[bool] = get_env_bool(
    "STRICT_EXTENSION_LOADING",
    False,
)

GUILD_ALLOWLIST_ENABLED: Final[bool] = get_env_bool(
    "GUILD_ALLOWLIST_ENABLED",
    True,
)

GUILD_JOIN_GRACE_SECONDS: Final[int] = get_env_int(
    "GUILD_JOIN_GRACE_SECONDS",
    600,
    minimum=30,
    maximum=86400,
)

DATABASE_MIN_POOL_SIZE: Final[int] = get_env_int(
    "DATABASE_MIN_POOL_SIZE",
    1,
    minimum=1,
    maximum=20,
)

DATABASE_MAX_POOL_SIZE: Final[int] = get_env_int(
    "DATABASE_MAX_POOL_SIZE",
    10,
    minimum=1,
    maximum=50,
)

DATABASE_COMMAND_TIMEOUT: Final[int] = get_env_int(
    "DATABASE_COMMAND_TIMEOUT",
    30,
    minimum=5,
    maximum=300,
)


# =========================================================
# LOGLAMA
# =========================================================

def configure_logging() -> logging.Logger:
    log_level = logging.DEBUG if DEBUG_MODE else logging.INFO

    formatter = logging.Formatter(
        fmt=(
            "%(asctime)s | %(levelname)-8s | %(name)s | "
            "%(filename)s:%(lineno)d | %(message)s"
        ),
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    root_logger = logging.getLogger()
    root_logger.setLevel(log_level)

    if not root_logger.handlers:
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setLevel(log_level)
        console_handler.setFormatter(formatter)

        file_handler = RotatingFileHandler(
            LOGS_DIR / "bot.log",
            maxBytes=5 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setLevel(log_level)
        file_handler.setFormatter(formatter)

        root_logger.addHandler(console_handler)
        root_logger.addHandler(file_handler)

    logging.getLogger("discord.gateway").setLevel(logging.INFO)
    logging.getLogger("discord.client").setLevel(logging.INFO)

    if not DEBUG_MODE:
        logging.getLogger("asyncio").setLevel(logging.WARNING)

    return logging.getLogger("discord_bot")


logger = configure_logging()


# =========================================================
# BOT SINIFI
# =========================================================

class TanzakuBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()

        intents.guilds = True
        intents.members = MEMBERS_INTENT
        intents.message_content = MESSAGE_CONTENT_INTENT

        super().__init__(
            command_prefix=commands.when_mentioned_or(PREFIX),
            intents=intents,
            help_command=None,
            case_insensitive=True,
            strip_after_prefix=True,
            allowed_mentions=discord.AllowedMentions(
                everyone=False,
                roles=False,
                users=True,
                replied_user=False,
            ),
        )

        # Eski modüller için bağlantı adresi
        self.postgres_dsn: str | None = DATABASE_URL

        # Yeni modüllerin kullanacağı connection pool
        self.db_pool: asyncpg.Pool | None = None

        # Yalnızca bot kurucusunun kullanacağı komutlar
        self.owner_user_id: int | None = BOT_OWNER_ID

        # Sunucu izin sistemi
        self.bootstrap_guild_ids: set[int] = set(
            BOOTSTRAP_GUILD_IDS
        )
        self.guild_allowlist_enabled: bool = (
            GUILD_ALLOWLIST_ENABLED
        )
        self.guild_join_grace_seconds: int = (
            GUILD_JOIN_GRACE_SECONDS
        )

        # Eklenti yükleme raporu
        self.loaded_extensions: list[str] = []
        self.failed_extensions: dict[str, str] = {}

    async def setup_hook(self) -> None:
        """
        Discord bağlantısı hazır olmadan önce bir kez çalışır.

        Veritabanını hazırlar, commands modüllerini yükler
        ve slash komutlarını senkronize eder.
        """

        logger.info("Bot başlangıç işlemleri başlatıldı")

        await self.create_database_pool()
        await self.load_all_extensions()
        await self.sync_application_commands()

        logger.info("Bot başlangıç işlemleri tamamlandı")

    async def create_database_pool(self) -> None:
        if not DATABASE_URL:
            raise RuntimeError(
                "DATABASE_URL ortam değişkeni eksik."
            )

        logger.info(
            "PostgreSQL bağlantı havuzu oluşturuluyor"
        )

        try:
            self.db_pool = await asyncpg.create_pool(
                dsn=DATABASE_URL,
                min_size=DATABASE_MIN_POOL_SIZE,
                max_size=DATABASE_MAX_POOL_SIZE,
                command_timeout=DATABASE_COMMAND_TIMEOUT,
                timeout=20,
                max_inactive_connection_lifetime=300,
                server_settings={
                    "application_name": "tanzaku_discord_bot",
                    "timezone": "UTC",
                },
            )

            if self.db_pool is None:
                raise RuntimeError(
                    "PostgreSQL bağlantı havuzu oluşturulamadı."
                )

            async with self.db_pool.acquire() as connection:
                await connection.execute("SELECT 1")

                database_name = await connection.fetchval(
                    "SELECT current_database()"
                )

            logger.info(
                "PostgreSQL bağlantısı kuruldu | veritabanı=%s",
                database_name,
            )

        except asyncpg.InvalidPasswordError as exc:
            logger.critical(
                "PostgreSQL kullanıcı adı veya şifresi yanlış"
            )

            raise RuntimeError(
                "PostgreSQL kullanıcı adı veya şifresi yanlış."
            ) from exc

        except asyncpg.InvalidCatalogNameError as exc:
            logger.critical(
                "Belirtilen PostgreSQL veritabanı bulunamadı"
            )

            raise RuntimeError(
                "DATABASE_URL içerisindeki veritabanı bulunamadı."
            ) from exc

        except (
            ConnectionRefusedError,
            TimeoutError,
            OSError,
        ) as exc:
            logger.critical(
                "PostgreSQL sunucusuna bağlanılamadı: %s",
                exc,
            )

            raise RuntimeError(
                "PostgreSQL sunucusuna bağlantı kurulamadı."
            ) from exc

        except asyncpg.PostgresError:
            logger.exception(
                "PostgreSQL bağlantısı sırasında hata oluştu"
            )
            raise

    async def load_all_extensions(self) -> None:
        if not COMMANDS_DIR.exists():
            raise RuntimeError(
                f"commands klasörü bulunamadı: {COMMANDS_DIR}"
            )

        init_file = COMMANDS_DIR / "__init__.py"

        if not init_file.exists():
            logger.warning(
                "commands/__init__.py bulunamadı"
            )

        extension_files = sorted(
            file_path
            for file_path in COMMANDS_DIR.glob("*.py")
            if not file_path.name.startswith("_")
            and file_path.stem != "__init__"
        )

        if not extension_files:
            logger.warning(
                "commands klasöründe eklenti bulunamadı"
            )
            return

        logger.info(
            "%d eklenti yükleniyor",
            len(extension_files),
        )

        for file_path in extension_files:
            extension_name = f"commands.{file_path.stem}"

            try:
                await self.load_extension(extension_name)

            except commands.ExtensionAlreadyLoaded:
                logger.warning(
                    "Eklenti zaten yüklü: %s",
                    extension_name,
                )

            except commands.NoEntryPointError as exc:
                self.failed_extensions[extension_name] = str(exc)

                logger.exception(
                    "Eklentide async setup(bot) bulunamadı: %s",
                    extension_name,
                )

            except commands.ExtensionNotFound as exc:
                self.failed_extensions[extension_name] = str(exc)

                logger.exception(
                    "Eklenti bulunamadı: %s",
                    extension_name,
                )

            except commands.ExtensionFailed as exc:
                original_error = exc.original

                self.failed_extensions[extension_name] = repr(
                    original_error
                )

                logger.error(
                    "Eklenti yüklenirken hata oluştu: %s | hata=%r",
                    extension_name,
                    original_error,
                    exc_info=(
                        type(original_error),
                        original_error,
                        original_error.__traceback__,
                    ),
                )

            except Exception as exc:
                self.failed_extensions[extension_name] = repr(exc)

                logger.error(
                    "Beklenmeyen eklenti hatası: %s",
                    extension_name,
                    exc_info=(
                        type(exc),
                        exc,
                        exc.__traceback__,
                    ),
                )

            else:
                self.loaded_extensions.append(extension_name)

                logger.info(
                    "Eklenti yüklendi: %s",
                    extension_name,
                )

        logger.info(
            "Eklenti yükleme tamamlandı | başarılı=%d | başarısız=%d",
            len(self.loaded_extensions),
            len(self.failed_extensions),
        )

        if self.failed_extensions:
            for extension_name, error_message in (
                self.failed_extensions.items()
            ):
                logger.error(
                    "Başarısız eklenti | %s | %s",
                    extension_name,
                    error_message,
                )

            if STRICT_EXTENSION_LOADING:
                failed_names = ", ".join(
                    self.failed_extensions
                )

                raise RuntimeError(
                    "Hatalı eklentiler bulundu: "
                    f"{failed_names}"
                )

    async def sync_application_commands(self) -> None:
        try:
            if DEV_GUILD_ID is not None:
                guild_object = discord.Object(
                    id=DEV_GUILD_ID
                )

                self.tree.copy_global_to(
                    guild=guild_object
                )

                synced_commands = await self.tree.sync(
                    guild=guild_object
                )

                logger.info(
                    "%d uygulama komutu geliştirme sunucusuna "
                    "senkronize edildi | guild_id=%s",
                    len(synced_commands),
                    DEV_GUILD_ID,
                )

            else:
                synced_commands = await self.tree.sync()

                logger.info(
                    "%d global uygulama komutu senkronize edildi",
                    len(synced_commands),
                )

        except discord.Forbidden:
            logger.exception(
                "Slash komut senkronizasyon yetkisi yok. "
                "Botu applications.commands yetkisiyle davet et."
            )
            raise

        except discord.HTTPException:
            logger.exception(
                "Discord API komut senkronizasyon hatası"
            )
            raise

    async def close(self) -> None:
        logger.info("Bot kapatma işlemi başlatıldı")

        if self.db_pool is not None:
            try:
                await self.db_pool.close()

                logger.info(
                    "PostgreSQL bağlantı havuzu kapatıldı"
                )

            except Exception:
                logger.exception(
                    "PostgreSQL pool kapatılırken hata oluştu"
                )

            finally:
                self.db_pool = None

        await super().close()

        logger.info("Bot bağlantısı kapatıldı")

    async def on_ready(self) -> None:
        if self.user is None:
            logger.warning(
                "Bot hazır ancak kullanıcı bilgisi alınamadı"
            )
            return

        logger.info(
            "Bot hazır | kullanıcı=%s | id=%s | sunucu=%d",
            self.user,
            self.user.id,
            len(self.guilds),
        )

        try:
            await self.change_presence(
                status=discord.Status.online,
                activity=discord.Activity(
                    type=discord.ActivityType.watching,
                    name="Tanzaku sistemlerini",
                ),
            )

        except discord.HTTPException:
            logger.exception(
                "Bot durumu güncellenemedi"
            )

    async def on_disconnect(self) -> None:
        logger.warning(
            "Discord bağlantısı kesildi"
        )

    async def on_resumed(self) -> None:
        logger.info(
            "Discord oturumu yeniden devam ettirildi"
        )

    async def on_error(
        self,
        event_method: str,
        *args: object,
        **kwargs: object,
    ) -> None:
        logger.error(
            "Discord event hatası | event=%s",
            event_method,
            exc_info=sys.exc_info(),
        )


bot = TanzakuBot()


# =========================================================
# PREFIX KOMUT HATALARI
# =========================================================

@bot.event
async def on_command_error(
    ctx: commands.Context[TanzakuBot],
    error: commands.CommandError,
) -> None:
    if ctx.command and ctx.command.has_error_handler():
        return

    if ctx.cog and ctx.cog.has_error_handler():
        return

    original_error = (
        error.original
        if isinstance(error, commands.CommandInvokeError)
        else error
    )

    if isinstance(original_error, commands.CommandNotFound):
        return

    if isinstance(
        original_error,
        commands.MissingRequiredArgument,
    ):
        await ctx.send(
            f"Eksik parametre: `{original_error.param.name}`",
            delete_after=10,
        )
        return

    if isinstance(original_error, commands.BadArgument):
        await ctx.send(
            "Gönderilen komut parametrelerinden biri geçersiz.",
            delete_after=10,
        )
        return

    if isinstance(
        original_error,
        commands.CommandOnCooldown,
    ):
        await ctx.send(
            "Bu komutu tekrar kullanmak için "
            f"{original_error.retry_after:.1f} saniye beklemelisin.",
            delete_after=10,
        )
        return

    if isinstance(
        original_error,
        commands.MissingPermissions,
    ):
        await ctx.send(
            "Bu komutu kullanmak için gerekli yetkilere sahip değilsin.",
            delete_after=10,
        )
        return

    if isinstance(
        original_error,
        commands.BotMissingPermissions,
    ):
        missing_permissions = ", ".join(
            original_error.missing_permissions
        )

        await ctx.send(
            "Botun eksik yetkileri var: "
            f"`{missing_permissions}`",
            delete_after=15,
        )
        return

    if isinstance(
        original_error,
        commands.NoPrivateMessage,
    ):
        await ctx.send(
            "Bu komut yalnızca sunucularda kullanılabilir.",
            delete_after=10,
        )
        return

    logger.error(
        "Prefix komut hatası | komut=%s | kullanıcı=%s | "
        "kullanıcı_id=%s | sunucu_id=%s",
        (
            ctx.command.qualified_name
            if ctx.command
            else "bilinmeyen"
        ),
        ctx.author,
        ctx.author.id,
        ctx.guild.id if ctx.guild else None,
        exc_info=(
            type(original_error),
            original_error,
            original_error.__traceback__,
        ),
    )

    try:
        await ctx.send(
            "Komut çalıştırılırken beklenmeyen bir hata oluştu.",
            delete_after=15,
        )

    except discord.HTTPException:
        logger.exception(
            "Prefix hata mesajı gönderilemedi"
        )


# =========================================================
# SLASH KOMUT HATALARI
# =========================================================

async def send_interaction_message(
    interaction: discord.Interaction,
    message: str,
) -> None:
    try:
        if interaction.response.is_done():
            await interaction.followup.send(
                message,
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                message,
                ephemeral=True,
            )

    except discord.HTTPException:
        logger.exception(
            "Interaction hata mesajı gönderilemedi"
        )


@bot.tree.error
async def on_app_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError,
) -> None:
    original_error = (
        error.original
        if isinstance(
            error,
            app_commands.CommandInvokeError,
        )
        else error
    )

    if isinstance(
        original_error,
        app_commands.CommandOnCooldown,
    ):
        await send_interaction_message(
            interaction,
            "Bu komutu tekrar kullanmak için "
            f"{original_error.retry_after:.1f} saniye beklemelisin.",
        )
        return

    if isinstance(
        original_error,
        app_commands.MissingPermissions,
    ):
        await send_interaction_message(
            interaction,
            "Bu komutu kullanmak için gerekli yetkilere sahip değilsin.",
        )
        return

    if isinstance(
        original_error,
        app_commands.BotMissingPermissions,
    ):
        missing_permissions = ", ".join(
            original_error.missing_permissions
        )

        await send_interaction_message(
            interaction,
            "Botun eksik yetkileri var: "
            f"`{missing_permissions}`",
        )
        return

    if isinstance(
        original_error,
        app_commands.NoPrivateMessage,
    ):
        await send_interaction_message(
            interaction,
            "Bu komut yalnızca sunucularda kullanılabilir.",
        )
        return

    if isinstance(
        original_error,
        app_commands.CheckFailure,
    ):
        await send_interaction_message(
            interaction,
            "Bu komutu kullanma yetkin bulunmuyor.",
        )
        return

    command_name = (
        interaction.command.qualified_name
        if interaction.command
        else "bilinmeyen"
    )

    logger.error(
        "Slash komut hatası | komut=%s | kullanıcı=%s | "
        "kullanıcı_id=%s | sunucu_id=%s | kanal_id=%s",
        command_name,
        interaction.user,
        interaction.user.id,
        interaction.guild_id,
        interaction.channel_id,
        exc_info=(
            type(original_error),
            original_error,
            original_error.__traceback__,
        ),
    )

    if DEBUG_MODE:
        message = (
            "Komut çalıştırılırken hata oluştu:\n"
            f"```py\n"
            f"{type(original_error).__name__}: "
            f"{original_error}\n"
            f"```"
        )
    else:
        message = (
            "Komut çalıştırılırken beklenmeyen bir hata oluştu. "
            "Hata kayıt altına alındı."
        )

    await send_interaction_message(
        interaction,
        message,
    )


# =========================================================
# ASYNCIO HATA YÖNETİMİ
# =========================================================

def asyncio_exception_handler(
    loop: asyncio.AbstractEventLoop,
    context: dict[str, object],
) -> None:
    exception = context.get("exception")

    message = str(
        context.get(
            "message",
            "Bilinmeyen AsyncIO hatası",
        )
    )

    if isinstance(exception, BaseException):
        logger.error(
            "AsyncIO görev hatası: %s",
            message,
            exc_info=(
                type(exception),
                exception,
                exception.__traceback__,
            ),
        )

    else:
        logger.error(
            "AsyncIO görev hatası: %s | context=%r",
            message,
            context,
        )


# =========================================================
# YAPILANDIRMA KONTROLÜ
# =========================================================

def validate_configuration() -> None:
    """
    Railway'de fiziksel .env dosyası aranmaz.

    Yalnızca gereken ortam değişkenlerinin mevcut olup
    olmadığı kontrol edilir.
    """

    errors: list[str] = []

    if not TOKEN:
        errors.append(
            "DISCORD_TOKEN ortam değişkeni eksik."
        )

    if not DATABASE_URL:
        errors.append(
            "DATABASE_URL ortam değişkeni eksik."
        )

    if BOT_OWNER_ID is None:
        errors.append(
            "BOT_OWNER_ID ortam değişkeni eksik veya geçersiz."
        )

    if DATABASE_MIN_POOL_SIZE > DATABASE_MAX_POOL_SIZE:
        errors.append(
            "DATABASE_MIN_POOL_SIZE, "
            "DATABASE_MAX_POOL_SIZE değerinden büyük olamaz."
        )

    if not COMMANDS_DIR.exists():
        errors.append(
            f"commands klasörü bulunamadı: {COMMANDS_DIR}"
        )

    if errors:
        formatted_errors = "\n".join(
            f"- {error}"
            for error in errors
        )

        raise RuntimeError(
            "Yapılandırma hataları tespit edildi:\n"
            f"{formatted_errors}"
        )


# =========================================================
# ANA BAŞLATMA
# =========================================================

async def main() -> None:
    validate_configuration()

    loop = asyncio.get_running_loop()
    loop.set_exception_handler(
        asyncio_exception_handler
    )

    logger.info("=" * 60)
    logger.info("Tanzaku başlatılıyor")
    logger.info(
        "Python sürümü: %s",
        sys.version.split()[0],
    )
    logger.info(
        "discord.py sürümü: %s",
        discord.__version__,
    )
    logger.info(
        "Prefix: %r",
        PREFIX,
    )
    logger.info(
        "Debug modu: %s",
        DEBUG_MODE,
    )
    logger.info(
        "Message content intent: %s",
        MESSAGE_CONTENT_INTENT,
    )
    logger.info(
        "Members intent: %s",
        MEMBERS_INTENT,
    )
    logger.info(
        "Sunucu izin sistemi: %s",
        GUILD_ALLOWLIST_ENABLED,
    )
    logger.info(
        "Bootstrap sunucu sayısı: %d",
        len(BOOTSTRAP_GUILD_IDS),
    )
    logger.info(
        "Slash sync modu: %s",
        (
            f"Geliştirme sunucusu ({DEV_GUILD_ID})"
            if DEV_GUILD_ID
            else "Global"
        ),
    )
    logger.info("=" * 60)

    try:
        async with bot:
            await bot.start(TOKEN)

    except discord.LoginFailure:
        logger.critical(
            "Discord token geçersiz. "
            "Railway DISCORD_TOKEN değişkenini kontrol et.",
            exc_info=True,
        )
        raise

    except discord.PrivilegedIntentsRequired:
        logger.critical(
            "Discord Developer Portal üzerinden gerekli "
            "Privileged Gateway Intents seçenekleri açılmamış.",
            exc_info=True,
        )
        raise

    except asyncio.CancelledError:
        logger.info(
            "Bot ana görevi iptal edildi"
        )
        raise

    except Exception:
        logger.critical(
            "Bot başlatılırken kritik hata oluştu",
            exc_info=True,
        )
        raise

    finally:
        logger.info(
            "Bot işlemi sona erdi"
        )


if __name__ == "__main__":
    try:
        asyncio.run(main())

    except KeyboardInterrupt:
        logger.info(
            "Program kullanıcı tarafından kapatıldı"
        )

    except Exception:
        logger.critical(
            "Program kritik hata nedeniyle kapatıldı",
            exc_info=True,
        )

        sys.exit(1)