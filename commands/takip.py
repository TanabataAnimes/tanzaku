from __future__ import annotations

import os
import re
from datetime import datetime
from typing import Any

import asyncpg
import discord
import pytz
from discord import app_commands
from discord.ext import commands


DISCORD_INVITE_RE = re.compile(
	r"https?://(?:www\.)?(?:discord\.gg|discord(?:app)?\.com/invite)/[A-Za-z0-9-]+",
	re.IGNORECASE,
)


class PartnerSayacRepository:
	def __init__(self, dsn: str) -> None:
		self._dsn = dsn
		self._pool: asyncpg.Pool | None = None

	async def initialize(self) -> None:
		if self._pool is not None:
			return
		self._pool = await asyncpg.create_pool(self._dsn, min_size=1, max_size=5)
		await self._ensure_schema()

	async def _require_pool(self) -> asyncpg.Pool:
		if self._pool is None:
			await self.initialize()
		if self._pool is None:
			raise RuntimeError("Partner sayac veritabani baglantisi kurulamadi")
		return self._pool

	async def _ensure_schema(self) -> None:
		pool = await self._require_pool()
		await pool.execute(
			"""
			CREATE TABLE IF NOT EXISTS partner_sayac_settings (
				guild_id BIGINT PRIMARY KEY,
				channel_id BIGINT NOT NULL
			)
			"""
		)
		await pool.execute(
			"""
			CREATE TABLE IF NOT EXISTS partner_sayac_logs (
				id BIGSERIAL PRIMARY KEY,
				guild_id BIGINT NOT NULL,
				user_id BIGINT NOT NULL,
				channel_id BIGINT NOT NULL,
				message_id BIGINT NOT NULL,
				message_content TEXT NOT NULL,
				created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
				UNIQUE (guild_id, message_id)
			)
			"""
		)

	async def set_channel(self, guild_id: int, channel_id: int) -> None:
		pool = await self._require_pool()
		await pool.execute(
			"""
			INSERT INTO partner_sayac_settings (guild_id, channel_id)
			VALUES ($1, $2)
			ON CONFLICT (guild_id)
			DO UPDATE SET channel_id = EXCLUDED.channel_id
			""",
			guild_id,
			channel_id,
		)

	async def get_channel(self, guild_id: int) -> int | None:
		pool = await self._require_pool()
		row = await pool.fetchrow(
			"SELECT channel_id FROM partner_sayac_settings WHERE guild_id = $1",
			guild_id,
		)
		if row is None:
			return None
		return int(row["channel_id"])

	async def clear_channel(self, guild_id: int) -> None:
		pool = await self._require_pool()
		await pool.execute("DELETE FROM partner_sayac_settings WHERE guild_id = $1", guild_id)

	async def insert_log(
		self,
		guild_id: int,
		user_id: int,
		channel_id: int,
		message_id: int,
		message_content: str,
	) -> bool:
		pool = await self._require_pool()
		row = await pool.fetchrow(
			"""
			INSERT INTO partner_sayac_logs (
				guild_id, user_id, channel_id, message_id, message_content
			)
			VALUES ($1, $2, $3, $4, $5)
			ON CONFLICT (guild_id, message_id)
			DO NOTHING
			RETURNING id
			""",
			guild_id,
			user_id,
			channel_id,
			message_id,
			message_content,
		)
		return row is not None

	async def get_user_counts(self, guild_id: int, user_id: int) -> dict[str, int]:
		pool = await self._require_pool()
		row = await pool.fetchrow(
			"""
			SELECT
				COUNT(*) FILTER (
					WHERE (created_at AT TIME ZONE 'Europe/Istanbul')::date
						= (NOW() AT TIME ZONE 'Europe/Istanbul')::date
				) AS daily,
				COUNT(*) FILTER (
					WHERE date_trunc('month', created_at AT TIME ZONE 'Europe/Istanbul')
						= date_trunc('month', NOW() AT TIME ZONE 'Europe/Istanbul')
				) AS monthly,
				COUNT(*) FILTER (
					WHERE date_trunc('year', created_at AT TIME ZONE 'Europe/Istanbul')
						= date_trunc('year', NOW() AT TIME ZONE 'Europe/Istanbul')
				) AS yearly,
				COUNT(*) AS total
			FROM partner_sayac_logs
			WHERE guild_id = $1 AND user_id = $2
			""",
			guild_id,
			user_id,
		)
		if row is None:
			return {"daily": 0, "monthly": 0, "yearly": 0, "total": 0}
		return {
			"daily": int(row["daily"]),
			"monthly": int(row["monthly"]),
			"yearly": int(row["yearly"]),
			"total": int(row["total"]),
		}

	async def get_guild_counts(self, guild_id: int) -> dict[str, int]:
		pool = await self._require_pool()
		row = await pool.fetchrow(
			"""
			SELECT
				COUNT(*) FILTER (
					WHERE (created_at AT TIME ZONE 'Europe/Istanbul')::date
						= (NOW() AT TIME ZONE 'Europe/Istanbul')::date
				) AS daily,
				COUNT(*) FILTER (
					WHERE date_trunc('month', created_at AT TIME ZONE 'Europe/Istanbul')
						= date_trunc('month', NOW() AT TIME ZONE 'Europe/Istanbul')
				) AS monthly,
				COUNT(*) FILTER (
					WHERE date_trunc('year', created_at AT TIME ZONE 'Europe/Istanbul')
						= date_trunc('year', NOW() AT TIME ZONE 'Europe/Istanbul')
				) AS yearly,
				COUNT(*) AS total,
				COUNT(DISTINCT user_id) AS unique_users
			FROM partner_sayac_logs
			WHERE guild_id = $1
			""",
			guild_id,
		)
		if row is None:
			return {"daily": 0, "monthly": 0, "yearly": 0, "total": 0, "unique_users": 0}
		return {
			"daily": int(row["daily"]),
			"monthly": int(row["monthly"]),
			"yearly": int(row["yearly"]),
			"total": int(row["total"]),
			"unique_users": int(row["unique_users"]),
		}

	async def get_server_repeat_count(self, guild_id: int, invite_code: str) -> int:
		pool = await self._require_pool()
		invite_code = (invite_code or "").strip()
		if not invite_code:
			return 0

		count = await pool.fetchval(
			"""
			SELECT COUNT(*)
			FROM partner_sayac_logs
			WHERE guild_id = $1
			  AND (
				message_content ILIKE $2
				OR message_content ILIKE $3
				OR message_content ILIKE $4
			  )
			""",
			guild_id,
			f"%discord.gg/{invite_code}%",
			f"%discord.com/invite/{invite_code}%",
			f"%discordapp.com/invite/{invite_code}%",
		)
		return int(count or 0)

	async def get_user_top_repeated_invites(self, guild_id: int, user_id: int, limit: int = 5) -> list[tuple[str, int]]:
		pool = await self._require_pool()
		rows = await pool.fetch(
			"""
			SELECT invite_code, COUNT(*)::INT AS total
			FROM (
				SELECT (
					regexp_match(
						message_content,
						'(?:discord\\.gg|discord(?:app)?\\.com/invite)/([A-Za-z0-9-]+)',
						'i'
					)
				)[1] AS invite_code
				FROM partner_sayac_logs
				WHERE guild_id = $1 AND user_id = $2
			) src
			WHERE invite_code IS NOT NULL AND invite_code <> ''
			GROUP BY invite_code
			ORDER BY total DESC
			LIMIT $3
			""",
			guild_id,
			user_id,
			limit,
		)
		return [(str(row["invite_code"]), int(row["total"])) for row in rows]

	async def get_guild_top_repeated_invites(self, guild_id: int, limit: int = 7) -> list[tuple[str, int]]:
		pool = await self._require_pool()
		rows = await pool.fetch(
			"""
			SELECT invite_code, COUNT(*)::INT AS total
			FROM (
				SELECT (
					regexp_match(
						message_content,
						'(?:discord\\.gg|discord(?:app)?\\.com/invite)/([A-Za-z0-9-]+)',
						'i'
					)
				)[1] AS invite_code
				FROM partner_sayac_logs
				WHERE guild_id = $1
			) src
			WHERE invite_code IS NOT NULL AND invite_code <> ''
			GROUP BY invite_code
			ORDER BY total DESC
			LIMIT $2
			""",
			guild_id,
			limit,
		)
		return [(str(row["invite_code"]), int(row["total"])) for row in rows]

	async def close(self) -> None:
		if self._pool is not None:
			await self._pool.close()
			self._pool = None


class PartnerSayacChannelPickerView(discord.ui.View):
	def __init__(self, cog: "PartnerSayac", guild: discord.Guild) -> None:
		super().__init__(timeout=120)
		self.cog = cog
		self.guild = guild

	@discord.ui.select(
		cls=discord.ui.ChannelSelect,
		placeholder="Partner sayac kanali sec",
		channel_types=[discord.ChannelType.text],
		min_values=1,
		max_values=1,
	)
	async def pick_channel(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect) -> None:
		channel = select.values[0]
		channel_id = getattr(channel, "id", None)
		if channel_id is None:
			await interaction.response.send_message("Kanal bilgisi okunamadi.", ephemeral=True)
			return

		await self.cog.repo.set_channel(self.guild.id, int(channel_id))
		mention = getattr(channel, "mention", f"<#{channel_id}>")
		await interaction.response.send_message(
			f"Partner sayac kanali {mention} olarak kaydedildi.",
			ephemeral=True,
		)
		self.stop()


class PartnerStatsPagerView(discord.ui.View):
	def __init__(self, owner_id: int, max_page: int, build_embed) -> None:
		super().__init__(timeout=300)
		self.owner_id = owner_id
		self.max_page = max_page
		self.build_embed = build_embed
		self.page = 0
		self._sync_buttons()

	def _sync_buttons(self) -> None:
		self.prev_btn.disabled = self.page <= 0
		self.next_btn.disabled = self.page >= self.max_page

	@discord.ui.button(label="◀", style=discord.ButtonStyle.secondary)
	async def prev_btn(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
		if interaction.user.id != self.owner_id:
			await interaction.response.send_message("Bu butonlari sadece komutu kullanan kisi kullanabilir.", ephemeral=True)
			return

		self.page = max(0, self.page - 1)
		self._sync_buttons()
		embed = await self.build_embed(self.page)
		await interaction.response.edit_message(embed=embed, view=self)

	@discord.ui.button(label="▶", style=discord.ButtonStyle.secondary)
	async def next_btn(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
		if interaction.user.id != self.owner_id:
			await interaction.response.send_message("Bu butonlari sadece komutu kullanan kisi kullanabilir.", ephemeral=True)
			return

		self.page = min(self.max_page, self.page + 1)
		self._sync_buttons()
		embed = await self.build_embed(self.page)
		await interaction.response.edit_message(embed=embed, view=self)


class PartnerSayacSetupView(discord.ui.View):
	def __init__(self, cog: "PartnerSayac", guild: discord.Guild) -> None:
		super().__init__(timeout=300)
		self.cog = cog
		self.guild = guild

	@discord.ui.button(label="🏷️ Kanal Seç", style=discord.ButtonStyle.primary)
	async def set_channel(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
		await interaction.response.send_message(
			"Partnerlik istatistiklerinin sayilacagi metin kanalini sec.",
			view=PartnerSayacChannelPickerView(self.cog, self.guild),
			ephemeral=True,
		)

	@discord.ui.button(label="⛔ Sistemi Kapat", style=discord.ButtonStyle.danger)
	async def clear_channel(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
		await self.cog.repo.clear_channel(self.guild.id)
		await interaction.response.send_message(
			"Partnerlik istatistik sistemi kapatildi (kanal ayari kaldirildi).",
			ephemeral=True,
		)

	@discord.ui.button(label="🔄 Durumu Yenile", style=discord.ButtonStyle.secondary)
	async def refresh_panel(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
		embed = await self.cog.build_setup_embed(self.guild)
		await interaction.response.edit_message(embed=embed, view=self)


class PartnerSayac(commands.Cog):
	def __init__(self, bot: commands.Bot, dsn: str) -> None:
		self.bot = bot
		self.repo = PartnerSayacRepository(dsn)
		self._tr_tz = pytz.timezone("Europe/Istanbul")
		self._invite_name_cache: dict[str, str] = {}

	async def cog_unload(self) -> None:
		await self.repo.close()

	async def get_setup_status(self, guild_id: int) -> bool:
		"""Merkezi kurulum paneli icin partner sayac durumunu doner."""
		channel_id = await self.repo.get_channel(guild_id)
		return channel_id is not None and channel_id > 0

	def _now_tr(self) -> str:
		return datetime.now(self._tr_tz).strftime("%d.%m.%Y %H:%M")

	def _build_takip_embed(
		self,
		*,
		title: str,
		description: str,
		guild: discord.Guild,
		color: discord.Color,
		thumbnail_url: str | None,
	) -> discord.Embed:
		embed = discord.Embed(title=title, description=description, color=color)
		embed.set_author(name=guild.name, icon_url=guild.icon.url if guild.icon else None)
		if thumbnail_url:
			embed.set_thumbnail(url=thumbnail_url)
		embed.set_footer(text=f"Tarih: {self._now_tr()}")
		return embed

	@staticmethod
	def extract_discord_invite_url(text: str) -> str | None:
		match = DISCORD_INVITE_RE.search(text or "")
		return match.group(0) if match else None

	@staticmethod
	def extract_invite_code(invite_url: str | None) -> str | None:
		if not invite_url:
			return None
		clean_url = invite_url.strip().rstrip("/")
		if not clean_url:
			return None
		return clean_url.rsplit("/", 1)[-1] or None

	async def resolve_partner_server_name(self, text: str) -> str:
		invite_url = self.extract_discord_invite_url(text)
		if not invite_url:
			return "Bilinmiyor"

		try:
			invite = await self.bot.fetch_invite(invite_url, with_counts=False)
		except (discord.NotFound, discord.Forbidden, discord.HTTPException):
			return "Bilinmiyor"

		invite_guild = getattr(invite, "guild", None)
		invite_guild_name = getattr(invite_guild, "name", None)
		if isinstance(invite_guild_name, str) and invite_guild_name.strip():
			return invite_guild_name
		return "Bilinmiyor"

	async def resolve_server_name_by_invite_code(self, invite_code: str) -> str:
		code = (invite_code or "").strip()
		if not code:
			return "Bilinmiyor"
		cached = self._invite_name_cache.get(code)
		if cached:
			return cached

		try:
			invite = await self.bot.fetch_invite(code, with_counts=False)
		except (discord.NotFound, discord.Forbidden, discord.HTTPException):
			self._invite_name_cache[code] = "Bilinmiyor"
			return "Bilinmiyor"

		invite_guild = getattr(invite, "guild", None)
		invite_guild_name = getattr(invite_guild, "name", None)
		if isinstance(invite_guild_name, str) and invite_guild_name.strip():
			self._invite_name_cache[code] = invite_guild_name
			return invite_guild_name

		self._invite_name_cache[code] = "Bilinmiyor"
		return "Bilinmiyor"

	async def build_setup_embed(self, guild: discord.Guild) -> discord.Embed:
		channel_id = await self.repo.get_channel(guild.id)
		if channel_id:
			channel = guild.get_channel(channel_id)
			channel_text = channel.mention if channel else f"Silinmis/erisilemiyor ({channel_id})"
			status = "🟢 Acik"
			color = discord.Color.green()
		else:
			channel_text = "Ayarlanmadi"
			status = "🔴 Kapali"
			color = discord.Color.red()

		embed = discord.Embed(
			title="📊 Partnerlik Istatistik Sistemi",
			description="Partner mesaj istatistiklerini yonetmek icin asagidaki ayarlari kullan.",
			color=color,
		)
		embed.add_field(
			name="Sistem Ozeti",
			value=(
				f"・{status}\n"
				f"・📺 Kanal: {channel_text}"
			),
			inline=False,
		)
		embed.add_field(
			name="Butonlar",
			value=(
				"・🏷️ Kanal Seç\n"
				"  Sayac kanalini ayarlar\n"
				"・🔄 Durumu Yenile\n"
				"  Panel verilerini gunceller\n"
				"・⛔ Sistemi Kapat\n"
				"  Kanal ayarini temizler"
			),
			inline=False,
		)
		embed.set_footer(text=f"🤝 Takipteyiz: Partner mesajlari otomatik sayilir  •  Son guncelleme: {self._now_tr()}")
		return embed

	@app_commands.command(name="partnerim", description="Kendi partner istatistiklerini gosterir")
	async def partnerim(self, interaction: discord.Interaction) -> None:
		if not interaction.guild or not isinstance(interaction.user, discord.Member):
			await interaction.response.send_message("Bu komut sadece sunucuda kullanilabilir.", ephemeral=True)
			return

		counts = await self.repo.get_user_counts(interaction.guild.id, interaction.user.id)
		repeated = await self.repo.get_user_top_repeated_invites(interaction.guild.id, interaction.user.id, limit=100)
		repeated_lines: list[str] = []
		for invite_code, total in repeated:
			name = await self.resolve_server_name_by_invite_code(invite_code)
			repeated_lines.append(f"• {name}: **{total}**")

		page_size = 8
		total_pages = max(1, (len(repeated_lines) + page_size - 1) // page_size)

		async def build_page(page_index: int) -> discord.Embed:
			start = page_index * page_size
			end = start + page_size
			page_lines = repeated_lines[start:end]
			repeated_text = "\n".join(page_lines) if page_lines else "Kayit yok."
			return self._build_takip_embed(
				title="Partnerim Durumu",
				description=(
					f"✦ Kullanici:\n"
					f"• {interaction.user.mention}\n\n"
					f"✦ Istatistikler:\n"
					f"Gunluk: **{counts['daily']}**\n"
					f"Aylik: **{counts['monthly']}**\n"
					f"Yillik: **{counts['yearly']}**\n"
					f"Toplam: **{counts['total']}**\n\n"
					f"✦ Sunucu Listesi ({page_index + 1}/{total_pages}):\n"
					f"{repeated_text}"
				),
				guild=interaction.guild,
				color=discord.Color.blurple(),
				thumbnail_url=interaction.user.display_avatar.url,
			)

		if total_pages > 1:
			view = PartnerStatsPagerView(interaction.user.id, total_pages - 1, build_page)
			first_embed = await build_page(0)
			await interaction.response.send_message(embed=first_embed, view=view, ephemeral=True)
			return

		embed = await build_page(0)
		await interaction.response.send_message(embed=embed, ephemeral=True)

	@app_commands.command(name="istatislik", description="Sunucu genel partner istatistiklerini gosterir")
	async def istatislik(self, interaction: discord.Interaction) -> None:
		if not interaction.guild:
			await interaction.response.send_message("Bu komut sadece sunucuda kullanilabilir.", ephemeral=True)
			return

		counts = await self.repo.get_guild_counts(interaction.guild.id)
		repeated = await self.repo.get_guild_top_repeated_invites(interaction.guild.id, limit=250)
		repeated_lines: list[str] = []
		for invite_code, total in repeated:
			name = await self.resolve_server_name_by_invite_code(invite_code)
			repeated_lines.append(f"• {name}: **{total}**")

		page_size = 10
		total_pages = max(1, (len(repeated_lines) + page_size - 1) // page_size)

		async def build_page(page_index: int) -> discord.Embed:
			start = page_index * page_size
			end = start + page_size
			page_lines = repeated_lines[start:end]
			repeated_text = "\n".join(page_lines) if page_lines else "Kayit yok."
			return self._build_takip_embed(
				title="Sunucu Partner Durumu",
				description=(
					f"✦ Sunucu:\n"
					f"• {interaction.guild.name}\n\n"
					f"✦ Genel Istatistikler:\n"
					f"Gunluk: **{counts['daily']}**\n"
					f"Aylik: **{counts['monthly']}**\n"
					f"Yillik: **{counts['yearly']}**\n"
					f"Toplam: **{counts['total']}**\n"
					f"Partner Yapan Uye: **{counts['unique_users']}**\n\n"
					f"✦ Sunucu Listesi ({page_index + 1}/{total_pages}):\n"
					f"{repeated_text}"
				),
				guild=interaction.guild,
				color=discord.Color.green(),
				thumbnail_url=interaction.guild.icon.url if interaction.guild.icon else interaction.client.user.display_avatar.url,
			)

		if total_pages > 1:
			view = PartnerStatsPagerView(interaction.user.id, total_pages - 1, build_page)
			first_embed = await build_page(0)
			await interaction.response.send_message(embed=first_embed, view=view, ephemeral=True)
			return

		embed = await build_page(0)
		await interaction.response.send_message(embed=embed, ephemeral=True)

	@commands.Cog.listener()
	async def on_message(self, message: discord.Message) -> None:
		if not message.guild:
			return

		# Otomatik/sistem kaynakli mesajlari asla sayma.
		if message.author.bot or message.webhook_id is not None:
			return

		if message.type not in (discord.MessageType.default, discord.MessageType.reply):
			return

		content = (message.content or "").strip()
		if not content:
			return

		guild_id = message.guild.id
		channel_id = await self.repo.get_channel(guild_id)
		if channel_id is None:
			return

		if message.channel.id != channel_id:
			return

		inserted = await self.repo.insert_log(
			guild_id=guild_id,
			user_id=message.author.id,
			channel_id=message.channel.id,
			message_id=message.id,
			message_content=content,
		)

		if not inserted:
			return

		invite_url = self.extract_discord_invite_url(content)
		invite_code = self.extract_invite_code(invite_url)
		server_repeat_count = await self.repo.get_server_repeat_count(guild_id, invite_code or "")
		partner_server_name = await self.resolve_partner_server_name(content)
		embed = self._build_takip_embed(
			title="Yeni Partnerlik Yapildi!",
			description=(
				f"✦ Partner Yapilan Sunucu:\n"
				f"• {partner_server_name}\n\n"
				f"✦ Partnerligi Yapan:\n"
				f"• {message.author.mention}\n\n"
				f"✦ Sunucuya Tekrar Partnerlik:\n"
				f"• **{server_repeat_count}** kez"
			),
			guild=message.guild,
			color=discord.Color.green(),
			thumbnail_url=message.author.display_avatar.url,
		)

		try:
			await message.reply(embed=embed, mention_author=False)
		except (discord.Forbidden, discord.HTTPException):
			pass


async def setup(bot: commands.Bot) -> None:
	dsn = getattr(bot, "postgres_dsn", None) or os.getenv("DATABASE_URL")
	if not dsn:
		raise RuntimeError("DATABASE_URL is missing")

	cog = PartnerSayac(bot, dsn)
	await cog.repo.initialize()
	await bot.add_cog(cog)


async def open_partner_sayac_setup_panel(interaction: discord.Interaction) -> None:
	if not interaction.guild or not isinstance(interaction.user, discord.Member):
		await interaction.response.send_message(
			"Bu panel sadece sunucuda acilabilir.",
			ephemeral=True,
		)
		return

	if not interaction.user.guild_permissions.manage_guild:
		await interaction.response.send_message(
			"Partnerlik Istatistik sistemi kurulumu icin Sunucuyu Yonet yetkisi gerekiyor.",
			ephemeral=True,
		)
		return

	client = interaction.client
	if not isinstance(client, commands.Bot):
		await interaction.response.send_message("Bot baglantisi bulunamadi.", ephemeral=True)
		return

	cog: Any = client.get_cog("PartnerSayac")
	if cog is None or not hasattr(cog, "build_setup_embed"):
		await interaction.response.send_message("Partnerlik Istatistik cog yuklu degil.", ephemeral=True)
		return

	embed = await cog.build_setup_embed(interaction.guild)
	view = PartnerSayacSetupView(cog, interaction.guild)

	if interaction.response.is_done():
		await interaction.followup.send(embed=embed, view=view, ephemeral=True)
		return

	await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
