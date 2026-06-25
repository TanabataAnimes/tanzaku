from __future__ import annotations
import asyncio
from datetime import datetime
import json
import logging
import os
import re
import time
from typing import Any

import asyncpg
import discord
import pytz
from discord import app_commands
from discord.ext import commands
from config import PARTNER_KURULUM_IMAGE_URL

logger = logging.getLogger("discord_bot.partner")


def _normalize_image_url(url: str) -> str:
    normalized = (url or "").strip()
    if not normalized:
        return ""
    if "cdn.discordapp.com/attachments/" in normalized:
        return normalized.split("?", 1)[0]
    return normalized

# ---------------------------------------------------------------------------
# Sabitler
# ---------------------------------------------------------------------------
DM_TIMEOUT = 180
DEFAULT_DAILY_LIMIT = 5
DISCORD_INVITE_RE = re.compile(
    r"https?://(?:www\.)?(?:discord\.gg|discord(?:app)?\.com/invite)/[A-Za-z0-9-]+",
    re.IGNORECASE,
)
DEFAULT_REACTION_TRIGGERS = [
    "partner",
    "partnerlik",
    "partner olur musunuz",
    "partner alıyor musunuz",
    "partner var mı",
    "partnerlik var mı",
    "partnerlik istiyorum",
    "partner olmak istiyorum",
    "partner yapalım",
    "partner yapıyor musunuz",
    "partner yenileme",
    "partner yenileyelim",
    "dm partner",
    "dm gelir misin",
    "dm gelir misiniz",
    "dm bakar mısın",
    "dm bakar mısınız",
    "dm bak",
    "özele gelir misin",
    "özele gelir misiniz",
    "özelden yazar mısın",
    "özelden yazar mısınız",
    "özelden konuşalım",
    "reklam",
    "reklam atabilir miyim",
    "reklam yapabilir miyim",
    "sunucu tanıtım",
    "sunucu tanıtımı",
    "tanıtım yapabilir miyim",
    "sunucumu tanıtmak istiyorum",
    "discord sunucumu tanıtmak istiyorum",
    "ortaklık",
    "ortak olalım",
    "iş birliği",
    "işbirliği",
    "collab",
    "collaboration",
    "prt",
    "p partner",
    "partnr",
    "parner",
    "prtner",
    "ptner",
    "pnr",
    "dm p",
    "dm prt",
    "dm partnerlik",
]
LEGACY_DEFAULT_REACTION_TRIGGERS = ["partner dm", "partner yenileme", "partner"]


def _normalize_trigger_list(triggers: list[str] | tuple[str, ...]) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for trigger in triggers:
        value = str(trigger).strip().casefold()
        if not value or value in seen:
            continue
        seen.add(value)
        normalized.append(value)
    return normalized


NORMALIZED_DEFAULT_REACTION_TRIGGERS = _normalize_trigger_list(DEFAULT_REACTION_TRIGGERS)
NORMALIZED_LEGACY_DEFAULT_REACTION_TRIGGERS = _normalize_trigger_list(LEGACY_DEFAULT_REACTION_TRIGGERS)

# ---------------------------------------------------------------------------
# Veri katmanı
# ---------------------------------------------------------------------------

class PartnerRepository:
    """PostgreSQL tabanlı veri katmanı — yalnızca bu sınıf veri tabanı ile konuşur."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._pool: asyncpg.Pool | None = None
        self._init_error: Exception | None = None

    async def initialize(self) -> None:
        if self._pool is not None:
            return
        try:
            self._pool = await asyncpg.create_pool(self._dsn, min_size=1, max_size=5)
            await self._ensure_schema()
            self._init_error = None
        except Exception as exc:
            self._pool = None
            self._init_error = exc
            logger.warning("PostgreSQL bağlantısı kurulamadı; partner sistemi devre dışı kalacak: %s", exc)

    async def _require_pool(self) -> asyncpg.Pool:
        if self._pool is None:
            await self.initialize()
        if self._pool is None:
            if self._init_error is not None:
                raise RuntimeError(f"PostgreSQL bağlantısı kurulamadı: {self._init_error}")
            raise RuntimeError("PartnerRepository has not been initialized")
        return self._pool

    async def _ensure_schema(self) -> None:
        pool = await self._require_pool()
        await pool.execute(
            """
            CREATE TABLE IF NOT EXISTS partner_configs (
                guild_id BIGINT PRIMARY KEY,
                config JSONB NOT NULL
            )
            """
        )

    @staticmethod
    def _normalize_config(raw: dict[str, Any]) -> dict[str, Any]:
        cfg = _default_guild_config()
        cfg.update(raw)

        blacklist_raw = cfg.get("blacklist", [])
        if isinstance(blacklist_raw, list):
            normalized_user_blacklist: list[int] = []
            for user_id in blacklist_raw:
                try:
                    normalized_user_blacklist.append(int(user_id))
                except (TypeError, ValueError):
                    continue
            cfg["blacklist"] = normalized_user_blacklist
        else:
            cfg["blacklist"] = []

        blocked_guilds_raw = cfg.get("blocked_partner_guilds", {})
        normalized_blocked_guilds: dict[str, dict[str, Any]] = {}

        if isinstance(blocked_guilds_raw, dict):
            for guild_id, metadata in blocked_guilds_raw.items():
                try:
                    normalized_guild_id = str(int(guild_id))
                except (TypeError, ValueError):
                    continue

                if isinstance(metadata, dict):
                    normalized_blocked_guilds[normalized_guild_id] = {
                        "name": str(metadata.get("name") or f"Sunucu {normalized_guild_id}"),
                        "added_by": int(metadata.get("added_by") or 0),
                        "added_at": str(metadata.get("added_at") or ""),
                    }
                else:
                    normalized_blocked_guilds[normalized_guild_id] = {
                        "name": f"Sunucu {normalized_guild_id}",
                        "added_by": 0,
                        "added_at": "",
                    }
        elif isinstance(blocked_guilds_raw, list):
            # Eski/liste biçimiyle kaydedilmiş veriler varsa kaybetmeden dönüştür.
            for guild_id in blocked_guilds_raw:
                try:
                    normalized_guild_id = str(int(guild_id))
                except (TypeError, ValueError):
                    continue
                normalized_blocked_guilds[normalized_guild_id] = {
                    "name": f"Sunucu {normalized_guild_id}",
                    "added_by": 0,
                    "added_at": "",
                }

        cfg["blocked_partner_guilds"] = normalized_blocked_guilds

        triggers_raw = cfg.get("reaction_triggers", [])
        if isinstance(triggers_raw, list):
            normalized_triggers = _normalize_trigger_list(triggers_raw)
            if not normalized_triggers or normalized_triggers == NORMALIZED_LEGACY_DEFAULT_REACTION_TRIGGERS:
                cfg["reaction_triggers"] = NORMALIZED_DEFAULT_REACTION_TRIGGERS.copy()
            else:
                cfg["reaction_triggers"] = normalized_triggers
        else:
            cfg["reaction_triggers"] = NORMALIZED_DEFAULT_REACTION_TRIGGERS.copy()

        last_used_raw = cfg.get("last_used", {})
        if isinstance(last_used_raw, dict):
            cfg["last_used"] = {
                str(user_id): float(ts)
                for user_id, ts in last_used_raw.items()
            }
        else:
            cfg["last_used"] = {}

        user_counts_raw = cfg.get("user_partner_counts", {})
        if isinstance(user_counts_raw, dict):
            normalized_user_counts: dict[str, int] = {}
            for user_id, count in user_counts_raw.items():
                try:
                    normalized_user_counts[str(user_id)] = int(count)
                except (TypeError, ValueError):
                    continue
            cfg["user_partner_counts"] = normalized_user_counts
        else:
            cfg["user_partner_counts"] = {}

        return cfg

    async def _fetch_config(self, guild_id: int) -> dict[str, Any]:
        pool = await self._require_pool()
        row = await pool.fetchrow("SELECT config FROM partner_configs WHERE guild_id = $1", guild_id)
        if row is None:
            cfg = _default_guild_config()
            await self._save_config(guild_id, cfg)
            return cfg

        raw_config = row["config"]
        if isinstance(raw_config, str):
            loaded = json.loads(raw_config)
        elif isinstance(raw_config, dict):
            loaded = raw_config
        else:
            loaded = {}

        return self._normalize_config(loaded)

    async def _save_config(self, guild_id: int, cfg: dict[str, Any]) -> None:
        pool = await self._require_pool()
        await pool.execute(
            """
            INSERT INTO partner_configs (guild_id, config)
            VALUES ($1, $2::jsonb)
            ON CONFLICT (guild_id)
            DO UPDATE SET config = EXCLUDED.config
            """,
            guild_id,
            json.dumps(cfg, ensure_ascii=False),
        )

    # -- public API --

    async def get_config(self, guild_id: int) -> dict[str, Any]:
        return await self._fetch_config(guild_id)

    async def set_config(self, guild_id: int, **kwargs: Any) -> None:
        cfg = await self._fetch_config(guild_id)
        cfg.update(kwargs)
        await self._save_config(guild_id, cfg)

    # -- kara liste --

    async def blacklist_add(self, guild_id: int, user_id: int) -> None:
        cfg = await self._fetch_config(guild_id)
        if user_id not in cfg["blacklist"]:
            cfg["blacklist"].append(user_id)
        await self._save_config(guild_id, cfg)

    async def blacklist_remove(self, guild_id: int, user_id: int) -> bool:
        cfg = await self._fetch_config(guild_id)
        if user_id in cfg["blacklist"]:
            cfg["blacklist"].remove(user_id)
            await self._save_config(guild_id, cfg)
            return True
        return False

    # -- partner sunucusu kara listesi --

    async def blocked_guild_add(
        self,
        guild_id: int,
        blocked_guild_id: int,
        *,
        name: str,
        added_by: int,
    ) -> bool:
        cfg = await self._fetch_config(guild_id)
        blocked = cfg.setdefault("blocked_partner_guilds", {})
        key = str(blocked_guild_id)
        created = key not in blocked

        blocked[key] = {
            "name": name.strip() or f"Sunucu {blocked_guild_id}",
            "added_by": int(added_by),
            "added_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
        }
        await self._save_config(guild_id, cfg)
        return created

    async def blocked_guild_remove(self, guild_id: int, blocked_guild_id: int) -> bool:
        cfg = await self._fetch_config(guild_id)
        blocked = cfg.setdefault("blocked_partner_guilds", {})
        removed = blocked.pop(str(blocked_guild_id), None)

        if removed is None:
            return False

        await self._save_config(guild_id, cfg)
        return True

    async def get_blocked_guilds(self, guild_id: int) -> dict[str, dict[str, Any]]:
        cfg = await self._fetch_config(guild_id)
        blocked = cfg.get("blocked_partner_guilds", {})
        return dict(blocked) if isinstance(blocked, dict) else {}

    async def is_guild_blocked(self, guild_id: int, candidate_guild_id: int) -> bool:
        blocked = await self.get_blocked_guilds(guild_id)
        return str(candidate_guild_id) in blocked

    # -- cooldown / günlük limit --

    async def get_last_used(self, guild_id: int, user_id: int) -> float:
        return (await self._fetch_config(guild_id)).get("last_used", {}).get(str(user_id), 0.0)

    async def set_last_used(self, guild_id: int, user_id: int, ts: float) -> None:
        cfg = await self._fetch_config(guild_id)
        cfg.setdefault("last_used", {})[str(user_id)] = ts
        await self._save_config(guild_id, cfg)

    async def get_daily_count(self, guild_id: int) -> tuple[int, float]:
        cfg = await self._fetch_config(guild_id)
        return cfg.get("daily_count", 0), cfg.get("daily_reset_ts", 0.0)

    async def increment_daily(self, guild_id: int) -> None:
        cfg = await self._fetch_config(guild_id)
        now = time.time()
        reset_ts = cfg.get("daily_reset_ts", 0.0)
        if now - reset_ts >= 86400:
            cfg["daily_count"] = 1
            cfg["daily_reset_ts"] = now
        else:
            cfg["daily_count"] = cfg.get("daily_count", 0) + 1
        await self._save_config(guild_id, cfg)

    # -- istatistik --

    async def increment_stat(self, guild_id: int) -> None:
        cfg = await self._fetch_config(guild_id)
        cfg["total_partners"] = cfg.get("total_partners", 0) + 1
        await self._save_config(guild_id, cfg)

    async def increment_user_partner_count(self, guild_id: int, user_id: int) -> int:
        cfg = await self._fetch_config(guild_id)
        counts = cfg.setdefault("user_partner_counts", {})
        key = str(user_id)
        new_count = int(counts.get(key, 0)) + 1
        counts[key] = new_count
        await self._save_config(guild_id, cfg)
        return new_count

    async def get_stats(self, guild_id: int) -> dict[str, Any]:
        cfg = await self._fetch_config(guild_id)
        return {
            "total_partners": cfg.get("total_partners", 0),
            "daily_count": cfg.get("daily_count", 0),
            "daily_limit": cfg.get("daily_limit", DEFAULT_DAILY_LIMIT),
        }

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None


def _default_guild_config() -> dict[str, Any]:
    return {
        "enabled": False,
        "partner_channel_id": None,
        "staff_role_id": None,
        "our_partner_text": None,
        "daily_limit": DEFAULT_DAILY_LIMIT,
        "blacklist": [],
        "blocked_partner_guilds": {},
        "daily_count": 0,
        "daily_reset_ts": 0.0,
        "total_partners": 0,
        "hex_color": "#5865F2",
        "reaction_triggers": NORMALIZED_DEFAULT_REACTION_TRIGGERS.copy(),
        "reaction_emoji": "🤝",
        "user_partner_counts": {},
    }


# ---------------------------------------------------------------------------
# Kurulum paneli görünümleri
# ---------------------------------------------------------------------------

class SetupPanel(discord.ui.View):
    """Ana kurulum paneli — embed + butonlar."""

    def __init__(self, cog: "Partner", guild: discord.Guild) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.guild = guild

    async def _refresh(self, interaction: discord.Interaction) -> None:
        embed = build_setup_embed(await self.cog.repo.get_config(self.guild.id), self.guild)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="🏷️ Kanal Seç", style=discord.ButtonStyle.primary, row=0)
    async def set_partner_channel(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.send_message(
            embed=build_feedback_embed(
                "Partner mesajlarının paylaşılacağı metin kanalını seç.",
                status="info",
                title="Kanal Seçimi",
            ),
            view=ChannelPickerView(self.cog, self.guild, "partner_channel_id", "Partner Kanalı"),
            ephemeral=True,
        )

    @discord.ui.button(label="👑 Yetkili Rolü", style=discord.ButtonStyle.secondary, row=0)
    async def set_staff_role(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.send_message(
            embed=build_feedback_embed(
                "Partner panelini yönetebilecek rolü seç.",
                status="info",
                title="Rol Seçimi",
            ),
            view=RolePickerView(self.cog, self.guild),
            ephemeral=True,
        )

    @discord.ui.button(label="📋 Partner Şablonu", style=discord.ButtonStyle.secondary, row=0)
    async def set_our_text(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        cfg = await self.cog.repo.get_config(self.guild.id)
        current = cfg.get("our_partner_text") or ""
        await interaction.response.send_modal(OurTextModal(self.cog, self.guild, current))

    @discord.ui.button(label="🔄 Sistemi Aç/Kapat", style=discord.ButtonStyle.success, row=0)
    async def toggle_system(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        cfg = await self.cog.repo.get_config(self.guild.id)
        currently_enabled = bool(cfg.get("enabled"))

        if currently_enabled:
            await self.cog.repo.set_config(self.guild.id, enabled=False)
            embed = build_setup_embed(await self.cog.repo.get_config(self.guild.id), self.guild)
            await interaction.response.edit_message(embed=embed, view=self)
            return

        missing = self.cog.get_missing_required_settings(cfg, self.guild)
        if missing:
            missing_text = "\n".join(f"• {item}" for item in missing)
            await interaction.response.send_message(
                embed=build_feedback_embed(
                    f"Partner sistemi açılamadı. Eksik ayarlar:\n{missing_text}",
                    status="error",
                    title="Sistem Açılamadı",
                ),
                ephemeral=True,
            )
            return

        await self.cog.repo.set_config(self.guild.id, enabled=True)
        embed = build_setup_embed(await self.cog.repo.get_config(self.guild.id), self.guild)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="♻️ Verileri Sıfırla", style=discord.ButtonStyle.danger, row=0)
    async def reset_system(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.cog.repo.set_config(
            self.guild.id,
            enabled=False,
            partner_channel_id=None,
            staff_role_id=None,
            our_partner_text=None,
            daily_limit=DEFAULT_DAILY_LIMIT,
            blacklist=[],
            blocked_partner_guilds={},
            daily_count=0,
            daily_reset_ts=0.0,
            total_partners=0,
            hex_color="#5865F2",
            reaction_triggers=NORMALIZED_DEFAULT_REACTION_TRIGGERS.copy(),
            reaction_emoji="🤝",
            user_partner_counts={},
        )
        embed = build_setup_embed(await self.cog.repo.get_config(self.guild.id), self.guild)
        await interaction.response.edit_message(embed=embed, view=self)

class ChannelPickerView(discord.ui.View):
    def __init__(self, cog: "Partner", guild: discord.Guild, key: str, label: str) -> None:
        super().__init__(timeout=120)
        self.cog = cog
        self.guild = guild
        self.key = key
        self.label = label

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        placeholder="Bir metin kanalı seç",
        channel_types=[discord.ChannelType.text],
        min_values=1,
        max_values=1,
    )
    async def pick_channel(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect) -> None:
        channel = select.values[0]
        channel_id = getattr(channel, "id", None)
        if channel_id is None:
            await interaction.response.send_message(
                embed=build_feedback_embed(
                    "Kanal seçimi okunamadı, tekrar dene.",
                    status="error",
                    title="Kanal Seçimi",
                ),
                ephemeral=True,
            )
            return

        await self.cog.repo.set_config(self.guild.id, **{self.key: int(channel_id)})
        channel_mention = getattr(channel, "mention", f"<#{channel_id}>")
        await interaction.response.send_message(
            embed=build_feedback_embed(
                f"{self.label} olarak {channel_mention} kaydedildi.",
                status="success",
                title="Kanal Kaydedildi",
            ),
            ephemeral=True,
        )
        self.stop()


class RolePickerView(discord.ui.View):
    def __init__(self, cog: "Partner", guild: discord.Guild) -> None:
        super().__init__(timeout=120)
        self.cog = cog
        self.guild = guild

    @discord.ui.select(
        cls=discord.ui.RoleSelect,
        placeholder="Bir rol seç",
        min_values=1,
        max_values=1,
    )
    async def pick_role(self, interaction: discord.Interaction, select: discord.ui.RoleSelect) -> None:
        role = select.values[0]
        await self.cog.repo.set_config(self.guild.id, staff_role_id=role.id)
        await interaction.response.send_message(
            embed=build_feedback_embed(
                f"Yetkili rolü olarak {role.mention} kaydedildi.",
                status="success",
                title="Rol Kaydedildi",
            ),
            ephemeral=True,
        )
        self.stop()

def build_setup_embed(cfg: dict[str, Any], guild: discord.Guild) -> discord.Embed:
    color = discord.Color.green() if cfg["enabled"] else discord.Color.red()
    embed = discord.Embed(
        title="⚙️ Otomatik Partnerlik Kurulum Paneli",
        color=color,
        description="Aşağıdaki butonlarla sistemi yapılandırın.",
    )
    image_url = _normalize_image_url(PARTNER_KURULUM_IMAGE_URL)
    if image_url:
        embed.set_image(url=image_url)

    def ch(cid: Any) -> str:
        if not cid:
            return "Ayarlanmadı ❌"
        ch_obj = guild.get_channel(int(cid))
        return ch_obj.mention if ch_obj else f"`{cid}`"

    def role(rid: Any) -> str:
        if not rid:
            return "Ayarlanmadı ❌"
        r = guild.get_role(int(rid))
        return r.mention if r else f"`{rid}`"

    status_text = "Açık" if cfg["enabled"] else "Kapalı"
    status_emoji = "🟢" if cfg["enabled"] else "🔴"
    template_text = "Ayarlı" if cfg.get("our_partner_text") else "Ayarlanmadı"

    overview = (
        f"・{status_emoji} Durum: {status_text}\n"
        f"・📺 Kanal: {ch(cfg['partner_channel_id'])}\n"
        f"・👑 Yetkili: {role(cfg['staff_role_id'])}\n"
        f"・📝 Metin: {template_text}\n"
        f"・⛔ Engelli Sunucu: {len(cfg.get('blocked_partner_guilds', {}))}"
    )

    embed.add_field(name="Sistem Özeti", value=overview, inline=False)
    return embed


def build_feedback_embed(description: str, status: str = "info", title: str = "Partner Sistemi") -> discord.Embed:
    status_colors = {
        "success": discord.Color.green(),
        "error": discord.Color.red(),
        "warning": discord.Color.orange(),
        "info": discord.Color.blurple(),
    }
    color = status_colors.get(status, discord.Color.blurple())
    return discord.Embed(title=title, description=description, color=color)


# ---------------------------------------------------------------------------
# Modallar
# ---------------------------------------------------------------------------


class OurTextModal(discord.ui.Modal, title="Partner Metnimizi Ayarla"):
    def __init__(self, cog: "Partner", guild: discord.Guild, current: str) -> None:
        super().__init__()
        self.cog = cog
        self.guild = guild
        self.text_input = discord.ui.TextInput(
            label="Bizim partner metnimiz",
            style=discord.TextStyle.paragraph,
            default=current[:4000] if current else None,
            max_length=4000,
            required=True,
        )
        self.add_item(self.text_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        text = str(self.text_input.value).strip()
        if not self.cog.contains_discord_invite(text):
            await interaction.response.send_message(
                embed=build_feedback_embed(
                    "Metin içinde geçerli bir Discord davet linki olmalı. Örnek: https://discord.gg/ornek",
                    status="error",
                    title="Geçersiz Metin",
                ),
                ephemeral=True,
            )
            return
        await self.cog.repo.set_config(self.guild.id, our_partner_text=text)
        await interaction.response.send_message(
            embed=build_feedback_embed("Partner metnimiz kaydedildi.", status="success", title="Metin Kaydedildi"),
            ephemeral=True,
        )


class DailyLimitModal(discord.ui.Modal, title="Günlük Limit Ayarla"):
    limit = discord.ui.TextInput(label="Günlük maksimum partner sayısı", placeholder="5", max_length=5)

    def __init__(self, cog: "Partner", guild: discord.Guild) -> None:
        super().__init__()
        self.cog = cog
        self.guild = guild

    async def on_submit(self, interaction: discord.Interaction) -> None:
        value = self.limit.value.strip()
        if not value.isdigit() or int(value) < 1:
            await interaction.response.send_message(
                embed=build_feedback_embed("Geçersiz değer.", status="error", title="Limit Ayarı"),
                ephemeral=True,
            )
            return
        await self.cog.repo.set_config(self.guild.id, daily_limit=int(value))
        await interaction.response.send_message(
            embed=build_feedback_embed(
                f"Günlük limit {value} olarak ayarlandı.",
                status="success",
                title="Limit Güncellendi",
            ),
            ephemeral=True,
        )


class HexColorModal(discord.ui.Modal, title="Embed Rengi Ayarla"):
    def __init__(self, cog: "Partner", guild: discord.Guild) -> None:
        super().__init__()
        self.cog = cog
        self.guild = guild
        self.hex_input = discord.ui.TextInput(
            label="Hex renk kodu",
            placeholder="#5865F2",
            max_length=7,
            required=True,
        )
        self.add_item(self.hex_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        value = self.hex_input.value.strip()
        try:
            int(value.lstrip("#"), 16)
            if len(value.lstrip("#")) != 6:
                raise ValueError
        except ValueError:
            await interaction.response.send_message(
                embed=build_feedback_embed(
                    "Geçersiz hex kodu. Örnek: #5865F2",
                    status="error",
                    title="Renk Ayarı",
                ),
                ephemeral=True,
            )
            return
        normalized = "#" + value.lstrip("#").upper()
        await self.cog.repo.set_config(self.guild.id, hex_color=normalized)
        await interaction.response.send_message(
            embed=build_feedback_embed(
                f"Embed rengi `{normalized}` olarak ayarlandı.",
                status="success",
                title="Renk Güncellendi",
            ),
            ephemeral=True,
        )


class TriggersModal(discord.ui.Modal, title="Tepki Tetikleyicileri Ayarla"):
    def __init__(self, cog: "Partner", guild: discord.Guild, current: str) -> None:
        super().__init__()
        self.cog = cog
        self.guild = guild
        self.triggers_input = discord.ui.TextInput(
            label="Tetikleyiciler (virgülle ayır)",
            style=discord.TextStyle.paragraph,
            placeholder="partner, partnerlik, reklam, dm partner",
            default=current or None,
            max_length=500,
            required=True,
        )
        self.add_item(self.triggers_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = self.triggers_input.value
        triggers = _normalize_trigger_list(raw.split(","))
        if not triggers:
            await interaction.response.send_message(
                embed=build_feedback_embed(
                    "En az 1 tetikleyici gir.",
                    status="error",
                    title="Tetikleyici Ayarı",
                ),
                ephemeral=True,
            )
            return
        await self.cog.repo.set_config(self.guild.id, reaction_triggers=triggers)
        preview = ", ".join(triggers)
        await interaction.response.send_message(
            embed=build_feedback_embed(
                f"Tetikleyiciler kaydedildi: `{preview}`",
                status="success",
                title="Tetikleyiciler Güncellendi",
            ),
            ephemeral=True,
        )


class BlacklistModal(discord.ui.Modal, title="Kara Liste Yönetimi"):
    action = discord.ui.TextInput(
        label='İşlem: "ekle <ID>" veya "çıkar <ID>"',
        placeholder="ekle 123456789012345678",
        max_length=40,
    )

    def __init__(self, cog: "Partner", guild: discord.Guild) -> None:
        super().__init__()
        self.cog = cog
        self.guild = guild

    async def on_submit(self, interaction: discord.Interaction) -> None:
        parts = self.action.value.strip().split()
        if len(parts) != 2 or parts[0].lower() not in ("ekle", "çıkar", "cikar") or not parts[1].isdigit():
            await interaction.response.send_message(
                embed=build_feedback_embed(
                    "Format: `ekle <ID>` veya `çıkar <ID>`",
                    status="error",
                    title="Kara Liste",
                ),
                ephemeral=True,
            )
            return

        uid = int(parts[1])
        if parts[0].lower() == "ekle":
            await self.cog.repo.blacklist_add(self.guild.id, uid)
            await interaction.response.send_message(
                embed=build_feedback_embed(
                    f"`{uid}` kara listeye eklendi.",
                    status="success",
                    title="Kara Liste",
                ),
                ephemeral=True,
            )
        else:
            removed = await self.cog.repo.blacklist_remove(self.guild.id, uid)
            msg = f"`{uid}` kara listeden çıkarıldı." if removed else f"`{uid}` kara listede değildi."
            await interaction.response.send_message(
                embed=build_feedback_embed(
                    msg,
                    status="success" if removed else "warning",
                    title="Kara Liste",
                ),
                ephemeral=True,
            )


class PartnerTextCopyView(discord.ui.View):
    def __init__(self, partner_text: str) -> None:
        super().__init__(timeout=600)
        self.partner_text = partner_text

    @discord.ui.button(label="Partner Metnini Kopyala", style=discord.ButtonStyle.primary)
    async def send_copy_text(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        text = self.partner_text.strip()
        if not text:
            await interaction.response.send_message(
                embed=build_feedback_embed("Partner metni bulunamadı.", status="error", title="Kopyalama"),
                ephemeral=True,
            )
            return

        # Discord butonları doğrudan panoya kopyalayamaz; metni tek mesajda sunuyoruz.
        max_chunk = 1989  # 2000 limit - len("```txt\n") - len("\n```")
        if len(text) <= max_chunk:
            await interaction.response.send_message(f"```txt\n{text}\n```", ephemeral=True)
            return

        await interaction.response.send_message(
            embed=build_feedback_embed(
                "Partner metni çok uzun olduğu için parçalara bölünüyor:",
                status="info",
                title="Kopyalama",
            ),
            ephemeral=True,
        )
        for i in range(0, len(text), max_chunk):
            chunk = text[i : i + max_chunk]
            await interaction.followup.send(f"```txt\n{chunk}\n```", ephemeral=True)


# ---------------------------------------------------------------------------
# Cog
# ---------------------------------------------------------------------------

class Partner(commands.Cog):
    def __init__(self, bot: commands.Bot, dsn: str) -> None:
        self.bot = bot
        self.repo = PartnerRepository(dsn)
        self._active_sessions: set[int] = set()

    @staticmethod
    def contains_discord_invite(text: str) -> bool:
        return bool(DISCORD_INVITE_RE.search(text or ""))

    @staticmethod
    def extract_discord_invite_url(text: str) -> str | None:
        match = DISCORD_INVITE_RE.search(text or "")
        return match.group(0) if match else None

    @staticmethod
    def extract_discord_invite_urls(text: str) -> list[str]:
        """Metindeki benzersiz Discord davet bağlantılarını sırasıyla döndürür."""
        seen: set[str] = set()
        invites: list[str] = []

        for match in DISCORD_INVITE_RE.finditer(text or ""):
            invite_url = match.group(0).rstrip(".,;:!?)]}")
            normalized = invite_url.casefold()
            if normalized in seen:
                continue
            seen.add(normalized)
            invites.append(invite_url)

        return invites

    async def resolve_server_reference(self, reference: str) -> tuple[int, str] | None:
        """
        Sunucu ID'sini veya Discord davetini sunucu kimliğine dönüştürür.

        Sunucu ID'si kullanılırsa botun sunucuda olması gerekmez. Davet kullanılırsa
        Discord API üzerinden gerçek sunucu ID'si okunur; böylece yeni davet açılsa
        bile aynı sunucu kara listede kalır.
        """
        value = (reference or "").strip()
        if not value:
            return None

        if value.isdigit():
            guild_id = int(value)
            cached_guild = self.bot.get_guild(guild_id)
            name = cached_guild.name if cached_guild else f"Sunucu {guild_id}"
            return guild_id, name

        invite_reference = self.extract_discord_invite_url(value) or value

        try:
            invite = await self.bot.fetch_invite(invite_reference, with_counts=False)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException, ValueError):
            return None

        invite_guild = getattr(invite, "guild", None)
        invite_guild_id = getattr(invite_guild, "id", None)

        if invite_guild_id is None:
            return None

        invite_guild_name = getattr(invite_guild, "name", None)
        name = (
            invite_guild_name.strip()
            if isinstance(invite_guild_name, str) and invite_guild_name.strip()
            else f"Sunucu {invite_guild_id}"
        )
        return int(invite_guild_id), name

    async def find_blocked_partner_guild(
        self,
        local_guild_id: int,
        partner_text: str,
    ) -> tuple[int, str] | None:
        """
        Partner metnindeki tüm davetleri çözümler ve kara listedeki ilk sunucuyu bulur.
        Kontrol davet koduna değil sunucu ID'sine göre yapılır.
        """
        blocked = await self.repo.get_blocked_guilds(local_guild_id)
        if not blocked:
            return None

        for invite_url in self.extract_discord_invite_urls(partner_text):
            try:
                invite = await self.bot.fetch_invite(invite_url, with_counts=False)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                continue

            invite_guild = getattr(invite, "guild", None)
            invite_guild_id = getattr(invite_guild, "id", None)
            if invite_guild_id is None:
                continue

            metadata = blocked.get(str(int(invite_guild_id)))
            if metadata is None:
                continue

            resolved_name = getattr(invite_guild, "name", None)
            stored_name = metadata.get("name") if isinstance(metadata, dict) else None
            name = (
                resolved_name.strip()
                if isinstance(resolved_name, str) and resolved_name.strip()
                else str(stored_name or f"Sunucu {invite_guild_id}")
            )
            return int(invite_guild_id), name

        return None

    async def resolve_invite_guild_name(self, invite_url: str) -> str:
        try:
            invite = await self.bot.fetch_invite(invite_url, with_counts=False)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return "Bilinmiyor (davet bilgisi cekilemedi)"

        invite_guild = getattr(invite, "guild", None)
        invite_guild_name = getattr(invite_guild, "name", None)
        if isinstance(invite_guild_name, str) and invite_guild_name.strip():
            return invite_guild_name
        return "Bilinmiyor (sunucu bilgisi yok)"

    @staticmethod
    def format_turkish_datetime_istanbul() -> str:
        tz = pytz.timezone("Europe/Istanbul")
        now = datetime.now(tz)

        weekdays = [
            "Pazartesi",
            "Sali",
            "Carsamba",
            "Persembe",
            "Cuma",
            "Cumartesi",
            "Pazar",
        ]
        months = [
            "Ocak",
            "Subat",
            "Mart",
            "Nisan",
            "Mayis",
            "Haziran",
            "Temmuz",
            "Agustos",
            "Eylul",
            "Ekim",
            "Kasim",
            "Aralik",
        ]
        return (
            f"{weekdays[now.weekday()]}, {now.day:02d} {months[now.month - 1]} {now.year} "
            f"{now.strftime('%H:%M:%S')} (TSI)"
        )

    def get_missing_required_settings(self, cfg: dict[str, Any], guild: discord.Guild) -> list[str]:
        missing: list[str] = []

        partner_channel_id = cfg.get("partner_channel_id")
        if not partner_channel_id:
            missing.append("Partner Kanalı")
        elif not isinstance(guild.get_channel(int(partner_channel_id)), discord.TextChannel):
            missing.append("Partner Kanalı (kanal silinmiş veya erişilemiyor)")

        staff_role_id = cfg.get("staff_role_id")
        if not staff_role_id:
            missing.append("Yetkili Rolü")
        elif guild.get_role(int(staff_role_id)) is None:
            missing.append("Yetkili Rolü (rol silinmiş)")

        if not (cfg.get("our_partner_text") or "").strip():
            missing.append("Partner Metnimiz")

        return missing

    @app_commands.command(
        name="blacklist",
        description="Partner yapılması engellenecek sunucuları yönetir",
    )
    @app_commands.describe(
        islem="Kara liste üzerinde yapılacak işlem",
        sunucu="Discord davet bağlantısı veya sunucu ID'si",
    )
    @app_commands.choices(
        islem=[
            app_commands.Choice(name="Sunucu ekle", value="ekle"),
            app_commands.Choice(name="Sunucu çıkar", value="cikar"),
            app_commands.Choice(name="Listeyi göster", value="liste"),
        ]
    )
    @app_commands.guild_only()
    async def blacklist_command(
        self,
        interaction: discord.Interaction,
        islem: app_commands.Choice[str],
        sunucu: str | None = None,
    ) -> None:
        guild = interaction.guild
        member = interaction.user

        if guild is None or not isinstance(member, discord.Member):
            await interaction.response.send_message(
                "Bu komut yalnızca sunucuda kullanılabilir.",
                ephemeral=True,
            )
            return

        if not member.guild_permissions.manage_guild:
            await interaction.response.send_message(
                "Bu komut için **Sunucuyu Yönet** yetkisi gerekiyor.",
                ephemeral=True,
            )
            return

        if islem.value == "liste":
            blocked = await self.repo.get_blocked_guilds(guild.id)

            if not blocked:
                await interaction.response.send_message(
                    embed=build_feedback_embed(
                        "Partner yapılması engellenmiş bir sunucu bulunmuyor.",
                        status="info",
                        title="Sunucu Kara Listesi",
                    ),
                    ephemeral=True,
                )
                return

            lines: list[str] = []
            for blocked_id, metadata in sorted(
                blocked.items(),
                key=lambda item: str(item[1].get("name", "")).casefold(),
            ):
                name = str(metadata.get("name") or f"Sunucu {blocked_id}")
                lines.append(f"• **{name}** — `{blocked_id}`")

            visible_lines = lines[:25]
            description = "\n".join(visible_lines)
            if len(lines) > len(visible_lines):
                description += f"\n\n… ve **{len(lines) - len(visible_lines)}** sunucu daha."

            embed = discord.Embed(
                title="⛔ Partner Sunucu Kara Listesi",
                description=description,
                color=discord.Color.red(),
            )
            embed.set_footer(text=f"Toplam engelli sunucu: {len(lines)}")
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        if not sunucu or not sunucu.strip():
            await interaction.response.send_message(
                embed=build_feedback_embed(
                    "Bu işlem için bir Discord daveti veya sunucu ID'si girmelisin.",
                    status="error",
                    title="Eksik Sunucu Bilgisi",
                ),
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        resolved = await self.resolve_server_reference(sunucu)

        if resolved is None:
            await interaction.followup.send(
                embed=build_feedback_embed(
                    "Sunucu çözümlenemedi. Geçerli bir Discord daveti veya sayısal sunucu ID'si kullan.",
                    status="error",
                    title="Geçersiz Sunucu",
                ),
                ephemeral=True,
            )
            return

        target_guild_id, target_guild_name = resolved

        if target_guild_id == guild.id:
            await interaction.followup.send(
                embed=build_feedback_embed(
                    "Bu sunucuyu kendi partner kara listesine ekleyemezsin.",
                    status="error",
                    title="Geçersiz İşlem",
                ),
                ephemeral=True,
            )
            return

        if islem.value == "ekle":
            created = await self.repo.blocked_guild_add(
                guild.id,
                target_guild_id,
                name=target_guild_name,
                added_by=member.id,
            )

            message = (
                f"**{target_guild_name}** (`{target_guild_id}`) partner kara listesine eklendi. "
                "Bu sunucunun mevcut veya gelecekte oluşturulacak davetleri artık partner kanalına gönderilemez."
            )
            if not created:
                message = (
                    f"**{target_guild_name}** (`{target_guild_id}`) zaten kara listedeydi; "
                    "kayıt bilgileri güncellendi."
                )

            await interaction.followup.send(
                embed=build_feedback_embed(
                    message,
                    status="success" if created else "warning",
                    title="Sunucu Engellendi",
                ),
                ephemeral=True,
            )
            return

        removed = await self.repo.blocked_guild_remove(guild.id, target_guild_id)
        await interaction.followup.send(
            embed=build_feedback_embed(
                (
                    f"**{target_guild_name}** (`{target_guild_id}`) kara listeden çıkarıldı."
                    if removed
                    else f"**{target_guild_name}** (`{target_guild_id}`) kara listede bulunamadı."
                ),
                status="success" if removed else "warning",
                title="Sunucu Kara Listesi",
            ),
            ephemeral=True,
        )

    @commands.command(name="partner_panel")
    @commands.has_permissions(manage_guild=True)
    async def partner_panel(self, ctx: commands.Context[Any]) -> None:
        if not ctx.guild:
            await ctx.send("Sadece sunucuda kullanılabilir.")
            return

        cfg = await self.repo.get_config(ctx.guild.id)
        embed = build_setup_embed(cfg, ctx.guild)
        view = SetupPanel(self, ctx.guild)
        await ctx.send(embed=embed, view=view)

    @partner_panel.error
    async def partner_panel_error(self, ctx: commands.Context[Any], error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send("Sunucuyu Yönet yetkisi gerekli.")

    # -----------------------------------------------------------------------
    # on_message: tüm kanallarda dinleme + DM akışı başlatma
    # -----------------------------------------------------------------------

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or not message.guild:
            return

        cfg = await self.repo.get_config(message.guild.id)

        if not cfg["enabled"]:
            return

        # --- Her kanalda: tetikleyici kelime varsa tepki ver ---
        content_lower = message.content.casefold()
        triggers: list[str] = _normalize_trigger_list(cfg.get("reaction_triggers", NORMALIZED_DEFAULT_REACTION_TRIGGERS))
        reaction_emoji: str = cfg.get("reaction_emoji", "🤝")
        triggered_by_text = any(t in content_lower for t in triggers)

        staff_role_id = cfg.get("staff_role_id")
        triggered_by_staff_mention = False
        if staff_role_id:
            try:
                staff_role_id_int = int(staff_role_id)
                triggered_by_staff_mention = (
                    any(role.id == staff_role_id_int for role in message.role_mentions)
                    or staff_role_id_int in message.raw_role_mentions
                )
            except (TypeError, ValueError):
                triggered_by_staff_mention = False

        triggered = triggered_by_text or triggered_by_staff_mention
        if triggered:
            try:
                await message.add_reaction(reaction_emoji)
            except (discord.Forbidden, discord.HTTPException):
                pass
        else:
            return

        # --- Tetiklenirse DM akışını başlat ---
        partner_channel_id = cfg.get("partner_channel_id")
        if not partner_channel_id:
            return

        partner_channel = message.guild.get_channel(int(partner_channel_id))
        if not isinstance(partner_channel, discord.TextChannel):
            return

        author = message.author

        # kara liste
        if author.id in cfg.get("blacklist", []):
            return

        # günlük limit
        daily_count, _ = await self.repo.get_daily_count(message.guild.id)
        daily_limit = cfg.get("daily_limit", DEFAULT_DAILY_LIMIT)
        if daily_count >= daily_limit:
            try:
                await author.send(
                    embed=build_feedback_embed(
                        "Bugünkü partner limiti doldu. Yarın tekrar dene.",
                        status="error",
                        title="Partner Limiti",
                    )
                )
            except discord.Forbidden:
                await message.channel.send(
                    embed=build_feedback_embed(
                        f"{author.mention} Bugünkü partner limiti doldu.",
                        status="warning",
                        title="Partner Limiti",
                    ),
                    delete_after=10,
                )
            return

        if author.id in self._active_sessions:
            return

        our_text = (cfg.get("our_partner_text") or "").strip()
        if not our_text:
            await message.channel.send(
                f"{author.mention} Partner metni ayarlı değil. Yetkili panelden ayarlamalı.",
                delete_after=10,
            )
            return

        try:
            embed = discord.Embed(
                title="Partnerlik Sureci Basladi",
                description=(
                    "Butona basarak bizim partner metnimizi alabilirsin.\n"
                    f"Ardindan {DM_TIMEOUT} saniye icinde kendi partner metnini DM'den gonder."
                ),
                color=discord.Color.blurple(),
            )
            embed.add_field(name="Sure", value=f"{DM_TIMEOUT} saniye", inline=True)
            embed.set_footer(text="Buton metni kopyalamani kolaylastirir")
            await author.send(embed=embed, view=PartnerTextCopyView(our_text))
        except discord.Forbidden:
            await message.channel.send(
                f"{author.mention} DM kapalı görünüyor, DM açıp tekrar dene.",
                delete_after=10,
            )
            return

        self._active_sessions.add(author.id)
        self.bot.loop.create_task(self._wait_for_partner_text(author, message.guild, partner_channel))

    async def _wait_for_partner_text(
        self,
        author: discord.Member | discord.User,
        guild: discord.Guild,
        partner_channel: discord.TextChannel,
    ) -> None:
        def dm_check(m: discord.Message) -> bool:
            return (
                m.author.id == author.id
                and isinstance(m.channel, discord.DMChannel)
                and bool(m.content or m.attachments)
            )

        try:
            try:
                dm_msg: discord.Message = await self.bot.wait_for("message", check=dm_check, timeout=DM_TIMEOUT)
            except asyncio.TimeoutError:
                try:
                    await author.send(
                        embed=build_feedback_embed(
                            "Süre doldu. Partnerlik işlemi iptal edildi.",
                            status="warning",
                            title="Partner İşlemi",
                        )
                    )
                except discord.Forbidden:
                    pass
                return

            lines = [dm_msg.content.strip()] if dm_msg.content else []
            if dm_msg.attachments:
                if lines:
                    lines.append("")
                lines.append("Ekler:")
                lines.extend(att.url for att in dm_msg.attachments)

            payload = "\n".join(lines).strip()
            if not payload:
                payload = "(boş mesaj)"

            if not self.contains_discord_invite(payload):
                try:
                    await author.send(
                        embed=build_feedback_embed(
                            "Metninde geçerli bir Discord davet linki yok. Örnek: https://discord.gg/ornek",
                            status="error",
                            title="Geçersiz Davet",
                        )
                    )
                except discord.Forbidden:
                    pass
                return

            blocked_guild = await self.find_blocked_partner_guild(guild.id, payload)
            if blocked_guild is not None:
                blocked_guild_id, blocked_guild_name = blocked_guild
                try:
                    await author.send(
                        embed=build_feedback_embed(
                            (
                                f"**{blocked_guild_name}** (`{blocked_guild_id}`) bu sunucunun "
                                "partner kara listesinde olduğu için işlem engellendi."
                            ),
                            status="error",
                            title="Partnerlik Engellendi",
                        )
                    )
                except discord.Forbidden:
                    pass

                logger.info(
                    "Kara listedeki partner sunucusu engellendi "
                    "(local_guild=%s, blocked_guild=%s, user=%s)",
                    guild.id,
                    blocked_guild_id,
                    author.id,
                )
                return

            if len(payload) > 1900:
                payload = payload[:1897] + "..."

            try:
                await partner_channel.send(payload)
            except (discord.Forbidden, discord.HTTPException) as exc:
                try:
                    await author.send(
                        embed=build_feedback_embed(
                            f"Partner metni paylaşılamadı: {exc}",
                            status="error",
                            title="Gönderim Hatası",
                        )
                    )
                except discord.Forbidden:
                    pass
                return

            await self.repo.increment_stat(guild.id)
            await self.repo.increment_daily(guild.id)
            await self.repo.increment_user_partner_count(guild.id, author.id)

            try:
                await author.send(
                    embed=build_feedback_embed(
                        "Partner metnin partner kanalına gönderildi.",
                        status="success",
                        title="Partner Başarılı",
                    )
                )
            except discord.Forbidden:
                pass
        finally:
            self._active_sessions.discard(author.id)


async def setup(bot: commands.Bot) -> None:
    dsn = getattr(bot, "postgres_dsn", None) or os.getenv("DATABASE_URL")
    if not dsn:
        raise RuntimeError("DATABASE_URL is missing")

    cog = Partner(bot, dsn)
    await cog.repo.initialize()
    await bot.add_cog(cog)


async def open_partner_setup_panel(interaction: discord.Interaction) -> None:
    """Merkezi kurulumdan cagrilan partner kurulum giris noktasi."""
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message(
            "❌ Bu panel sadece sunucuda acilabilir.",
            ephemeral=True,
        )
        return

    if not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message(
            "❌ Partner kurulumu icin Sunucuyu Yonet yetkisi gerekiyor.",
            ephemeral=True,
        )
        return

    client = interaction.client
    if not isinstance(client, commands.Bot):
        await interaction.response.send_message(
            "❌ Bot baglantisi bulunamadi.",
            ephemeral=True,
        )
        return

    cog = client.get_cog("Partner")
    if cog is None or not hasattr(cog, "repo"):
        await interaction.response.send_message(
            "❌ Partner cog yuklu degil.",
            ephemeral=True,
        )
        return

    cfg = await cog.repo.get_config(interaction.guild.id)
    embed = build_setup_embed(cfg, interaction.guild)
    view = SetupPanel(cog, interaction.guild)

    if interaction.response.is_done():
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)
        return

    await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
