
from __future__ import annotations

import importlib
import inspect
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from config import KURULUM_PANEL_IMAGE_URL


logger = logging.getLogger("discord_bot.kurulum")


# =========================================================
# Yardımcı modeller
# =========================================================


@dataclass(frozen=True, slots=True)
class SystemDefinition:
    key: str
    label: str
    description: str
    emoji: str

    module_path: str
    opener_names: tuple[str, ...]

    cog_names: tuple[str, ...]


class SystemState(Enum):
    ACTIVE = "active"
    INACTIVE = "inactive"
    CONFIGURED = "configured"
    NOT_LOADED = "not_loaded"
    UNKNOWN = "unknown"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class SystemStatus:
    state: SystemState
    text: str


# =========================================================
# Merkezi sistem tanımları
# =========================================================


SYSTEMS: tuple[SystemDefinition, ...] = (
    SystemDefinition(
        key="partner",
        label="Otomatik Partnerlik Sistemi",
        description="Partner kanalı, yetkili rolü ve partner metni ayarları",
        emoji="🤝",
        module_path="commands.partner",
        opener_names=(
            "open_partner_setup_panel",
            "open_setup_panel",
        ),
        cog_names=(
            "PartnerCog",
            "Partner",
            "OtomatikPartnerlik",
        ),
    ),
    SystemDefinition(
        key="partner_sayac",
        label="Partnerlik İstatistik Sistemi",
        description="Partner kanalına gönderilen mesajları ve işlemleri sayar",
        emoji="📊",
        module_path="commands.takip",
        opener_names=(
            "open_partner_sayac_setup_panel",
            "open_setup_panel",
        ),
        cog_names=(
            "PartnerSayacCog",
            "PartnerSayac",
            "TakipCog",
            "Takip",
        ),
    ),
    SystemDefinition(
        key="moderasyon",
        label="Yetkili Moderasyon Sistemi",
        description="Yetkili rolü, susturma rolü ve log kanalı ayarları",
        emoji="🛡️",
        module_path="commands.yetkili",
        opener_names=(
            "open_moderation_setup_panel",
            "open_setup_panel",
        ),
        cog_names=(
            "YetkiliCog",
            "ModerasyonCog",
            "Yetkili",
            "Moderasyon",
        ),
    ),
    SystemDefinition(
        key="channels",
        label="Özel Sesli Oda Sistemi",
        description="Katılma kanalı, kategori ve topluluk rolü ayarları",
        emoji="🎙️",
        module_path="commands.channels",
        opener_names=(
            "open_setup_panel",
            "open_channels_setup_panel",
        ),
        cog_names=(
            "VoiceChannels",
            "ChannelsCog",
            "PrivateVoiceCog",
            "OzelSesliOda",
            "Channels",
        ),
    ),
    SystemDefinition(
        key="koruma",
        label="Tanzaku Koruma Sistemleri",
        description="Gelişmiş sohbet, üye ve sunucu koruma kalkanları",
        emoji="🔰",
        module_path="commands.koruma",
        opener_names=(
            "open_koruma_setup_panel",
            "open_setup_panel",
        ),
        cog_names=(
            "TanzakuKoruma",
            "KorumaCog",
            "Koruma",
        ),
    ),
)


SYSTEM_MAP: dict[str, SystemDefinition] = {
    system.key: system for system in SYSTEMS
}


# =========================================================
# Genel yardımcı fonksiyonlar
# =========================================================


def _normalize_image_url(url: str | None) -> str:
    normalized = (url or "").strip()

    if not normalized:
        return ""

    if not normalized.startswith(("https://", "http://")):
        logger.warning(
            "Kurulum paneli görsel bağlantısı geçersiz: %s",
            normalized,
        )
        return ""

    if "cdn.discordapp.com/attachments/" in normalized:
        return normalized.split("?", 1)[0]

    if "media.discordapp.net/attachments/" in normalized:
        return normalized.split("?", 1)[0]

    return normalized


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value

    return value


async def _send_ephemeral(
    interaction: discord.Interaction,
    content: str,
) -> None:
    if interaction.response.is_done():
        await interaction.followup.send(
            content,
            ephemeral=True,
        )
        return

    await interaction.response.send_message(
        content,
        ephemeral=True,
    )


def _status_from_value(value: Any) -> SystemStatus | None:
    """
    Farklı sistemlerin döndürdüğü durum verilerini ortak formata çevirir.

    Desteklenen örnekler:
        True
        False
        {"enabled": True}
        {"active": False}
        {"status": "active"}
        object.enabled
    """

    if isinstance(value, bool):
        if value:
            return SystemStatus(
                SystemState.ACTIVE,
                "🟢 Aktif",
            )

        return SystemStatus(
            SystemState.INACTIVE,
            "🔴 Kapalı",
        )

    if isinstance(value, int) and value in (0, 1):
        return _status_from_value(bool(value))

    if isinstance(value, str):
        normalized = value.strip().lower()

        inactive_values = {
            "false",
            "off",
            "disabled",
            "inactive",
            "kapalı",
            "kapali",
            "pasif",
            "devre dışı",
            "devre disi",
        }

        active_values = {
            "true",
            "on",
            "enabled",
            "active",
            "aktif",
            "açık",
            "acik",
        }

        if normalized in inactive_values:
            return SystemStatus(
                SystemState.INACTIVE,
                "🔴 Kapalı",
            )

        if normalized in active_values:
            return SystemStatus(
                SystemState.ACTIVE,
                "🟢 Aktif",
            )

    if isinstance(value, Mapping):
        status_keys = (
            "enabled",
            "is_enabled",
            "active",
            "is_active",
            "status",
        )

        for key in status_keys:
            if key not in value:
                continue

            normalized_status = _status_from_value(value[key])

            if normalized_status is not None:
                return normalized_status

        configured_keys = (
            "configured",
            "is_configured",
            "setup_completed",
        )

        for key in configured_keys:
            if key not in value:
                continue

            configured = value[key]

            if configured is True:
                return SystemStatus(
                    SystemState.CONFIGURED,
                    "🟡 Yapılandırıldı",
                )

        nested_keys = (
            "settings",
            "config",
            "data",
        )

        for key in nested_keys:
            if key not in value:
                continue

            nested_status = _status_from_value(value[key])

            if nested_status is not None:
                return nested_status

    for attribute_name in (
        "enabled",
        "is_enabled",
        "active",
        "is_active",
        "status",
    ):
        if not hasattr(value, attribute_name):
            continue

        attribute_value = getattr(value, attribute_name)

        if callable(attribute_value):
            continue

        normalized_status = _status_from_value(attribute_value)

        if normalized_status is not None:
            return normalized_status

    return None


# =========================================================
# Kurulum seçim menüsü
# =========================================================


class KurulumSelect(discord.ui.Select):
    def __init__(self) -> None:
        options = [
            discord.SelectOption(
                label=system.label,
                value=system.key,
                description=system.description[:100],
                emoji=system.emoji,
            )
            for system in SYSTEMS
        ]

        super().__init__(
            placeholder="Kurmak istediğiniz sistemi seçin...",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )

    async def callback(
        self,
        interaction: discord.Interaction,
    ) -> None:
        view = self.view

        if not isinstance(view, MerkeziKurulumView):
            await _send_ephemeral(
                interaction,
                "❌ Kurulum görünümü okunamadı.",
            )
            return

        selected_key = self.values[0]

        await view.cog.open_system_panel(
            interaction=interaction,
            system_key=selected_key,
        )


# =========================================================
# Kurulum paneli görünümü
# =========================================================


class MerkeziKurulumView(discord.ui.View):
    def __init__(
        self,
        cog: KurulumCog,
        owner_id: int,
        guild_id: int,
    ) -> None:
        super().__init__(timeout=600)

        self.cog = cog
        self.owner_id = owner_id
        self.guild_id = guild_id
        self.message: discord.InteractionMessage | None = None

        self.add_item(KurulumSelect())

    async def interaction_check(
        self,
        interaction: discord.Interaction,
    ) -> bool:
        if interaction.user.id == self.owner_id:
            return True

        await _send_ephemeral(
            interaction,
            "❌ Bu kurulum panelini yalnızca paneli açan yetkili kullanabilir.",
        )
        return False

    @discord.ui.button(
        label="Durumu Yenile",
        style=discord.ButtonStyle.secondary,
        emoji="🔄",
        row=1,
    )
    async def refresh_status(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        guild = interaction.guild

        if guild is None or guild.id != self.guild_id:
            await _send_ephemeral(
                interaction,
                "❌ Sunucu bilgisi doğrulanamadı.",
            )
            return

        await interaction.response.defer()

        main_embed = self.cog.build_main_embed()
        status_embed = await self.cog.build_system_status_embed(guild)

        await interaction.edit_original_response(
            embeds=[
                main_embed,
                status_embed,
            ],
            view=self,
        )

    @discord.ui.button(
        label="Paneli Kapat",
        style=discord.ButtonStyle.danger,
        emoji="✖️",
        row=1,
    )
    async def close_panel(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        for item in self.children:
            item.disabled = True

        await interaction.response.edit_message(
            view=self,
        )

        self.stop()

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True

        if self.message is None:
            return

        try:
            await self.message.edit(view=self)
        except discord.NotFound:
            pass
        except discord.HTTPException:
            logger.exception(
                "Kurulum paneli zaman aşımında güncellenemedi "
                "(guild=%s, owner=%s)",
                self.guild_id,
                self.owner_id,
            )

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item[Any],
    ) -> None:
        logger.exception(
            "Kurulum paneli bileşen hatası "
            "(guild=%s, owner=%s, item=%s)",
            self.guild_id,
            self.owner_id,
            item.__class__.__name__,
            exc_info=error,
        )

        try:
            await _send_ephemeral(
                interaction,
                "❌ Panel işlemi sırasında beklenmeyen bir hata oluştu.",
            )
        except discord.HTTPException:
            pass


# =========================================================
# Kurulum Cog
# =========================================================


class KurulumCog(commands.Cog):
    STATUS_METHOD_NAMES: tuple[str, ...] = (
        "get_setup_status",
        "get_system_status",
        "is_enabled_for_guild",
        "is_enabled",
        "get_settings",
        "get_config",
    )

    REPOSITORY_ATTRIBUTE_NAMES: tuple[str, ...] = (
        "repository",
        "repo",
        "settings_repo",
        "database",
        "db",
    )

    CACHE_ATTRIBUTE_NAMES: tuple[str, ...] = (
        "settings_cache",
        "_settings_cache",
        "config_cache",
        "guild_settings",
        "settings",
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    # -----------------------------------------------------
    # Yetki
    # -----------------------------------------------------

    async def is_authorized(
        self,
        member: discord.Member,
    ) -> bool:
        if member.guild_permissions.manage_guild:
            return True

        try:
            return await self.bot.is_owner(member)
        except Exception:
            logger.exception(
                "Bot sahibi kontrolü başarısız oldu (member=%s)",
                member.id,
            )
            return False

    # -----------------------------------------------------
    # Embed üretimi
    # -----------------------------------------------------

    def build_main_embed(self) -> discord.Embed:
        embed = discord.Embed(
            title="⚙️ Tanzaku Kurulum Merkezi",
            description=(
                "Sunucuda kullanmak istediğiniz sistemi aşağıdaki menüden "
                "seçerek yapılandırabilirsiniz.\n\n"
                "Her sistem kendi kurulum ekranını açar. "
                "Mevcut durumları alt bölümden takip edebilirsiniz."
            ),
            color=discord.Color.blurple(),
            timestamp=discord.utils.utcnow(),
        )

        systems_text = "\n".join(
            f"{system.emoji} **{system.label}**"
            for system in SYSTEMS
        )

        embed.add_field(
            name="Kullanılabilir Sistemler",
            value=systems_text,
            inline=False,
        )

        embed.add_field(
            name="Panel Bilgisi",
            value=(
                "• Paneli yalnızca açan yetkili kullanabilir.\n"
                "• Panel 10 dakika sonra otomatik olarak kilitlenir.\n"
                "• Durumları yeniden okumak için **Durumu Yenile** "
                "butonunu kullanabilirsiniz."
            ),
            inline=False,
        )

        image_url = _normalize_image_url(
            KURULUM_PANEL_IMAGE_URL
        )

        if image_url:
            embed.set_image(url=image_url)

        embed.set_footer(
            text="Tanzaku merkezi sistem yönetimi"
        )

        return embed

    async def build_system_status_embed(
        self,
        guild: discord.Guild,
    ) -> discord.Embed:
        statuses: list[tuple[SystemDefinition, SystemStatus]] = []

        for system in SYSTEMS:
            status = await self.get_system_status(
                system=system,
                guild=guild,
            )

            statuses.append((system, status))

        embed_color = self._calculate_status_color(statuses)

        embed = discord.Embed(
            title="📌 Sunucu Sistem Durumu",
            description=(
                f"**{guild.name}** sunucusundaki sistemlerin "
                "anlık durumu:"
            ),
            color=embed_color,
            timestamp=discord.utils.utcnow(),
        )

        for system, status in statuses:
            embed.add_field(
                name=f"{system.emoji} {system.label}",
                value=status.text,
                inline=False,
            )

        active_count = sum(
            1
            for _, status in statuses
            if status.state is SystemState.ACTIVE
        )

        loaded_count = sum(
            1
            for _, status in statuses
            if status.state is not SystemState.NOT_LOADED
        )

        embed.set_footer(
            text=(
                f"Aktif: {active_count}/{len(SYSTEMS)}"
                f" • Yüklü: {loaded_count}/{len(SYSTEMS)}"
            )
        )

        return embed

    @staticmethod
    def _calculate_status_color(
        statuses: list[tuple[SystemDefinition, SystemStatus]],
    ) -> discord.Color:
        states = [
            status.state
            for _, status in statuses
        ]

        if any(state is SystemState.ERROR for state in states):
            return discord.Color.red()

        if states and all(
            state is SystemState.ACTIVE
            for state in states
        ):
            return discord.Color.green()

        if any(
            state is SystemState.ACTIVE
            for state in states
        ):
            return discord.Color.orange()

        return discord.Color.dark_grey()

    # -----------------------------------------------------
    # Cog ve durum bulma
    # -----------------------------------------------------

    def find_system_cog(
        self,
        system: SystemDefinition,
    ) -> commands.Cog | None:
        for cog_name in system.cog_names:
            cog = self.bot.get_cog(cog_name)

            if cog is not None:
                return cog

        module_suffix = system.module_path.rsplit(".", 1)[-1]

        for cog in self.bot.cogs.values():
            cog_module = cog.__class__.__module__

            if cog_module == system.module_path:
                return cog

            if cog_module.endswith(f".{module_suffix}"):
                return cog

        return None

    async def get_system_status(
        self,
        system: SystemDefinition,
        guild: discord.Guild,
    ) -> SystemStatus:
        cog = self.find_system_cog(system)

        if cog is None:
            return SystemStatus(
                SystemState.NOT_LOADED,
                "⚪ Modül yüklenmedi",
            )

        sources: list[Any] = [cog]

        for attribute_name in self.REPOSITORY_ATTRIBUTE_NAMES:
            source = getattr(cog, attribute_name, None)

            if source is not None and source not in sources:
                sources.append(source)

        had_error = False

        for source in sources:
            status, source_had_error = await self._probe_status_source(
                source=source,
                guild=guild,
                system=system,
            )

            had_error = had_error or source_had_error

            if status is not None:
                return status

        cache_status = self._read_status_from_cache(
            cog=cog,
            guild_id=guild.id,
        )

        if cache_status is not None:
            return cache_status

        if had_error:
            return SystemStatus(
                SystemState.ERROR,
                "⚠️ Durum okunurken hata oluştu",
            )

        return SystemStatus(
            SystemState.UNKNOWN,
            "🟡 Modül yüklü, durum sağlayıcısı bulunamadı",
        )

    async def _probe_status_source(
        self,
        source: Any,
        guild: discord.Guild,
        system: SystemDefinition,
    ) -> tuple[SystemStatus | None, bool]:
        had_error = False

        for method_name in self.STATUS_METHOD_NAMES:
            method = getattr(source, method_name, None)

            if not callable(method):
                continue

            try:
                result = await self._invoke_status_method(
                    method=method,
                    guild=guild,
                )
            except TypeError:
                # Fonksiyon imzası merkezi durum okuyucuya uygun değilse
                # diğer yöntemler denenir.
                continue
            except Exception:
                had_error = True

                logger.exception(
                    "Sistem durumu okunamadı "
                    "(system=%s, guild=%s, source=%s, method=%s)",
                    system.key,
                    guild.id,
                    source.__class__.__name__,
                    method_name,
                )
                continue

            status = _status_from_value(result)

            if status is not None:
                return status, had_error

        direct_status = _status_from_value(source)

        if direct_status is not None:
            return direct_status, had_error

        return None, had_error

    async def _invoke_status_method(
        self,
        method: Any,
        guild: discord.Guild,
    ) -> Any:
        try:
            signature = inspect.signature(method)
        except (TypeError, ValueError):
            return await _maybe_await(
                method(guild.id)
            )

        parameters = [
            parameter
            for parameter in signature.parameters.values()
            if parameter.kind
            in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            )
        ]

        if not parameters:
            return await _maybe_await(
                method()
            )

        required_parameters = [
            parameter
            for parameter in parameters
            if parameter.default is inspect.Parameter.empty
        ]

        if len(required_parameters) > 1:
            raise TypeError(
                "Durum fonksiyonu birden fazla zorunlu parametre istiyor."
            )

        parameter = parameters[0]
        parameter_name = parameter.name.lower()

        if parameter_name in {
            "guild",
            "server",
            "discord_guild",
        }:
            argument: Any = guild
        else:
            argument = guild.id

        if parameter.kind is inspect.Parameter.KEYWORD_ONLY:
            result = method(
                **{parameter.name: argument}
            )
        else:
            result = method(argument)

        return await _maybe_await(result)

    def _read_status_from_cache(
        self,
        cog: commands.Cog,
        guild_id: int,
    ) -> SystemStatus | None:
        for attribute_name in self.CACHE_ATTRIBUTE_NAMES:
            cache = getattr(cog, attribute_name, None)

            if not isinstance(cache, Mapping):
                continue

            guild_data = cache.get(guild_id)

            if guild_data is None:
                guild_data = cache.get(str(guild_id))

            if guild_data is None:
                continue

            status = _status_from_value(guild_data)

            if status is not None:
                return status

        return None

    # -----------------------------------------------------
    # Alt sistem paneli açma
    # -----------------------------------------------------

    async def open_system_panel(
        self,
        interaction: discord.Interaction,
        system_key: str,
    ) -> None:
        system = SYSTEM_MAP.get(system_key)

        if system is None:
            await _send_ephemeral(
                interaction,
                "❌ Seçilen sistem tanınamadı.",
            )
            return

        try:
            module = importlib.import_module(
                system.module_path
            )
        except ModuleNotFoundError:
            logger.exception(
                "Kurulum modülü bulunamadı "
                "(system=%s, module=%s)",
                system.key,
                system.module_path,
            )

            await _send_ephemeral(
                interaction,
                (
                    f"❌ **{system.label}** modülü bulunamadı.\n"
                    f"Kontrol edilmesi gereken dosya: "
                    f"`{system.module_path.replace('.', '/')}.py`"
                ),
            )
            return
        except Exception:
            logger.exception(
                "Kurulum modülü yüklenemedi "
                "(system=%s, module=%s)",
                system.key,
                system.module_path,
            )

            await _send_ephemeral(
                interaction,
                (
                    f"❌ **{system.label}** modülü yüklenirken "
                    "bir hata oluştu."
                ),
            )
            return

        opener = None

        for opener_name in system.opener_names:
            candidate = getattr(
                module,
                opener_name,
                None,
            )

            if callable(candidate):
                opener = candidate
                break

        if opener is None:
            expected_names = ", ".join(
                f"`{name}`"
                for name in system.opener_names
            )

            logger.error(
                "Kurulum paneli açma fonksiyonu bulunamadı "
                "(system=%s, module=%s, expected=%s)",
                system.key,
                system.module_path,
                system.opener_names,
            )

            await _send_ephemeral(
                interaction,
                (
                    f"❌ **{system.label}** için kurulum fonksiyonu "
                    f"bulunamadı.\nBeklenen fonksiyonlar: {expected_names}"
                ),
            )
            return

        try:
            await _maybe_await(
                opener(interaction)
            )
        except Exception:
            logger.exception(
                "Alt kurulum paneli açılamadı "
                "(system=%s, guild=%s, user=%s)",
                system.key,
                interaction.guild_id,
                interaction.user.id,
            )

            await _send_ephemeral(
                interaction,
                (
                    f"❌ **{system.label}** kurulum paneli "
                    "açılırken beklenmeyen bir hata oluştu."
                ),
            )

    # -----------------------------------------------------
    # Slash komutu
    # -----------------------------------------------------

    @app_commands.command(
        name="kurulum",
        description="Tanzaku merkezi kurulum panelini açar",
    )
    @app_commands.guild_only()
    async def kurulum(
        self,
        interaction: discord.Interaction,
    ) -> None:
        guild = interaction.guild
        member = interaction.user

        if guild is None or not isinstance(member, discord.Member):
            await interaction.response.send_message(
                "❌ Bu komut yalnızca bir sunucuda kullanılabilir.",
                ephemeral=True,
            )
            return

        if not await self.is_authorized(member):
            await interaction.response.send_message(
                (
                    "❌ Bu komutu kullanabilmek için "
                    "**Sunucuyu Yönet** yetkisine sahip olmalısınız."
                ),
                ephemeral=True,
            )
            return

        await interaction.response.defer(
            ephemeral=True,
            thinking=True,
        )

        main_embed = self.build_main_embed()
        status_embed = await self.build_system_status_embed(
            guild
        )

        view = MerkeziKurulumView(
            cog=self,
            owner_id=member.id,
            guild_id=guild.id,
        )

        message = await interaction.edit_original_response(
            embeds=[
                main_embed,
                status_embed,
            ],
            view=view,
        )

        view.message = message


async def setup(
    bot: commands.Bot,
) -> None:
    await bot.add_cog(
        KurulumCog(bot)
    )
