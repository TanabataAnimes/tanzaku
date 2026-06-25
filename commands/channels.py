import discord
from discord.ext import commands
import sqlite3
import asyncio
import logging

import asyncpg

from config import KURULUM_PANEL_IMAGE_URL


logger = logging.getLogger("discord_bot.channels")
DEFAULT_VOICE_PANEL_GIF_URL = "https://media.tenor.com/ixGJf6U8YZMAAAAC/sound-wave.gif"


def _normalize_image_url(url: str) -> str:
    normalized = (url or "").strip()
    if not normalized:
        return ""
    if "cdn.discordapp.com/attachments/" in normalized:
        return normalized.split("?", 1)[0]
    return normalized


class VoiceSettingsRepository:
    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._pool: asyncpg.Pool | None = None

    async def initialize(self) -> None:
        if self._pool is not None:
            return
        self._pool = await asyncpg.create_pool(self._dsn, min_size=1, max_size=4)
        await self._ensure_schema()

    async def _require_pool(self) -> asyncpg.Pool:
        if self._pool is None:
            await self.initialize()
        if self._pool is None:
            raise RuntimeError("Voice settings veritabani baglantisi kurulamadi")
        return self._pool

    async def _ensure_schema(self) -> None:
        pool = await self._require_pool()
        await pool.execute(
            """
            CREATE TABLE IF NOT EXISTS voice_system_settings (
                guild_id BIGINT PRIMARY KEY,
                join_channel_id BIGINT,
                category_id BIGINT,
                community_role_id BIGINT,
                panel_gif_url TEXT,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )

    async def get_settings(self, guild_id: int) -> dict[str, object | None]:
        pool = await self._require_pool()
        row = await pool.fetchrow(
            """
            SELECT join_channel_id, category_id, community_role_id, panel_gif_url
            FROM voice_system_settings
            WHERE guild_id = $1
            """,
            guild_id,
        )
        if row is None:
            return {
                "join_channel_id": None,
                "category_id": None,
                "community_role_id": None,
                "panel_gif_url": None,
            }
        return {
            "join_channel_id": int(row["join_channel_id"]) if row["join_channel_id"] else None,
            "category_id": int(row["category_id"]) if row["category_id"] else None,
            "community_role_id": int(row["community_role_id"]) if row["community_role_id"] else None,
            "panel_gif_url": str(row["panel_gif_url"]) if row["panel_gif_url"] else None,
        }

    async def upsert_settings(
        self,
        guild_id: int,
        *,
        join_channel_id: int | None = None,
        category_id: int | None = None,
        community_role_id: int | None = None,
        panel_gif_url: str | None = None,
    ) -> None:
        current = await self.get_settings(guild_id)
        new_join_channel_id = join_channel_id if join_channel_id is not None else current["join_channel_id"]
        new_category_id = category_id if category_id is not None else current["category_id"]
        new_community_role_id = community_role_id if community_role_id is not None else current["community_role_id"]
        new_panel_gif_url = panel_gif_url if panel_gif_url is not None else current["panel_gif_url"]

        pool = await self._require_pool()
        await pool.execute(
            """
            INSERT INTO voice_system_settings (
                guild_id, join_channel_id, category_id, community_role_id, panel_gif_url, updated_at
            )
            VALUES ($1, $2, $3, $4, $5, NOW())
            ON CONFLICT (guild_id)
            DO UPDATE SET
                join_channel_id = EXCLUDED.join_channel_id,
                category_id = EXCLUDED.category_id,
                community_role_id = EXCLUDED.community_role_id,
                panel_gif_url = EXCLUDED.panel_gif_url,
                updated_at = NOW()
            """,
            guild_id,
            new_join_channel_id,
            new_category_id,
            new_community_role_id,
            new_panel_gif_url,
        )

    async def disable(self, guild_id: int) -> None:
        pool = await self._require_pool()
        await pool.execute(
            """
            INSERT INTO voice_system_settings (
                guild_id, join_channel_id, category_id, updated_at
            )
            VALUES ($1, NULL, NULL, NOW())
            ON CONFLICT (guild_id)
            DO UPDATE SET
                join_channel_id = NULL,
                category_id = NULL,
                updated_at = NOW()
            """,
            guild_id,
        )

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None


class VoiceChannels(commands.Cog):
    """Ozel sesli kanal sistemi"""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        dsn = getattr(bot, "postgres_dsn", None)
        if not dsn:
            raise RuntimeError("postgres_dsn bot uzerinde tanimli degil")
        self.settings_repo = VoiceSettingsRepository(dsn)
        self._settings_cache: dict[int, dict[str, object | None]] = {}
        self.db_path = "voice_channels.db"
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.cur = self.conn.cursor()
        self.pending_deletes: set[int] = set()
        self.last_voice_event: dict[int, float] = {}
        self.panel_sent: dict[int, float] = {}
        self.setup_database()

    async def cog_load(self) -> None:
        await self.settings_repo.initialize()

    async def cog_unload(self) -> None:
        await self.settings_repo.close()

    async def get_setup_status(self, guild_id: int) -> bool:
        """Merkezi kurulum paneli icin guncel ses sistemi durumunu doner."""
        config = await self._refresh_settings_cache(guild_id)
        join_channel_id = config.get("join_channel_id")
        category_id = config.get("category_id")
        return bool(join_channel_id and category_id)

    async def _get_cached_settings(self, guild_id: int) -> dict[str, object | None]:
        cached = self._settings_cache.get(guild_id)
        if cached is not None:
            return cached
        settings = await self.settings_repo.get_settings(guild_id)
        self._settings_cache[guild_id] = settings
        return settings

    async def _refresh_settings_cache(self, guild_id: int) -> dict[str, object | None]:
        settings = await self.settings_repo.get_settings(guild_id)
        self._settings_cache[guild_id] = settings
        return settings

    async def get_voice_config(self, guild_id: int):
        cfg = await self._get_cached_settings(guild_id)
        jc = cfg.get("join_channel_id")
        cat = cfg.get("category_id")
        if jc and cat and int(jc) > 0 and int(cat) > 0:
            return {"join_channel_id": int(jc), "category_id": int(cat)}
        return None

    def setup_database(self):
        # Kanal sahipliği tablosu
        self.cur.execute("""
        CREATE TABLE IF NOT EXISTS voice_channels (
            channel_id INTEGER PRIMARY KEY,
            owner_id INTEGER NOT NULL,
            guild_id INTEGER NOT NULL
        )""")
        # Kullanıcı ayarları tablosu (tercihler, dil, vb.)
        self.cur.execute("""
        CREATE TABLE IF NOT EXISTS user_settings (
            user_id INTEGER NOT NULL,
            guild_id INTEGER NOT NULL,
            language TEXT DEFAULT 'tr',
            auto_rename INTEGER DEFAULT 1,
            nsfw_preference INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, guild_id)
        )""")
        self.conn.commit()

    def get_channel_owner(self, channel_id: int):
        self.cur.execute("SELECT owner_id FROM voice_channels WHERE channel_id = ?", (channel_id,))
        row = self.cur.fetchone()
        return row[0] if row else None

    def is_channel_owner(self, channel_id: int, user_id: int):
        return self.get_channel_owner(channel_id) == user_id

    async def get_community_role(self, guild: discord.Guild):
        cfg = await self._get_cached_settings(guild.id)
        community_role_id = cfg.get("community_role_id")
        if not community_role_id:
            return None
        try:
            return guild.get_role(int(community_role_id))
        except:
            return None

    async def _visibility_text(self, channel: discord.VoiceChannel, guild: discord.Guild) -> str:
        def_over = channel.overwrites_for(guild.default_role)
        comm_role = await self.get_community_role(guild)
        comm_over = channel.overwrites_for(comm_role) if comm_role else None
        def_vis = def_over.view_channel if def_over.view_channel is not None else True
        comm_vis = comm_over.view_channel if (comm_over and comm_over.view_channel is not None) else False
        if def_vis:
            return "Herkese Açık"
        if comm_vis:
            return "Sadece Topluluk"
        return "Herkese Gizli"

    async def _lock_text(self, channel: discord.VoiceChannel, guild: discord.Guild) -> str:
        def_over = channel.overwrites_for(guild.default_role)
        comm_role = await self.get_community_role(guild)
        comm_over = channel.overwrites_for(comm_role) if comm_role else None
        visible_def_locked = (def_over.view_channel is True and def_over.connect is False)
        visible_comm_locked = (comm_over and comm_over.view_channel is True and comm_over.connect is False)
        is_locked = bool(visible_def_locked or visible_comm_locked)
        return "Kilitli" if is_locked else "Kilitsiz"

    async def _build_panel_embed(self, voice_channel: discord.VoiceChannel, owner: discord.Member) -> discord.Embed:
        cfg = await self._get_cached_settings(owner.guild.id)
        panel_gif_url = str(cfg.get("panel_gif_url") or DEFAULT_VOICE_PANEL_GIF_URL)
        embed = discord.Embed(
            title="🎮 Özel Sesli Kanal Kontrol Paneli",
            description="Butonları kullanarak odanı hızlıca yönetebilirsin.",
            color=discord.Color.blue()
        )
        embed.set_image(url=panel_gif_url)
        embed.add_field(name="👑 Sahip", value=owner.mention, inline=True)
        embed.add_field(name="👁️ Görünürlük", value=await self._visibility_text(voice_channel, owner.guild), inline=True)
        embed.add_field(name="🔒 Kilit", value=await self._lock_text(voice_channel, owner.guild), inline=True)
        embed.add_field(name="👥 Üye Sayısı", value=str(len(voice_channel.members)), inline=True)
        embed.add_field(name="📏 Limit", value=str(voice_channel.user_limit or "Sınırsız"), inline=True)
        embed.add_field(name="🔞 NSFW", value=("Açık" if voice_channel.nsfw else "Kapalı"), inline=True)
        embed.set_footer(text="🎧 İyi sohbetler! Panelden odanı dilediğin gibi yönet.")
        return embed

    async def apply_lock(self, channel: discord.VoiceChannel, guild: discord.Guild, locked: bool):
        """Kanalı kilitle / aç (everyone + community role için connect)."""
        def_role = guild.default_role
        comm_role = await self.get_community_role(guild)
        def_over = channel.overwrites_for(def_role)
        await channel.set_permissions(def_role,
                                      view_channel=def_over.view_channel,
                                      connect=not locked if def_over.view_channel else False)
        if comm_role:
            comm_over = channel.overwrites_for(comm_role)
            await channel.set_permissions(comm_role,
                                          view_channel=comm_over.view_channel,
                                          connect=not locked if comm_over.view_channel else False)

    async def send_control_panel(self, voice_channel: discord.VoiceChannel, owner: discord.Member):
        now = asyncio.get_event_loop().time()
        last = self.panel_sent.get(voice_channel.id, 0)
        if now - last < 60:
            return
        self.panel_sent[voice_channel.id] = now

        embed = await self._build_panel_embed(voice_channel, owner)
        try:
            await voice_channel.send(embed=embed)
        except:
            pass

    async def delete_if_empty(self, channel_id: int, guild: discord.Guild):
        await asyncio.sleep(2)
        ch = guild.get_channel(channel_id)
        if not ch or not isinstance(ch, discord.VoiceChannel):
            self.pending_deletes.discard(channel_id)
            return
        if len(ch.members) == 0:
            try:
                self.cur.execute("SELECT 1 FROM voice_channels WHERE channel_id = ?", (channel_id,))
                if self.cur.fetchone():
                    await ch.delete()
                    self.cur.execute("DELETE FROM voice_channels WHERE channel_id = ?", (channel_id,))
                    self.conn.commit()
            except:
                pass
        self.pending_deletes.discard(channel_id)

    async def handle_join(self, member: discord.Member, channel: discord.VoiceChannel):
        conf = await self.get_voice_config(member.guild.id)
        # Join kanalına girerse özel kanal oluştur
        if conf and channel.id == conf["join_channel_id"]:
            category = member.guild.get_channel(conf["category_id"])
            if not category:
                return
            new_vc = await member.guild.create_voice_channel(
                name=f"{member.display_name.lower()} odası",
                category=category
            )
            community_role = await self.get_community_role(member.guild)
            await new_vc.set_permissions(member.guild.default_role, view_channel=False, connect=False)
            if community_role:
                await new_vc.set_permissions(community_role, view_channel=True, connect=True)
            await new_vc.set_permissions(member, view_channel=True, connect=True,
                                         manage_channels=True, move_members=True)
            await member.move_to(new_vc)
            self.cur.execute("INSERT INTO voice_channels (channel_id, owner_id, guild_id) VALUES (?, ?, ?)",
                        (new_vc.id, member.id, member.guild.id))
            self.conn.commit()
            await self.send_control_panel(new_vc, member)
            return
        # Özel kanalda sahibiyse paneli yenile
        owner_id = self.get_channel_owner(channel.id)
        if owner_id and owner_id == member.id:
            await self.send_control_panel(channel, member)

    async def handle_leave(self, member: discord.Member, channel: discord.VoiceChannel):
        self.cur.execute("SELECT 1 FROM voice_channels WHERE channel_id = ?", (channel.id,))
        if not self.cur.fetchone():
            return
        if len(channel.members) == 0 and channel.id not in self.pending_deletes:
            self.pending_deletes.add(channel.id)
            self.bot.loop.create_task(self.delete_if_empty(channel.id, member.guild))

    # --- Event ---
    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        # Debounce: aynı üye için çok sık güncelleme varsa atla (0.75 sn)
        now = asyncio.get_event_loop().time()
        last = self.last_voice_event.get(member.id, 0)
        if now - last < 0.75:
            return
        self.last_voice_event[member.id] = now

        if after.channel and not before.channel:
            await self.handle_join(member, after.channel)
        elif before.channel and after.channel and before.channel != after.channel:
            await self.handle_leave(member, before.channel)
            await self.handle_join(member, after.channel)
        elif before.channel and not after.channel:
            await self.handle_leave(member, before.channel)
        if after.channel:
            self.pending_deletes.discard(after.channel.id)

    async def set_setup_values(
        self,
        guild_id: int,
        *,
        join_channel_id: int | None = None,
        category_id: int | None = None,
        community_role_id: int | None = None,
        panel_gif_url: str | None = None,
    ) -> None:
        await self.settings_repo.upsert_settings(
            guild_id,
            join_channel_id=join_channel_id,
            category_id=category_id,
            community_role_id=community_role_id,
            panel_gif_url=panel_gif_url,
        )
        await self._refresh_settings_cache(guild_id)

    async def build_setup_embed(self, guild: discord.Guild) -> discord.Embed:
        cfg = await self._get_cached_settings(guild.id)
        jc = cfg.get("join_channel_id")
        cat = cfg.get("category_id")
        role_id = cfg.get("community_role_id")

        join_ch = guild.get_channel(int(jc)) if jc else None
        category = guild.get_channel(int(cat)) if cat else None
        role = guild.get_role(int(role_id)) if role_id else None

        self.cur.execute("SELECT COUNT(*) FROM voice_channels WHERE guild_id = ?", (guild.id,))
        count = self.cur.fetchone()[0]

        status_text = "Aktif" if (jc and cat) else "Pasif"
        embed = discord.Embed(
            title="🎙️ Ozel Sesli Oda Kurulumu",
            description="Kurulum seceneklerini asagidaki butonlardan yonetin.",
            color=discord.Color.green() if (jc and cat) else discord.Color.orange(),
        )
        banner_url = _normalize_image_url(KURULUM_PANEL_IMAGE_URL)
        if banner_url:
            embed.set_image(url=banner_url)

        embed.add_field(name="Durum", value=status_text, inline=True)
        embed.add_field(name="Join Kanali", value=join_ch.mention if join_ch else "Ayarlanmadi", inline=True)
        embed.add_field(name="Kategori", value=category.name if category else "Ayarlanmadi", inline=True)
        embed.add_field(name="Topluluk Rolu", value=role.mention if role else "Ayarlanmadi", inline=False)
        embed.add_field(name="Aktif Ozel Kanal", value=str(count), inline=True)
        embed.add_field(name="Panel Gorseli", value="Config URL" if cfg.get("panel_gif_url") else "Varsayilan", inline=True)
        return embed

    async def transfer_ownership(self, channel: discord.VoiceChannel, new_owner: discord.Member):
        """Sahipliği devret ve izinleri güncelle."""
        self.cur.execute("UPDATE voice_channels SET owner_id = ? WHERE channel_id = ?", (new_owner.id, channel.id))
        self.conn.commit()
        await channel.set_permissions(new_owner, manage_channels=True, move_members=True, view_channel=True, connect=True)
        await channel.edit(name=f"{new_owner.display_name.lower()} odası")

    async def refresh_panel(self, channel: discord.VoiceChannel):
        """Paneli yeniden gönder (eski mesaj kalır, yeni üstte)"""
        owner_id = self.get_channel_owner(channel.id)
        if not owner_id:
            return
        owner = channel.guild.get_member(owner_id)
        if not owner:
            return
        
        # send_control_panel zaten 60 saniye rate limit yapıyor
        # Direkt çağır, rate limit orada kontrol edilir
        await self.send_control_panel(channel, owner)

    def get_user_setting(self, user_id: int, guild_id: int):
        """Kullanıcı ayarlarını getir"""
        try:
            self.cur.execute("""
            SELECT language, auto_rename, nsfw_preference FROM user_settings 
            WHERE user_id = ? AND guild_id = ?
            """, (user_id, guild_id))
            row = self.cur.fetchone()
            if not row:
                return None
            return {
                "language": row[0],
                "auto_rename": bool(row[1]),
                "nsfw_preference": bool(row[2])
            }
        except Exception as e:
            print(f"❌ Kullanıcı ayarı okuma hatası: {e}")
            return None

    def set_user_setting(self, user_id: int, guild_id: int, **kwargs):
        """Kullanıcı ayarlarını kaydet"""
        try:
            self.cur.execute("""
            INSERT OR REPLACE INTO user_settings 
            (user_id, guild_id, language, auto_rename, nsfw_preference, updated_at)
            VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            """, (
                user_id, 
                guild_id,
                kwargs.get("language", "tr"),
                int(kwargs.get("auto_rename", 1)),
                int(kwargs.get("nsfw_preference", 0))
            ))
            self.conn.commit()
            return True
        except Exception as e:
            print(f"❌ Kullanıcı ayarı yazma hatası: {e}")
            try:
                self.conn.rollback()
            except:
                pass
            return False

class VoiceCategoryPickerView(discord.ui.View):
    def __init__(self, cog: VoiceChannels, guild: discord.Guild, owner_id: int) -> None:
        super().__init__(timeout=180)
        self.cog = cog
        self.guild = guild
        self.owner_id = owner_id

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        placeholder="Kategori sec",
        channel_types=[discord.ChannelType.category],
        min_values=1,
        max_values=1,
    )
    async def pick_category(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect) -> None:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Bu paneli sadece acan yetkili kullanabilir.", ephemeral=True)
            return
        category = select.values[0]
        category_id = getattr(category, "id", None)
        if category_id is None:
            await interaction.response.send_message("Kategori bilgisi okunamadi.", ephemeral=True)
            return
        await self.cog.set_setup_values(self.guild.id, category_id=int(category_id))
        await interaction.response.send_message("✅ Kategori ayari kaydedildi.", ephemeral=True)
        self.stop()


class VoiceJoinChannelPickerView(discord.ui.View):
    def __init__(self, cog: VoiceChannels, guild: discord.Guild, owner_id: int) -> None:
        super().__init__(timeout=180)
        self.cog = cog
        self.guild = guild
        self.owner_id = owner_id

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        placeholder="Join ses kanalini sec",
        channel_types=[discord.ChannelType.voice],
        min_values=1,
        max_values=1,
    )
    async def pick_voice(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect) -> None:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Bu paneli sadece acan yetkili kullanabilir.", ephemeral=True)
            return
        channel = select.values[0]
        channel_id = getattr(channel, "id", None)
        if channel_id is None:
            await interaction.response.send_message("Kanal bilgisi okunamadi.", ephemeral=True)
            return
        await self.cog.set_setup_values(self.guild.id, join_channel_id=int(channel_id))
        await interaction.response.send_message("✅ Join kanal ayari kaydedildi.", ephemeral=True)
        self.stop()


class VoiceCommunityRolePickerView(discord.ui.View):
    def __init__(self, cog: VoiceChannels, guild: discord.Guild, owner_id: int) -> None:
        super().__init__(timeout=180)
        self.cog = cog
        self.guild = guild
        self.owner_id = owner_id

    @discord.ui.select(
        cls=discord.ui.RoleSelect,
        placeholder="Topluluk rolunu sec",
        min_values=1,
        max_values=1,
    )
    async def pick_role(self, interaction: discord.Interaction, select: discord.ui.RoleSelect) -> None:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Bu paneli sadece acan yetkili kullanabilir.", ephemeral=True)
            return
        role = select.values[0]
        role_id = getattr(role, "id", None)
        if role_id is None:
            await interaction.response.send_message("Rol bilgisi okunamadi.", ephemeral=True)
            return
        await self.cog.set_setup_values(self.guild.id, community_role_id=int(role_id))
        await interaction.response.send_message("✅ Topluluk rol ayari kaydedildi.", ephemeral=True)
        self.stop()


class VoiceSetupView(discord.ui.View):
    def __init__(self, cog: VoiceChannels, guild: discord.Guild, owner_id: int) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.guild = guild
        self.owner_id = owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Bu paneli sadece acan yetkili kullanabilir.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="🗂️ Kategori Sec", style=discord.ButtonStyle.primary)
    async def set_category(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.send_message(
            "Ozel odalarin acilacagi kategoriyi sec.",
            view=VoiceCategoryPickerView(self.cog, self.guild, self.owner_id),
            ephemeral=True,
        )

    @discord.ui.button(label="🎧 Join Kanal Sec", style=discord.ButtonStyle.primary)
    async def set_join_channel(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.send_message(
            "Kullanicilarin girecegi join ses kanalini sec.",
            view=VoiceJoinChannelPickerView(self.cog, self.guild, self.owner_id),
            ephemeral=True,
        )

    @discord.ui.button(label="👥 Topluluk Rolu Sec", style=discord.ButtonStyle.secondary)
    async def set_community_role(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.send_message(
            "Odalari gorecek topluluk rolunu sec.",
            view=VoiceCommunityRolePickerView(self.cog, self.guild, self.owner_id),
            ephemeral=True,
        )

    @discord.ui.button(label="✅ Sistemi Aktif Et", style=discord.ButtonStyle.success)
    async def enable_system(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        cfg = await self.cog._get_cached_settings(self.guild.id)
        if not cfg.get("join_channel_id") or not cfg.get("category_id"):
            await interaction.response.send_message("Aktif etmek icin once Join kanal ve Kategori ayarlayin.", ephemeral=True)
            return
        embed = await self.cog.build_setup_embed(self.guild)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="⛔ Sistemi Kapat", style=discord.ButtonStyle.danger)
    async def disable_system(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.cog.settings_repo.disable(self.guild.id)
        await self.cog._refresh_settings_cache(self.guild.id)
        embed = await self.cog.build_setup_embed(self.guild)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="🔄 Yenile", style=discord.ButtonStyle.secondary)
    async def refresh(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.cog._refresh_settings_cache(self.guild.id)
        embed = await self.cog.build_setup_embed(self.guild)
        await interaction.response.edit_message(embed=embed, view=self)


async def setup(bot):
    await bot.add_cog(VoiceChannels(bot))


async def open_setup_panel(interaction: discord.Interaction) -> None:
    """Ses kanallari modulu icin kurulum paneli giris noktasi."""
    cog = interaction.client.get_cog("VoiceChannels")
    if cog is None or not isinstance(cog, VoiceChannels):
        await interaction.response.send_message("Sesli oda sistemi su an hazir degil.", ephemeral=True)
        return

    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message("Bu panel sadece sunucuda acilabilir.", ephemeral=True)
        return

    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message("Bu paneli acmak icin Yonetici yetkisi gerekiyor.", ephemeral=True)
        return

    await cog._refresh_settings_cache(interaction.guild.id)
    embed = await cog.build_setup_embed(interaction.guild)
    await interaction.response.edit_message(
        embed=embed,
        view=VoiceSetupView(cog, interaction.guild, interaction.user.id),
    )


def get_setup_module() -> dict[str, object]:
    """Merkezi kurulum sistemi icin bu modulun kayit bilgisini doner."""
    return {
        "key": "channels",
        "label": "Kanal Kurulumu",
        "description": "Ses/kanal sisteminin kurulum adimlarini acar.",
        "emoji": "📺",
        "callback": open_setup_panel,
    }
