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

load_dotenv(ENV_FILE)


# =========================================================
# ORTAM DEĞİŞKENİ YARDIMCILARI
# =========================================================

def get_env_bool(name: str, default: bool = False) -> bool:
    """
    .env içerisindeki true/false değerlerini güvenli şekilde okur.
    """

    value = os.getenv(name)

    if value is None:
        return default

    return value.strip().lower() in {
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
    """
    .env içerisindeki tam sayı değerlerini doğrulayarak okur.
    """

    raw_value = os.getenv(name)

    if raw_value is None or not raw_value.strip():
        return default

    try:
        value = int(raw_value)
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


TOKEN: Final[str | None] = os.getenv("DISCORD_TOKEN")
DATABASE_URL: Final[str | None] = os.getenv("DATABASE_URL")
PREFIX: Final[str] = os.getenv("PREFIX", "!")

DEBUG_MODE: Final[bool] = get_env_bool("DEBUG_MODE", False)
MEMBERS_INTENT: Final[bool] = get_env_bool("MEMBERS_INTENT", True)
MESSAGE_CONTENT_INTENT: Final[bool] = get_env_bool(
    "MESSAGE_CONTENT_INTENT",
    True,
)

STRICT_EXTENSION_LOADING: Final[bool] = get_env_bool(
    "STRICT_EXTENSION_LOADING",
    False,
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

_raw_dev_guild_id = os.getenv("DEV_GUILD_ID")

try:
    DEV_GUILD_ID: Final[int | None] = (
        int(_raw_dev_guild_id)
        if _raw_dev_guild_id and _raw_dev_guild_id.strip()
        else None
    )
except ValueError as exc:
    raise RuntimeError(
        "DEV_GUILD_ID geçerli bir Discord sunucu ID'si olmalıdır."
    ) from exc


# =========================================================
# LOGLAMA SİSTEMİ
# =========================================================

def configure_logging() -> logging.Logger:
    """
    Konsola ve logs/bot.log dosyasına log yazar.

    Dosya 5 MB olduğunda yedeklenir.
    En fazla 5 eski log dosyası tutulur.
    """

    log_level = logging.DEBUG if DEBUG_MODE else logging.INFO

    formatter = logging.Formatter(
        fmt=(
            "%(asctime)s | %(levelname)-8s | "
            "%(name)s | %(filename)s:%(lineno)d | %(message)s"
        ),
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    root_logger = logging.getLogger()
    root_logger.setLevel(log_level)

    # Dosya yeniden import edilirse aynı handler'ları tekrar ekleme.
    if not root_logger.handlers:
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setLevel(log_level)
        console_handler.setFormatter(formatter)

        file_handler = RotatingFileHandler(
            filename=LOGS_DIR / "bot.log",
            maxBytes=5 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setLevel(log_level)
        file_handler.setFormatter(formatter)

        root_logger.addHandler(console_handler)
        root_logger.addHandler(file_handler)

    # Discord kütüphanesinin aşırı bağlantı loglarını azaltır.
    logging.getLogger("discord.gateway").setLevel(logging.INFO)
    logging.getLogger("discord.client").setLevel(logging.INFO)

    if not DEBUG_MODE:
        logging.getLogger("asyncio").setLevel(logging.WARNING)

    return logging.getLogger("discord_bot")


logger = configure_logging()


# =========================================================
# BOT SINIFI
# =========================================================

class DiscordBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()

        # Prefix komutları ve mesaj koruma sistemleri için gerekir.
        intents.message_content = MESSAGE_CONTENT_INTENT

        # Üye girişleri, roller, ban koruması ve moderasyon için gerekir.
        intents.members = MEMBERS_INTENT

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

        # Eski modüller bunu kullanıyorsa uyumluluk korunur.
        self.postgres_dsn: str | None = DATABASE_URL

        # Yeni modüller doğrudan db_pool kullanmalıdır.
        self.db_pool: asyncpg.Pool | None = None

        self.loaded_extensions: list[str] = []
        self.failed_extensions: dict[str, str] = {}

    async def setup_hook(self) -> None:
        """
        Bot Discord'a tamamen bağlanmadan önce bir kez çalışır.

        on_ready gibi yeniden bağlantılarda tekrar çalışmaz.
        """

        logger.info("Bot başlangıç işlemleri başlatıldı")

        await self.create_database_pool()
        await self.load_all_extensions()
        await self.sync_application_commands()

        logger.info("Bot başlangıç işlemleri tamamlandı")

    async def create_database_pool(self) -> None:
        """
        PostgreSQL connection pool oluşturur.

        Her sorguda yeniden bağlantı açmak yerine mevcut bağlantıları
        yeniden kullanır. Bu yöntem daha hızlı ve daha kararlıdır.
        """

        if not DATABASE_URL:
            raise RuntimeError(
                ".env dosyasında DATABASE_URL bulunamadı."
            )

        logger.info("PostgreSQL bağlantı havuzu oluşturuluyor")

        try:
            self.db_pool = await asyncpg.create_pool(
                dsn=DATABASE_URL,
                min_size=DATABASE_MIN_POOL_SIZE,
                max_size=DATABASE_MAX_POOL_SIZE,
                command_timeout=DATABASE_COMMAND_TIMEOUT,
                timeout=15,
                max_inactive_connection_lifetime=300,
                server_settings={
                    "application_name": "discord_bot",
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

                postgres_version = await connection.fetchval(
                    "SELECT version()"
                )

            logger.info(
                "PostgreSQL bağlantısı başarılı | veritabanı=%s",
                database_name,
            )

            logger.debug(
                "PostgreSQL sürümü: %s",
                postgres_version,
            )

        except asyncpg.InvalidPasswordError as exc:
            logger.critical(
                "PostgreSQL şifresi yanlış. DATABASE_URL kontrol edilmeli."
            )
            raise RuntimeError(
                "PostgreSQL kullanıcı adı veya şifresi hatalı."
            ) from exc

        except asyncpg.InvalidCatalogNameError as exc:
            logger.critical(
                "DATABASE_URL içerisindeki veritabanı bulunamadı."
            )
            raise RuntimeError(
                "Belirtilen PostgreSQL veritabanı mevcut değil."
            ) from exc

        except (
            ConnectionRefusedError,
            TimeoutError,
            OSError,
        ) as exc:
            logger.critical(
                "PostgreSQL sunucusuna erişilemiyor: %s",
                exc,
            )
            raise RuntimeError(
                "PostgreSQL sunucusuna bağlantı kurulamadı."
            ) from exc

        except asyncpg.PostgresError as exc:
            logger.critical(
                "PostgreSQL bağlantı hatası: %s",
                exc,
                exc_info=True,
            )
            raise

    async def load_all_extensions(self) -> None:
        """
        commands klasöründeki bütün Python modüllerini yükler.
        """

        if not COMMANDS_DIR.exists():
            raise RuntimeError(
                f"commands klasörü bulunamadı: {COMMANDS_DIR}"
            )

        init_file = COMMANDS_DIR / "__init__.py"

        if not init_file.exists():
            logger.warning(
                "commands/__init__.py bulunamadı. "
                "Import sorunlarını önlemek için oluşturulması önerilir."
            )

        extension_files = sorted(COMMANDS_DIR.glob("*.py"))

        valid_extension_files = [
            file_path
            for file_path in extension_files
            if not file_path.name.startswith("_")
            and file_path.stem != "__init__"
        ]

        if not valid_extension_files:
            logger.warning(
                "commands klasöründe yüklenecek modül bulunamadı."
            )
            return

        logger.info(
            "%d eklenti yüklenmeye hazırlanıyor",
            len(valid_extension_files),
        )

        for file_path in valid_extension_files:
            extension = f"commands.{file_path.stem}"

            try:
                await self.load_extension(extension)

            except commands.ExtensionAlreadyLoaded:
                logger.warning(
                    "Eklenti zaten yüklü: %s",
                    extension,
                )

            except commands.ExtensionNotFound as exc:
                self.failed_extensions[extension] = str(exc)

                logger.exception(
                    "Eklenti bulunamadı: %s",
                    extension,
                )

            except commands.NoEntryPointError as exc:
                self.failed_extensions[extension] = str(exc)

                logger.exception(
                    "Eklentide async setup(bot) fonksiyonu yok: %s",
                    extension,
                )

            except commands.ExtensionFailed as exc:
                original_error = exc.original
                self.failed_extensions[extension] = repr(original_error)

                logger.error(
                    "Eklenti çalıştırılırken hata oluştu: %s | hata=%r",
                    extension,
                    original_error,
                    exc_info=(
                        type(original_error),
                        original_error,
                        original_error.__traceback__,
                    ),
                )

            except Exception as exc:
                self.failed_extensions[extension] = repr(exc)

                logger.error(
                    "Beklenmeyen eklenti yükleme hatası: %s",
                    extension,
                    exc_info=(
                        type(exc),
                        exc,
                        exc.__traceback__,
                    ),
                )

            else:
                self.loaded_extensions.append(extension)

                logger.info(
                    "Eklenti başarıyla yüklendi: %s",
                    extension,
                )

        logger.info(
            "Eklenti yükleme tamamlandı | başarılı=%d | başarısız=%d",
            len(self.loaded_extensions),
            len(self.failed_extensions),
        )

        if self.failed_extensions:
            for extension, error in self.failed_extensions.items():
                logger.error(
                    "Başarısız eklenti özeti | %s | %s",
                    extension,
                    error,
                )

            if STRICT_EXTENSION_LOADING:
                failed_names = ", ".join(
                    self.failed_extensions.keys()
                )

                raise RuntimeError(
                    "STRICT_EXTENSION_LOADING aktif olduğu için "
                    f"bot başlatılmadı. Hatalı eklentiler: {failed_names}"
                )

    async def sync_application_commands(self) -> None:
        """
        Slash komutlarını Discord ile senkronize eder.

        DEV_GUILD_ID varsa yalnızca geliştirme sunucusuna sync yapılır.
        Geliştirme sunucusu sync işlemleri genellikle anında görünür.
        """

        try:
            if DEV_GUILD_ID:
                guild = discord.Object(id=DEV_GUILD_ID)

                # Global tanımlanan komutları geliştirme sunucusuna kopyalar.
                self.tree.copy_global_to(guild=guild)

                synced_commands = await self.tree.sync(guild=guild)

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

        except discord.Forbidden as exc:
            logger.critical(
                "Slash komutlarını senkronize etme yetkisi yok. "
                "Bot davetinde applications.commands yetkisi bulunmalı.",
                exc_info=True,
            )
            raise

        except discord.HTTPException as exc:
            logger.error(
                "Discord API slash komut senkronizasyon hatası: %s",
                exc,
                exc_info=True,
            )
            raise

    async def close(self) -> None:
        """
        Bot kapanırken veritabanı bağlantılarını güvenli şekilde kapatır.
        """

        logger.info("Bot kapatma işlemi başlatıldı")

        if self.db_pool is not None:
            try:
                await self.db_pool.close()
                logger.info("PostgreSQL bağlantı havuzu kapatıldı")
            except Exception:
                logger.exception(
                    "PostgreSQL bağlantı havuzu kapatılırken hata oluştu"
                )
            finally:
                self.db_pool = None

        await super().close()

        logger.info("Discord bağlantısı kapatıldı")

    async def on_ready(self) -> None:
        """
        Discord bağlantısı hazır olduğunda çalışır.

        Burada sync veya extension yükleme yapılmaz.
        Çünkü yeniden bağlantıda on_ready tekrar çalışabilir.
        """

        if self.user is None:
            logger.warning(
                "on_ready çalıştı ancak bot kullanıcısı bulunamadı"
            )
            return

        logger.info(
            "Bot kullanıma hazır | kullanıcı=%s | id=%s | sunucu=%d",
            self.user,
            self.user.id,
            len(self.guilds),
        )

        activity = discord.Activity(
            type=discord.ActivityType.watching,
            name="sunucu güvenliğini",
        )

        try:
            await self.change_presence(
                status=discord.Status.online,
                activity=activity,
            )
        except discord.HTTPException:
            logger.exception("Bot durumu güncellenemedi")

    async def on_resumed(self) -> None:
        logger.warning(
            "Discord oturumu yeniden devam ettirildi"
        )

    async def on_disconnect(self) -> None:
        logger.warning(
            "Discord bağlantısı geçici olarak kesildi"
        )

    async def on_error(
        self,
        event_method: str,
        *args: object,
        **kwargs: object,
    ) -> None:
        """
        Event fonksiyonlarında yakalanmamış hataları loglar.
        """

        logger.error(
            "Discord event hatası | event=%s",
            event_method,
            exc_info=sys.exc_info(),
        )


bot = DiscordBot()


# =========================================================
# PREFIX KOMUT HATA YÖNETİMİ
# =========================================================

@bot.event
async def on_command_error(
    ctx: commands.Context[DiscordBot],
    error: commands.CommandError,
) -> None:
    """
    Prefix komutlarında oluşan hataları kullanıcıya ve loglara aktarır.
    """

    # Komut içerisinde özel hata yönetimi varsa tekrar işlem yapma.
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

    if isinstance(original_error, commands.MissingRequiredArgument):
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

    if isinstance(original_error, commands.CommandOnCooldown):
        await ctx.send(
            f"Bu komutu tekrar kullanmak için "
            f"{original_error.retry_after:.1f} saniye beklemelisin.",
            delete_after=10,
        )
        return

    if isinstance(original_error, commands.MissingPermissions):
        await ctx.send(
            "Bu komutu kullanmak için gerekli yetkilere sahip değilsin.",
            delete_after=10,
        )
        return

    if isinstance(original_error, commands.BotMissingPermissions):
        missing = ", ".join(original_error.missing_permissions)

        await ctx.send(
            f"Bu işlemi gerçekleştirmek için botun eksik yetkileri var: "
            f"`{missing}`",
            delete_after=15,
        )
        return

    if isinstance(original_error, commands.NoPrivateMessage):
        await ctx.send(
            "Bu komut yalnızca sunucularda kullanılabilir.",
            delete_after=10,
        )
        return

    logger.error(
        "Prefix komut hatası | komut=%s | kullanıcı=%s | "
        "kullanıcı_id=%s | sunucu_id=%s",
        ctx.command.qualified_name if ctx.command else "bilinmeyen",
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
            "Komut çalıştırılırken beklenmeyen bir hata oluştu. "
            "Hata ayrıntıları kayıt altına alındı.",
            delete_after=15,
        )
    except discord.HTTPException:
        logger.exception(
            "Prefix komut hata mesajı kullanıcıya gönderilemedi"
        )


# =========================================================
# SLASH KOMUT HATA YÖNETİMİ
# =========================================================

async def send_interaction_error(
    interaction: discord.Interaction,
    message: str,
) -> None:
    """
    Interaction daha önce cevaplandıysa followup,
    cevaplanmadıysa normal response gönderir.
    """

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
            "Slash komut hata mesajı kullanıcıya gönderilemedi"
        )


@bot.tree.error
async def on_app_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError,
) -> None:
    """
    Slash komutları ve Context Menu komutlarındaki hataları yakalar.
    """

    original_error = (
        error.original
        if isinstance(error, app_commands.CommandInvokeError)
        else error
    )

    if isinstance(original_error, app_commands.CommandOnCooldown):
        await send_interaction_error(
            interaction,
            f"Bu komutu tekrar kullanmak için "
            f"{original_error.retry_after:.1f} saniye beklemelisin.",
        )
        return

    if isinstance(original_error, app_commands.MissingPermissions):
        await send_interaction_error(
            interaction,
            "Bu komutu kullanmak için gerekli yetkilere sahip değilsin.",
        )
        return

    if isinstance(original_error, app_commands.BotMissingPermissions):
        missing = ", ".join(original_error.missing_permissions)

        await send_interaction_error(
            interaction,
            f"Botun bu işlem için eksik yetkileri var: `{missing}`",
        )
        return

    if isinstance(original_error, app_commands.NoPrivateMessage):
        await send_interaction_error(
            interaction,
            "Bu komut yalnızca sunucularda kullanılabilir.",
        )
        return

    if isinstance(original_error, app_commands.CheckFailure):
        await send_interaction_error(
            interaction,
            "Bu komutu kullanma şartlarını karşılamıyorsun.",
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
        error_message = (
            "Komut çalıştırılırken bir hata oluştu.\n"
            f"```py\n"
            f"{type(original_error).__name__}: {original_error}\n"
            f"```"
        )
    else:
        error_message = (
            "Komut çalıştırılırken beklenmeyen bir hata oluştu. "
            "Hata ayrıntıları kayıt altına alındı."
        )

    await send_interaction_error(
        interaction,
        error_message,
    )


# =========================================================
# ASYNCIO HATA YÖNETİMİ
# =========================================================

def asyncio_exception_handler(
    loop: asyncio.AbstractEventLoop,
    context: dict[str, object],
) -> None:
    """
    create_task ile başlatılmış ve await edilmemiş görevlerdeki
    yakalanmamış hataları loglar.
    """

    exception = context.get("exception")
    message = context.get(
        "message",
        "Bilinmeyen AsyncIO hatası",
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
    errors: list[str] = []

    if not ENV_FILE.exists():
        errors.append(
            f".env dosyası bulunamadı: {ENV_FILE}"
        )

    if not TOKEN:
        errors.append(
            ".env dosyasında DISCORD_TOKEN eksik."
        )

    if not DATABASE_URL:
        errors.append(
            ".env dosyasında DATABASE_URL eksik."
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
    loop.set_exception_handler(asyncio_exception_handler)

    logger.info("=" * 60)
    logger.info("Discord bot başlatılıyor")
    logger.info("Python sürümü: %s", sys.version.split()[0])
    logger.info("discord.py sürümü: %s", discord.__version__)
    logger.info("Prefix: %r", PREFIX)
    logger.info("Debug modu: %s", DEBUG_MODE)
    logger.info("Members intent: %s", MEMBERS_INTENT)
    logger.info(
        "Message content intent: %s",
        MESSAGE_CONTENT_INTENT,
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
            await bot.start(TOKEN)  # type: ignore[arg-type]

    except discord.LoginFailure:
        logger.critical(
            "Discord token geçersiz. DISCORD_TOKEN kontrol edilmeli.",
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

    except KeyboardInterrupt:
        logger.info(
            "Kullanıcı botu klavyeden durdurdu"
        )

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
        logger.info("Bot işlemi sona erdi")


if __name__ == "__main__":
    try:
        asyncio.run(main())

    except KeyboardInterrupt:
        logger.info("Program kapatıldı")

    except Exception:
        logger.critical(
            "Program kritik hata nedeniyle kapatıldı",
            exc_info=True,
        )

        # Hosting servislerinin işlemin başarısız olduğunu
        # anlayabilmesi için hata koduyla çıkar.
        sys.exit(1)
